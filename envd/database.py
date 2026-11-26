"""Provision isolated databases on one engine-managed PostgreSQL service."""

import fcntl
import hashlib
import re
import secrets

from envd.compose import POSTGRES_IMAGE, Compose, ComposeError
from envd.state import write_json


class Databases:
    def __init__(self, root):
        self.directory = root / ".postgres"
        self.project = "envd-pg-" + hashlib.sha256(str(root).encode()).hexdigest()[:16]
        self.network = self.host = self.project
        self.compose = Compose(self.directory, self.project)

    def ensure(self):
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.directory / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            config = self.directory / "compose.json"
            if not config.exists():
                write_json(config, {
                    "services": {
                        "postgres": {
                            "image": POSTGRES_IMAGE,
                            "environment": {"POSTGRES_PASSWORD": secrets.token_hex(24)},
                            "volumes": ["postgres:/var/lib/postgresql"],
                            "networks": {"database": {"aliases": [self.host]}},
                            "healthcheck": {
                                "test": ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                                "interval": "2s", "timeout": "3s", "retries": 60,
                            },
                            "restart": "unless-stopped",
                        },
                    },
                    "networks": {"database": {"name": self.network, "internal": True}},
                    "volumes": {"postgres": {}},
                })
            self.compose.run("up", "-d", "--wait", "--wait-timeout", "120", "postgres")
            self.sql("REVOKE CONNECT ON DATABASE postgres, template1 FROM PUBLIC;")

    def sql(self, statement, database="postgres", *, password=None):
        return self.compose.run(
            "exec", "-T", "postgres", "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
            "-U", "postgres", "-d", database, sql=statement,
            secrets=(password,) if password else (),
        ).strip()

    def create(self, name, password):
        if not re.fullmatch(r"envd_[a-f0-9]{16}", name) or not re.fullmatch(r"[a-f0-9]{48}", password):
            raise ComposeError("Invalid generated database identity.")
        self.sql(
            f"DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{name}') "
            f"THEN CREATE ROLE {name} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE "
            f"NOREPLICATION NOBYPASSRLS PASSWORD '{password}'; END IF; END $$;\n"
            f"SELECT 'CREATE DATABASE {name} OWNER {name} ALLOW_CONNECTIONS false' "
            f"WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = '{name}')\n"
            "\\gexec\n"
            f"REVOKE ALL ON DATABASE {name} FROM PUBLIC;\n"
            f"ALTER DATABASE {name} ALLOW_CONNECTIONS true;\n",
            password=password,
        )
        self.sql("CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pg_trgm;", name)

    def drop(self, name, *, role=True):
        if not re.fullmatch(r"envd_[a-f0-9]{16}", name):
            raise ComposeError("Invalid generated database identity.")
        self.sql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE);\n"
                 + (f"DROP ROLE IF EXISTS {name};\n" if role else ""))

    def dump(self, name, path):
        self.compose.stream(
            "exec", "-T", "postgres", "pg_dump", "-U", "postgres",
            "--format=custom", "--no-owner", "--no-acl", "-d", name, output=path,
        )

    def extensions(self, name):
        return self.sql(
            "SELECT extname FROM pg_extension "
            "WHERE extname NOT IN ('plpgsql','vector','pg_trgm') ORDER BY extname;",
            name,
        ).splitlines()

    def restore(self, name, path, *, extensions=()):
        # Extension ownership remains with the provisioner.
        for extension in extensions:
            identifier = extension.replace('"', '""')
            self.sql(f'CREATE EXTENSION IF NOT EXISTS "{identifier}" CASCADE;', name)
        # pg_restore's TOC excludes entries owned by the extension installer.
        # Build its selection list inside the PostgreSQL container.
        script = r'''
set -eu
archive=$(mktemp)
list=$(mktemp)
trap 'rm -f "$archive" "$list"' EXIT
cat >"$archive"
pg_restore --list "$archive" | awk '!/ EXTENSION - | COMMENT - EXTENSION /' >"$list"
pg_restore --exit-on-error --single-transaction --no-owner --no-acl \
    --use-list="$list" --role="$1" -U postgres -d "$1" "$archive"
'''
        self.compose.stream("exec", "-T", "postgres", "sh", "-c", script, "restore", name, input=path)
