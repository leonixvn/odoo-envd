"""Generate and run the Compose project for a sandbox."""

import subprocess
from pathlib import Path

ODOO_IMAGE = "odoo:20.0-20261112"
POSTGRES_IMAGE = "pgvector/pgvector:pg18"
ENTERPRISE_DIR = Path("/opt/enterprise")

ODOO_PROBE = (
    "from socket import gethostbyname, gethostname; from urllib.request import urlopen; "
    "response = urlopen(f'http://{gethostbyname(gethostname())}:8069/web/login', timeout=5); "
    "assert response.status == 200 and b'oe_login_form' in response.read()"
)


class ComposeError(RuntimeError):
    pass


def configuration(
    port: int, odoo_db_password: str, project: str, hostname: str,
    ingress_network: str, database_network: str, database: str, *,
    enterprise: bool = True, release: str | None = None,
) -> dict:
    router = f"traefik.http.routers.{project}"
    redirect = f"{project}-redirect"
    volumes = ["odoo:/var/lib/odoo", "./odoo.conf:/etc/odoo/envd.conf:ro"]
    if enterprise:
        volumes.append(f"{ENTERPRISE_DIR}:/mnt/enterprise:ro")
    if release:
        volumes.append(f"{release}:/mnt/release:ro")
    return {
        "services": {
            "odoo": {
                "image": ODOO_IMAGE,
                "environment": {
                    "PGHOST": database_network,
                    "PGPORT": "5432",
                    "PGUSER": database,
                    "PGPASSWORD": odoo_db_password,
                    "ODOO_RC": "/etc/odoo/envd.conf",
                },
                "entrypoint": ["odoo"],
                "command": [
                    "server", "-d", database, f"--db-filter=^{database}$$",
                    "--no-database-list", "--max-cron-threads=0", "--proxy-mode",
                ],
                "ports": [f"127.0.0.1:{port}:8069"],
                "volumes": volumes,
                "networks": ["database", "ingress"],
                "labels": {
                    "traefik.enable": "true",
                    "envd.proxy": ingress_network,
                    "traefik.docker.network": ingress_network,
                    f"{router}.rule": f"Host(`{hostname}`)",
                    f"{router}.entrypoints": "https",
                    f"{router}.tls.certresolver": "letsencrypt",
                    f"{router}.service": project,
                    f"{router}-http.rule": f"Host(`{hostname}`)",
                    f"{router}-http.entrypoints": "http",
                    f"{router}-http.middlewares": redirect,
                    f"{router}-http.service": project,
                    f"traefik.http.middlewares.{redirect}.redirectscheme.scheme": "https",
                    f"traefik.http.services.{project}.loadbalancer.server.port": "8069",
                },
                "healthcheck": {
                    "test": ["CMD", "python3", "-c", ODOO_PROBE],
                    "interval": "2s",
                    "timeout": "6s",
                    "retries": 60,
                },
                "restart": "unless-stopped",
            },
        },
        "networks": {
            "database": {"external": True, "name": database_network},
            "ingress": {"external": True, "name": ingress_network},
        },
        "volumes": {"odoo": {}},
    }


class Compose:
    def __init__(self, directory: Path, project: str):
        self.command = [
            "docker", "compose", "--project-name", project,
            "--project-directory", str(directory), "--env-file", "/dev/null",
            "-f", str(directory / "compose.json"),
        ]

    def run(
        self, *args: str, sql: str | None = None, secrets: tuple[str, ...] = (),
    ) -> str:
        result = subprocess.run(
            [*self.command, *args], input=sql, capture_output=True, text=True, check=False,
        )
        if result.returncode:
            detail = (result.stderr or result.stdout).strip()
            for secret in secrets:
                detail = detail.replace(secret, "[redacted]")
            raise ComposeError(f"Compose {args[0]} failed: {detail}")
        return result.stdout

    def stream(self, *args: str, input: Path | None = None, output: Path | None = None):
        from contextlib import ExitStack

        with ExitStack() as stack:
            source = stack.enter_context(input.open("rb")) if input else subprocess.DEVNULL
            destination = stack.enter_context(output.open("wb")) if output else subprocess.DEVNULL
            result = subprocess.run(
                [*self.command, *args], stdin=source, stdout=destination, stderr=subprocess.PIPE,
            )
            if result.returncode:
                raise ComposeError(f"Compose {args[0]} failed: {result.stderr.decode(errors='replace').strip()}")
