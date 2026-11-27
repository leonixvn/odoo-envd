"""Private HTTP management API for standalone instances."""

import fcntl
import hmac
import json
import logging
import os
import re
import sqlite3
import threading
import uuid
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

from envd.compose import ComposeError
from envd.sandbox import SandboxError

_logger = logging.getLogger(__name__)
BATCH_PATH = "/api/v1/instances/batch"
BATCH_LIMIT = 30
BATCH_BODY_LIMIT = 16384


class ApiError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


class Management:
    def __init__(self, sandboxes):
        self.sandboxes = sandboxes
        sandboxes.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = sandboxes.root / ".management.sqlite3"
        self.path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY, action TEXT NOT NULL, target TEXT NOT NULL,
                    args TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'queued',
                    result TEXT, error TEXT
                )
            """)

    def inventory(self):
        for name in self.sandboxes.names():
            directory = self.sandboxes.root / name
            try:
                settings = self.sandboxes._settings(directory)
            except (FileNotFoundError, SandboxError):
                continue
            if not settings.get("repository") and not settings.get("pull_request"):
                yield directory, settings

    def lookup(self, instance_id):
        for directory, settings in self.inventory():
            if settings["project"] == instance_id:
                return directory, settings
        raise ApiError(404, "Standalone instance not found.")

    def instance(self, directory, settings):
        try:
            status = self.sandboxes._status(directory, settings)
        except (ComposeError, OSError, ValueError):
            status = {}
        service = status.get("services", {}).get("odoo") or {}
        state = service.get("state")
        if status and state != "running" and (directory / "stopped").exists():
            state = "stopped"
        health = service.get("health")
        hostname = settings.get("hostname")
        return {
            "id": settings["project"], "name": directory.name,
            "url": f"https://{hostname}/web/login" if hostname else None,
            "state": state, "health": health,
            "initialized": status.get("initialized", False),
        }

    def enqueue(self, job_id, action, target, args):
        args_json = json.dumps(args, sort_keys=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT action, target, args FROM jobs WHERE id=?", (job_id,)).fetchone()
            if existing:
                if existing != (action, target, args_json):
                    raise ApiError(409, "Idempotency key already used.")
            else:
                if action == "create":
                    instance_id = f"envd-{target}-{job_id.replace('-', '')}"
                    if db.execute(
                        "SELECT 1 FROM jobs WHERE action='delete' AND target=? LIMIT 1", (instance_id,),
                    ).fetchone():
                        raise ApiError(409, "This instance identity has already been queued for deletion.")
                elif action in {"start", "stop"}:
                    self.lookup(target)
                db.execute("INSERT INTO jobs (id, action, target, args) VALUES (?, ?, ?, ?)",
                           (job_id, action, target, args_json))
        return {"job_id": job_id}

    def job(self, job_id):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT id, state, result, error FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            raise ApiError(404, "Job not found.")
        result = dict(row)
        result["result"] = json.loads(result["result"]) if result["result"] else None
        return result

    def work(self):
        with closing(sqlite3.connect(self.path)) as db:
            job = db.execute(
                "SELECT id, action, target, args FROM jobs WHERE state IN ('running','queued') ORDER BY rowid LIMIT 1"
            ).fetchone()
            if not job:
                return False
            job_id, action, target, args = job
            with db:
                db.execute("UPDATE jobs SET state='running' WHERE id=?", (job_id,))
            try:
                result = self.execute(job_id, action, target, json.loads(args))
            except (ApiError, SandboxError) as exc:
                state, result, error = "failed", None, str(exc)
            except Exception:
                _logger.warning("Management job %s failed", job_id)
                state, result, error = "failed", None, "Engine operation failed. Check the engine host."
            else:
                state, error = "done", None
            if state == "failed" and action == "create":
                instance_id = f"envd-{target}-{job_id.replace('-', '')}"
                try:
                    result = self.instance(*self.lookup(instance_id))
                except ApiError:
                    pass
            with db:
                db.execute("UPDATE jobs SET state=?, result=?, error=? WHERE id=?",
                           (state, json.dumps(result), error, job_id))
        return True

    def execute(self, job_id, action, target, args):
        if action == "create":
            instance_id = f"envd-{target}-{job_id.replace('-', '')}"
            try:
                self.lookup(instance_id)
            except ApiError:
                self.sandboxes.reserve(target, subdomain=args["subdomain"], metadata={"project": instance_id})
            self.sandboxes.start(target, expected_project=instance_id)
            return self.instance(*self.lookup(instance_id))
        try:
            directory, _settings = self.lookup(target)
        except ApiError:
            if action == "delete":
                return {"id": target, "deleted": True}
            raise
        operation = {"start": self.sandboxes.start, "stop": self.sandboxes.stop, "delete": self.sandboxes.delete}[action]
        operation(directory.name, expected_project=target)
        if action == "delete":
            return {"id": target, "deleted": True}
        return self.instance(*self.lookup(target))

    def submit(self, action, body, job_id):
        if action == "create":
            name, subdomain = body.get("name"), body.get("subdomain")
            if (set(body) - {"name", "subdomain"} or not isinstance(name, str)
                    or not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name)
                    or (subdomain is not None and (not isinstance(subdomain, str)
                           or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", subdomain)))):
                raise ApiError(400, "Supply a valid name and optional subdomain.")
            return self.enqueue(job_id, action, name, {"subdomain": subdomain})
        target = body.get("instance_id")
        if set(body) != {"instance_id"} or not isinstance(target, str) or not re.fullmatch(r"envd-[a-z0-9-]+", target):
            raise ApiError(400, "Supply a valid instance ID.")
        return self.enqueue(job_id, action, target, {})

    def batch(self, body):
        action, items = body.get("action"), body.get("items")
        if (set(body) != {"action", "items"} or action not in ("create", "start", "stop", "delete")
                or not isinstance(items, list) or not 1 <= len(items) <= BATCH_LIMIT):
            raise ApiError(400, f"Supply one lifecycle action and between 1 and {BATCH_LIMIT} items.")
        results = []
        for item in items:
            try:
                if not isinstance(item, dict) or not isinstance(item.get("idempotency_key"), str):
                    raise ApiError(400, "Supply a UUID idempotency key.")
                try:
                    key = str(uuid.UUID(item["idempotency_key"]))
                except ValueError:
                    raise ApiError(400, "Supply a UUID idempotency key.") from None
                payload = {name: value for name, value in item.items() if name != "idempotency_key"}
                results.append({"status": 202, **self.submit(action, payload, key)})
            except ApiError as exc:
                results.append({"status": exc.code, "error": str(exc)})
        return {"results": results}

    def dispatch(self, method, path, body, job_id):
        if method == "POST" and path == BATCH_PATH:
            return 202, self.batch(body)
        if method == "GET" and path == "/api/v1/instances":
            return 200, {"instances": [self.instance(*item) for item in self.inventory()]}
        if method == "POST" and path == "/api/v1/instances":
            return 202, self.submit("create", body, job_id)
        match = re.fullmatch(r"/api/v1/instances/(envd-[a-z0-9-]+)(?:/(start|stop|logs))?", path)
        if match:
            target, action = match.groups()
            if method == "DELETE" and action is None:
                return 202, self.enqueue(job_id, "delete", target, {})
            if method == "POST" and action in {"start", "stop"}:
                return 202, self.enqueue(job_id, action, target, {})
            item = self.lookup(target)
            if method == "GET" and not action:
                return 200, self.instance(*item)
            if method == "GET" and action == "logs":
                try:
                    logs = self.sandboxes.logs(item[0].name, lines=100, expected_project=target)
                except (ComposeError, OSError, SandboxError) as exc:
                    raise ApiError(503, "Instance logs unavailable.") from exc
                for key in ("admin_password", "odoo_db_password", "postgres_password"):
                    value = item[1].get(key)
                    if value and len(value) >= 12:
                        logs = logs.replace(value, "[redacted]")
                return 200, {"logs": logs[-65536:]}
        if method == "GET" and re.fullmatch(r"/api/v1/jobs/[a-f0-9-]{36}", path):
            return 200, self.job(path.rsplit("/", 1)[1])
        raise ApiError(404, "Endpoint not found.")


def serve_management(sandboxes, host, port):
    token = os.environ.get("ENVD_API_TOKEN", "")
    if len(token) < 32:
        raise SandboxError("Set ENVD_API_TOKEN to a secret of at least 32 characters.")
    management = Management(sandboxes)
    wake = threading.Event()
    stop = threading.Event()

    def worker():
        while not stop.is_set():
            wake.clear()
            if not management.work():
                wake.wait(1)

    class Handler(BaseHTTPRequestHandler):
        def handle_request(self):
            self.connection.settimeout(10)
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), f"Bearer {token}".encode()):
                status, response = 401, {"error": "Authentication required."}
            else:
                try:
                    body = {}
                    job_id = None
                    path = urlsplit(self.path).path
                    is_batch = self.command == "POST" and path == BATCH_PATH
                    if self.command in {"POST", "DELETE"}:
                        try:
                            length = int(self.headers.get("Content-Length", "0"))
                            if not is_batch:
                                job_id = str(uuid.UUID(self.headers["Idempotency-Key"]))
                            if not 0 <= length <= (BATCH_BODY_LIMIT if is_batch else 4096):
                                raise ValueError
                            if length:
                                body = json.loads(self.rfile.read(length))
                            if not isinstance(body, dict):
                                raise ValueError
                        except (ValueError, TypeError, AttributeError) as exc:
                            raise ApiError(400, "Use a UUID idempotency key and a JSON object.") from exc
                    status, response = management.dispatch(self.command, path, body, job_id)
                    if status == 202:
                        wake.set()
                except ApiError as exc:
                    status, response = exc.code, {"error": str(exc)}
                except Exception:
                    status, response = 503, {"error": "Management API unavailable."}
            data = json.dumps(response).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = handle_request

    with (sandboxes.root / ".management.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise SandboxError("A management API worker already owns this state directory.") from exc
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
