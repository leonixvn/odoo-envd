import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from envd.compose import ComposeError
from envd.sandbox import SandboxError, Sandboxes


class SandboxTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        database_compose = patch("envd.database.Compose")
        self.database_compose = database_compose.start()
        self.addCleanup(database_compose.stop)
        self.database_compose.return_value.run.return_value = ""
        self.manager = Sandboxes(self.root)
        enterprise = self.root / ".enterprise"
        (enterprise / "web_enterprise").mkdir(parents=True)
        (enterprise / "web_enterprise" / "__manifest__.py").touch()
        enterprise_dir = patch("envd.compose.ENTERPRISE_DIR", enterprise)
        enterprise_dir.start()
        self.addCleanup(enterprise_dir.stop)
        ensure_proxy = patch("envd.proxy.ensure")
        ensure_proxy.start()
        self.addCleanup(ensure_proxy.stop)
        compose = patch("envd.sandbox.Compose")
        self.compose = compose.start()
        self.addCleanup(compose.stop)
        self.compose.return_value.run.return_value = ""

    def test_project_configuration_is_isolated(self):
        first = self.manager.create("first", 8069)
        second = self.manager.create("second")
        self.assertNotEqual(first["project"], second["project"])
        self.assertNotEqual(first["hostname"], second["hostname"])
        self.assertRegex(first["hostname"], r"^[0-9a-f]{16}\.greeni\.leonix\.cc$")
        self.manager.stop("first")
        self.assertEqual(self.manager.start("first")["hostname"], first["hostname"])
        self.assertEqual(self.manager.names(), ["first", "second"])
        config = json.loads((self.root / "first/compose.json").read_text())
        self.assertEqual(config["services"]["odoo"]["ports"], ["127.0.0.1:8069:8069"])
        labels = config["services"]["odoo"]["labels"]
        self.assertEqual(labels["traefik.docker.network"], "coolify")
        self.assertEqual(
            labels[f"traefik.http.routers.{first['project']}.rule"], f"Host(`{first['hostname']}`)",
        )
        database = config["services"]["odoo"]["environment"]
        second_config = json.loads((self.root / "second/compose.json").read_text())
        other = second_config["services"]["odoo"]["environment"]
        self.assertEqual(database["PGHOST"], other["PGHOST"])
        self.assertNotEqual(database["PGUSER"], other["PGUSER"])
        self.assertEqual(database["PGUSER"], first["database"])
        self.assertTrue(config["networks"]["database"]["external"])
        self.assertEqual(set(config["volumes"]), {"odoo"})
        postgres = json.loads((self.root / ".postgres/compose.json").read_text())
        self.assertNotIn("ports", postgres["services"]["postgres"])
        self.assertTrue(postgres["networks"]["database"]["internal"])
        self.assertEqual((self.root / "first/sandbox.json").stat().st_mode & 0o777, 0o600)

    def test_new_sandbox_uses_odoo_default_admin_login(self):
        self.manager.create("trial")
        self.assertEqual(
            self.manager.credentials("trial"),
            {"login": "admin", "initial_password": "admin"},
        )

    def test_custom_subdomain_is_persistent_and_unique(self):
        first = self.manager.create("first", subdomain="sales-demo")
        self.assertEqual(first["subdomain"], "sales-demo")
        self.assertTrue(first["hostname"].startswith("sales-demo."))
        with self.assertRaisesRegex(SandboxError, "already assigned"):
            self.manager.create("second", subdomain="sales-demo")
        self.assertEqual(self.manager.start("first")["hostname"], first["hostname"])

    def test_rejects_invalid_subdomain_labels(self):
        for label in ("", "foo.example.com", "-demo", "Demo", "a" * 64):
            with self.subTest(label=label), self.assertRaises(SandboxError):
                self.manager.create("trial", subdomain=label)
        self.assertEqual(self.manager.names(), [])

    def test_management_hostname_is_reserved(self):
        with self.assertRaisesRegex(SandboxError, "reserved for the management API"):
            self.manager.reserve("trial", subdomain="envd-api")
        self.assertEqual(self.manager.names(), [])

    def test_enterprise_and_pgvector_defaults(self):
        self.manager.create("trial")
        config = json.loads((self.root / "trial/compose.json").read_text())
        self.assertIn("http_interface = 0.0.0.0", (self.root / "trial/odoo.conf").read_text())
        postgres = json.loads((self.root / ".postgres/compose.json").read_text())["services"]["postgres"]
        self.assertEqual(postgres["image"], "pgvector/pgvector:pg18")
        self.assertEqual(postgres["volumes"], ["postgres:/var/lib/postgresql"])
        self.assertIn("/mnt/enterprise:ro", " ".join(config["services"]["odoo"]["volumes"]))
        calls = [call.args for call in self.compose.return_value.run.call_args_list]
        statements = [call.kwargs.get("sql", "") for call in self.database_compose.return_value.run.call_args_list]
        self.assertTrue(any("CREATE EXTENSION IF NOT EXISTS vector" in statement for statement in statements))
        self.assertTrue(any("REVOKE ALL ON DATABASE" in statement for statement in statements))
        self.assertTrue(any("web_enterprise" in call for call in calls))

    def test_container_can_read_config_created_with_service_umask(self):
        previous_umask = os.umask(0o077)
        try:
            self.manager.create("trial")
        finally:
            os.umask(previous_umask)
        directory = self.root / "trial"
        self.assertEqual((directory / "odoo.conf").stat().st_mode & 0o777, 0o644)
        self.assertEqual((directory / "compose.json").stat().st_mode & 0o777, 0o600)

    def test_community_sandbox_skips_enterprise_mount_and_install(self):
        self.manager.create("trial", enterprise=False)
        config = json.loads((self.root / "trial/compose.json").read_text())
        self.assertFalse(any("/mnt/enterprise" in volume for volume in config["services"]["odoo"]["volumes"]))
        self.assertFalse(any(
            "web_enterprise" in call.args for call in self.compose.return_value.run.call_args_list
        ))

    def test_stop_and_resume_skip_database_initialization(self):
        self.manager.create("trial")
        run = self.compose.return_value.run
        run.reset_mock()
        self.manager.stop("trial")
        run.assert_called_once_with("stop")
        run.reset_mock()
        self.manager.start("trial")
        self.assertFalse(any(call.args[0] == "run" for call in run.call_args_list))

    def test_failed_first_initialization_is_retryable(self):
        run = self.compose.return_value.run

        def fail_init(*args, **kwargs):
            if args[0] == "run":
                raise ComposeError("initialization interrupted")
            return ""

        run.side_effect = fail_init
        with self.assertRaisesRegex(SandboxError, "Sandbox saved"):
            self.manager.create("trial")
        self.assertFalse((self.root / "trial/initialized").exists())
        run.side_effect = None
        self.assertTrue(self.manager.start("trial")["initialized"])

    def test_failed_delete_retains_record_and_success_removes_only_target(self):
        first = self.manager.create("first")
        self.manager.create("second")
        run = self.compose.return_value.run
        run.side_effect = ComposeError("Docker unavailable")
        with self.assertRaises(ComposeError):
            self.manager.delete("first")
        self.assertEqual(self.manager.names(), ["first", "second"])
        run.side_effect = None
        self.manager.delete("first")
        self.compose.assert_called_with(self.root / "first", first["project"])
        run.assert_called_with("down", "--volumes", "--remove-orphans")
        self.assertEqual(self.manager.names(), ["second"])

    def test_status_reports_published_port(self):
        self.manager.create("trial")
        self.compose.return_value.run.return_value = json.dumps({
            "Service": "odoo", "State": "running", "Health": "healthy",
            "Publishers": [{"TargetPort": 8069, "PublishedPort": 49153}],
        })
        self.assertEqual(self.manager.status("trial")["local_url"], "http://127.0.0.1:49153/web/login")


if __name__ == "__main__":
    unittest.main()
