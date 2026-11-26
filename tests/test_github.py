import hmac
import tempfile
import unittest
from pathlib import Path

from envd.github import GitHubError, read_modules, repository_url
from envd.webhook import Deliveries, event_details, valid_signature


class GitHubTests(unittest.TestCase):
    def test_accept_github_repository_urls_only(self):
        self.assertEqual(repository_url("https://github.com/LeonixVN/leonix-tutorials.git"), "leonixvn/leonix-tutorials")
        for invalid in ("https://github.com.attacker.example/a/b", "file:///tmp/a", "https://github.com/a/.."):
            with self.assertRaises(GitHubError):
                repository_url(invalid)

    def test_apps_inventory_rejects_option_and_symlink(self):
        with tempfile.TemporaryDirectory() as root:
            checkout = Path(root)
            addon = checkout / "addons/demo"
            addon.mkdir(parents=True)
            (addon / "__manifest__.py").touch()
            inventory = checkout / "apps.txt"
            inventory.write_text("demo\n")
            self.assertEqual(read_modules(checkout), ["demo"])
            inventory.write_text("--help\n")
            with self.assertRaises(GitHubError):
                read_modules(checkout)
            (addon / "link").symlink_to("/etc/passwd")
            with self.assertRaisesRegex(GitHubError, "symbolic links"):
                read_modules(checkout)

    def test_webhook_rejects_changed_body_and_missing_signature(self):
        secret = b"test webhook secret"
        body = b'{"ref":"refs/heads/main"}'
        signature = "sha256=" + hmac.digest(secret, body, "sha256").hex()
        self.assertTrue(valid_signature(secret, body, signature))
        self.assertFalse(valid_signature(secret, body + b" ", signature))
        self.assertFalse(valid_signature(secret, body, ""))

    def test_webhook_routes_supported_events_and_redelivers_failures(self):
        payload = {"repository": {"html_url": "https://github.com/leonixvn/leonix-tutorials"}}
        self.assertEqual(
            event_details("pull_request", {**payload, "action": "edited", "number": 42}),
            ("leonixvn/leonix-tutorials", "42"),
        )
        self.assertIsNone(event_details("push", {**payload, "deleted": True, "ref": "refs/heads/main"}))
        with tempfile.TemporaryDirectory() as root:
            queue = Deliveries(Path(root))
            event = ("abcd", "pull_request", "leonixvn/leonix-tutorials", "42")
            queue.enqueue(*event)
            self.assertEqual(queue.pending(), event)
            queue.finish(event[0], "retry me")
            queue.enqueue(*event)
            self.assertEqual(queue.pending(), event)
            queue.finish(event[0])
            queue.enqueue(*event)
            self.assertIsNone(queue.pending())
