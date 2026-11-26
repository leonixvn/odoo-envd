"""Receive signed GitHub events and process a durable local delivery queue."""

import fcntl
import hashlib
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from envd.github import GitHubError, repository_url

_logger = logging.getLogger(__name__)


class Deliveries:
    def __init__(self, root):
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.path = root / ".github.sqlite3"
        self.path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS delivery (
                    id TEXT PRIMARY KEY, event TEXT NOT NULL, repository TEXT NOT NULL,
                    ref TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
                    error TEXT
                )
            """)

    def enqueue(self, delivery, event, repo, ref):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                INSERT INTO delivery(id,event,repository,ref) VALUES (?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET state='pending', error=NULL
                WHERE delivery.state = 'failed'
            """, (delivery, event, repo, ref))

    def pending(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT id,event,repository,ref FROM delivery WHERE state='pending' ORDER BY rowid LIMIT 1"
            ).fetchone()

    def finish(self, delivery, error=None):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE delivery SET state=?, error=? WHERE id=?",
                       ("failed" if error else "done", error, delivery))

    def list(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("SELECT * FROM delivery ORDER BY rowid DESC LIMIT 50")]


def valid_signature(secret, body, signature):
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.encode())


def event_details(event, payload):
    repo = repository_url(payload["repository"]["html_url"])
    if event == "push":
        ref = payload["ref"]
        if not payload.get("deleted") and ref.startswith("refs/heads/"):
            return repo, ref.removeprefix("refs/heads/")
    if event == "pull_request" and payload.get("action") in {
        "opened", "reopened", "synchronize", "edited", "closed", "ready_for_review",
    }:
        number = payload["number"]
        if type(number) is not int or number < 1:
            raise ValueError("Invalid pull request number.")
        return repo, str(number)
    return None


def serve(deployments, host, port):
    secret = os.environ.get("ENVD_WEBHOOK_SECRET", "").encode()
    if not secret or not os.environ.get("ENVD_GITHUB_TOKEN"):
        raise GitHubError("Set ENVD_WEBHOOK_SECRET and ENVD_GITHUB_TOKEN before starting the receiver.")
    root = deployments.sandboxes.root
    deliveries = Deliveries(root)
    wake = threading.Event()
    stop = threading.Event()

    def worker():
        while not stop.is_set():
            wake.clear()
            job = deliveries.pending()
            if not job:
                wake.wait(1)
                continue
            delivery, event, repo, ref = job
            try:
                if event == "push":
                    deployments.push(repo, ref)
                else:
                    deployments.preview(f"https://github.com/{repo}", int(ref))
            except Exception as exc:
                # Keep one bad delivery from stopping the worker.
                _logger.error("GitHub delivery %s failed: %s", delivery, exc)
                deliveries.finish(delivery, str(exc))
            else:
                deliveries.finish(delivery)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.connection.settimeout(10)
            if self.path != "/github/webhook":
                self.send_error(404)
                return
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 2_000_000:
                    self.send_error(413)
                    return
                body = self.rfile.read(size)
                signature = self.headers.get("X-Hub-Signature-256", "")
                if not valid_signature(secret, body, signature):
                    self.send_error(403)
                    return
                delivery = self.headers.get("X-GitHub-Delivery", "")
                if not re.fullmatch(r"[a-fA-F0-9-]{1,64}", delivery):
                    self.send_error(400)
                    return
                event = self.headers.get("X-GitHub-Event")
                if event in {"push", "pull_request"}:
                    details = event_details(event, json.loads(body))
                    if details:
                        repo, ref = details
                        deliveries.enqueue(delivery, event, repo, ref)
                        wake.set()
            except (KeyError, ValueError, TypeError, GitHubError):
                self.send_error(400)
                return
            self.send_response(202)
            self.end_headers()

    with (root / ".github-worker.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise GitHubError("A GitHub webhook worker already owns this state directory.") from exc
        with ThreadingHTTPServer((host, port), Handler) as server:
            thread = threading.Thread(target=worker)
            thread.start()
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
                wake.set()
                thread.join()
