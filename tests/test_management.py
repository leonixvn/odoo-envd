import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from envd.api import ApiError, Management
from envd.sandbox import Sandboxes


class ManagementTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.sandboxes = Sandboxes(Path(directory.name))
        domain = patch("envd.sandbox.proxy.domain", return_value="odoo.example.test")
        domain.start()
        self.addCleanup(domain.stop)
        self.api = Management(self.sandboxes)

    def test_queue_survives_restart_and_replays_same_create(self):
        key = str(uuid.uuid4())
        body = {"name": "demo", "subdomain": "custom"}
        self.assertEqual(self.api.dispatch("POST", "/api/v1/instances", body, key), (202, {"job_id": key}))
        self.api = Management(self.sandboxes)
        with patch.object(self.sandboxes, "start") as start:
            self.assertTrue(self.api.work())
        instance = self.api.job(key)["result"]
        start.assert_called_once_with("demo", expected_project=instance["id"])
        self.assertEqual(instance["url"], "https://custom.odoo.example.test/web/login")
        self.api.dispatch("POST", "/api/v1/instances", body, key)
        self.assertFalse(self.api.work())
        with self.assertRaises(ApiError):
            self.api.dispatch("POST", "/api/v1/instances", {"name": "other"}, key)

    def test_lifecycle_refuses_reused_name(self):
        old = self.sandboxes.reserve("demo")
        key = str(uuid.uuid4())
        self.api.dispatch("POST", f"/api/v1/instances/{old['project']}/stop", {}, key)
        self.sandboxes.delete("demo")
        self.sandboxes.reserve("demo")
        self.api.work()
        self.assertEqual(self.api.job(key)["state"], "failed")

    def test_stopped_and_unhealthy_are_distinct(self):
        instance = self.sandboxes.reserve("demo")
        directory = self.sandboxes.root / "demo"
        with patch.object(self.sandboxes, "_status", return_value={
            "initialized": True, "services": {"odoo": {"state": "exited", "health": None}},
        }):
            self.assertEqual(self.api.instance(directory, instance)["state"], "exited")
            self.sandboxes.stop("demo")
            self.assertEqual(self.api.instance(directory, instance)["state"], "stopped")

    def test_delete_job_removes_instance_and_can_be_replayed(self):
        instance = self.sandboxes.reserve("demo")
        key = str(uuid.uuid4())
        path = f"/api/v1/instances/{instance['project']}"
        self.assertEqual(self.api.dispatch("DELETE", path, {}, key), (202, {"job_id": key}))
        self.assertTrue(self.api.work())
        self.assertEqual(self.api.job(key)["result"], {"id": instance["project"], "deleted": True})
        self.assertEqual(self.sandboxes.names(), [])
        self.api.dispatch("DELETE", path, {}, key)
        self.assertFalse(self.api.work())

    def test_repository_sandboxes_are_excluded(self):
        self.sandboxes.reserve("repo", metadata={"repository": "owner/repo"})
        self.assertEqual(self.api.dispatch("GET", "/api/v1/instances", {}, None), (200, {"instances": []}))
