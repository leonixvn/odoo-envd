"""Sandbox lifecycle, shared by command-line and future API callers."""

import fcntl
import json
import re
import secrets
import tempfile
from contextlib import contextmanager
from pathlib import Path

from envd import compose as runtime, proxy
from envd.compose import Compose, ComposeError, configuration
from envd.database import Databases
from envd.state import write_json


class SandboxError(RuntimeError):
    pass


class Sandboxes:
    def __init__(self, root: Path):
        self.root = root.expanduser().resolve()
        self.databases = Databases(self.root)

    @contextmanager
    def _locked(self, name: str):
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,39}", name):
            raise SandboxError("Use a name of up to 40 lowercase letters, digits, or dashes, starting with a letter.")
        locks = self.root / ".locks"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        locks.mkdir(mode=0o700, exist_ok=True)
        with (locks / name).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield self.root / name

    def names(self) -> list[str]:
        if not self.root.exists():
            return []
        return sorted(
            entry.name for entry in self.root.iterdir()
            if not entry.name.startswith(".") and (entry / "sandbox.json").is_file()
        )

    @contextmanager
    def _hostname_lock(self):
        with (self.root / ".locks" / ".hostnames").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def _hostname(self, subdomain: str | None) -> str:
        domain = proxy.domain()
        if subdomain is not None and not re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", subdomain,
        ):
            raise SandboxError(
                "Use a single subdomain label of 1–63 lowercase letters, digits, or dashes, "
                "starting and ending with a letter or digit."
            )
        occupied = {self._settings(self.root / name).get("hostname") for name in self.names()}
        if subdomain is not None:
            hostname = f"{subdomain}.{domain}"
            if hostname == proxy.MANAGEMENT_HOSTNAME:
                raise SandboxError(f"Hostname {hostname!r} is reserved for the management API.")
            if hostname in occupied:
                raise SandboxError(f"Hostname {hostname!r} is already assigned to a sandbox.")
            return hostname
        while True:
            hostname = f"{secrets.token_hex(8)}.{domain}"
            if hostname != proxy.MANAGEMENT_HOSTNAME and hostname not in occupied:
                return hostname

    def create(
        self, name: str, port: int = 0, *, subdomain: str | None = None,
        enterprise: bool = True,
    ) -> dict:
        self.reserve(name, port, subdomain=subdomain, enterprise=enterprise)
        try:
            return self.start(name)
        except ComposeError as exc:
            raise SandboxError(f"{exc}\nSandbox saved. Run 'envd start {name}' to retry.") from exc

    def reserve(self, name, port=0, *, subdomain=None, enterprise=True, metadata=None):
        if not 0 <= port <= 65535:
            raise SandboxError("Port must be between 0 and 65535 (0 lets Docker choose).")
        with self._locked(name) as directory:
            if directory.exists():
                raise SandboxError(f"Sandbox {name!r} already exists. Use start to resume it.")
            settings = {
                "project": f"envd-{name}-{secrets.token_hex(8)}",
                "admin_password": "admin",
                "odoo_db_password": secrets.token_hex(24),
                "database": f"envd_{secrets.token_hex(8)}",
                "port": port,
                "enterprise": enterprise,
                **(metadata or {}),
            }
            with self._hostname_lock():
                settings["hostname"] = self._hostname(subdomain)
                # Save the identity and credentials before starting the sandbox.
                with tempfile.TemporaryDirectory(prefix=".create-", dir=self.root) as stage:
                    pending = Path(stage) / "sandbox"
                    pending.mkdir(mode=0o700)
                    write_json(pending / "sandbox.json", settings)
                    pending.rename(directory)
            return settings

    def start(self, name: str, *, expected_project: str | None = None) -> dict:
        with self._locked(name) as directory:
            settings = self._settings(directory)
            self._check_project(settings, expected_project)
            if (directory / ".recovery/ready").exists():
                raise SandboxError("An interrupted deployment needs recovery. Run 'envd deploy' or 'envd preview'.")
            if settings.get("repository") and not (directory / "initialized").exists():
                raise SandboxError("Run 'envd deploy' or 'envd preview' to complete repository provisioning.")
            proxy.ensure(self.root)
            result = self._start(directory, settings)
            (directory / "stopped").unlink(missing_ok=True)
            return result

    def _start(self, directory: Path, settings: dict) -> dict:
        if "hostname" not in settings:
            with self._hostname_lock():
                settings["hostname"] = self._hostname(None)
                write_json(directory / "sandbox.json", settings)
        if "database" not in settings:
            if not (directory / "initialized").exists():
                raise SandboxError("Delete and recreate this incomplete legacy sandbox.")
            compose = Compose(directory, settings["project"])
            compose.run("up", "-d", "--wait", "--wait-timeout", "180")
            return self._status(directory, settings)
        self.databases.ensure()
        compose = self.configure(directory, settings)
        ready = directory / "initialized"
        if not ready.exists():
            database = settings["database"]
            self.databases.drop(database)
            self.databases.create(database, settings["odoo_db_password"])
            modules = "web_enterprise" if settings.get("enterprise", True) else "base"
            self.odoo(compose, "server", "-d", database, "-i", modules, "--stop-after-init", "--no-http")
            ready.touch(mode=0o600)
        compose.run("up", "-d", "--wait", "--wait-timeout", "180", "odoo")
        return self._status(directory, settings)

    def configure(self, directory, settings, *, release=None):
        enterprise = settings.get("enterprise", True)
        if enterprise and not (runtime.ENTERPRISE_DIR / "web_enterprise" / "__manifest__.py").is_file():
            raise ComposeError(f"Odoo Enterprise addons are missing from {runtime.ENTERPRISE_DIR}.")
        release = release or settings.get("release")
        paths = ["/mnt/extra-addons"]
        if enterprise:
            paths.insert(0, "/mnt/enterprise")
        if release:
            paths.extend(("/mnt/release/addons", "/mnt/release/third_party"))
        database = settings["database"]
        config = directory / "odoo.conf"
        config.write_text(
            f"[options]\naddons_path = {','.join(paths)}\ndata_dir = /var/lib/odoo\n"
            f"http_interface = 0.0.0.0\ndb_system = {database}\n",
        )
        # The container reads this bind mount as a different user. Credentials
        # are kept in the private Compose configuration.
        config.chmod(0o644)
        write_json(directory / "compose.json", configuration(
            settings["port"], settings["odoo_db_password"], settings["project"],
            settings["hostname"], proxy.NETWORK, self.databases.network, database,
            enterprise=enterprise, release=release,
        ))
        return Compose(directory, settings["project"])

    @staticmethod
    def odoo(compose, *args, script=None, secrets=()):
        return compose.run("run", "--rm", "--no-deps", "-T", "odoo", *args, sql=script, secrets=secrets)

    def stop(self, name: str, *, expected_project: str | None = None) -> None:
        with self._locked(name) as directory:
            settings = self._settings(directory)
            self._check_project(settings, expected_project)
            if (directory / "compose.json").exists():
                Compose(directory, settings["project"]).run("stop")
            (directory / "stopped").touch(mode=0o600)

    def delete(self, name: str, *, expected_project: str | None = None) -> None:
        with self._locked(name) as directory:
            settings = self._settings(directory)
            self._check_project(settings, expected_project)
            if (directory / "compose.json").exists():
                Compose(directory, settings["project"]).run("down", "--volumes", "--remove-orphans")
            if "database" in settings and (self.databases.directory / "compose.json").exists():
                self.databases.ensure()
                self.databases.drop(settings["database"])
            # Remove the entire record atomically from the inventory.
            with self._hostname_lock(), tempfile.TemporaryDirectory(
                prefix=".deleted-", dir=self.root,
            ) as stage:
                directory.rename(Path(stage) / "sandbox")

    def status(self, name: str) -> dict:
        with self._locked(name) as directory:
            return self._status(directory, self._settings(directory))

    def credentials(self, name: str) -> dict:
        with self._locked(name) as directory:
            settings = self._settings(directory)
            return {"login": "admin", "initial_password": settings["admin_password"]}

    def logs(self, name: str, lines: int = 100, *, expected_project: str | None = None) -> str:
        with self._locked(name) as directory:
            settings = self._settings(directory)
            self._check_project(settings, expected_project)
            return Compose(directory, settings["project"]).run(
                "logs", "--no-color", "--tail", str(lines),
            )

    @staticmethod
    def _check_project(settings, expected_project):
        if expected_project and (settings["project"] != expected_project or settings.get("repository")):
            raise SandboxError("Standalone instance no longer exists.")

    @staticmethod
    def _settings(directory: Path) -> dict:
        path = directory / "sandbox.json"
        if not path.is_file():
            raise SandboxError(f"Unknown sandbox {directory.name!r}.")
        return json.loads(path.read_text())

    @staticmethod
    def _status(directory: Path, settings: dict) -> dict:
        compose = Compose(directory, settings["project"])
        output = ""
        if (directory / "compose.json").exists():
            output = compose.run("ps", "--all", "--format", "json")
        # Compose versions emit either a JSON array or one object per line.
        if output.lstrip().startswith("["):
            containers = json.loads(output)
        else:
            containers = [json.loads(line) for line in output.splitlines() if line.strip()]
        services = {}
        url = None
        for container in containers:
            service = container["Service"]
            services[service] = {
                "state": container["State"],
                "health": container.get("Health") or None,
            }
            if service == "odoo" and container["State"] == "running":
                for publisher in container.get("Publishers") or []:
                    if publisher.get("TargetPort") == 8069 and publisher.get("PublishedPort"):
                        url = f"http://127.0.0.1:{publisher['PublishedPort']}/web/login"
                        break
        return {
            "name": directory.name,
            "project": settings["project"],
            "initialized": (directory / "initialized").exists(),
            "hostname": settings.get("hostname"),
            "subdomain": settings["hostname"].split(".", 1)[0] if settings.get("hostname") else None,
            "url": f'https://{settings["hostname"]}/web/login' if settings.get("hostname") else url,
            "local_url": url,
            "services": services,
            **{key: settings[key] for key in ("database", "repository", "branch", "commit", "pull_request", "target_branch") if key in settings},
        }
