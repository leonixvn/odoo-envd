"""Deploy repository branches and maintain a single preview per pull request."""

import hashlib
import json
import secrets
import shutil
from pathlib import Path

from envd import proxy
from envd.compose import ComposeError
from envd.github import GitHub, GitHubError, repository_url
from envd.sandbox import SandboxError
from envd.state import write_json

SANITIZER = Path(".envd/sanitize.py")


class Deployments:
    def __init__(self, sandboxes):
        self.sandboxes = sandboxes
        self.databases = sandboxes.databases

    def deploy(self, name, url=None, branch=None, subdomain=None):
        if name not in self.sandboxes.names():
            if not url:
                raise SandboxError("Pass --repository when creating a repository deployment.")
            repo = repository_url(url)
            branch = branch or GitHub(repo).request()["default_branch"]
            self.sandboxes.reserve(name, subdomain=subdomain, metadata={"repository": repo, "branch": branch})
        with self.sandboxes._locked(name) as directory:
            settings = self.sandboxes._settings(directory)
            if "database" not in settings or settings.get("pull_request"):
                raise SandboxError("Use a new or shared-database sandbox for a repository deployment.")
            if not settings.get("repository"):
                if not url:
                    raise SandboxError("Pass --repository to attach this sandbox.")
                repo = repository_url(url)
                branch = branch or GitHub(repo).request()["default_branch"]
                return self._deploy(directory, {**settings, "repository": repo, "branch": branch})
            if (url and repository_url(url) != settings["repository"]) or (branch and branch != settings["branch"]):
                raise SandboxError("This sandbox is already attached to another repository or branch.")
            return self._deploy(directory, settings)

    def push(self, repository, branch):
        for name in self.sandboxes.names():
            current = self.sandboxes._settings(self.sandboxes.root / name)
            if not current.get("pull_request") and (current.get("repository"), current.get("branch")) == (repository, branch):
                self.deploy(name)

    def _base(self, repository, branch):
        matches = []
        for name in self.sandboxes.names():
            directory = self.sandboxes.root / name
            settings = self.sandboxes._settings(directory)
            if (settings.get("repository"), settings.get("branch")) == (repository, branch) and not settings.get("pull_request"):
                if (directory / "initialized").exists() and settings.get("release"):
                    matches.append(name)
        if len(matches) != 1:
            raise SandboxError(f"Expected one deployed database for the PR target branch {branch!r}.")
        return matches[0]

    def preview(self, url, number):
        repo = repository_url(url)
        github = GitHub(repo)
        if not github.token:
            raise GitHubError("Set ENVD_GITHUB_TOKEN before reconciling pull requests.")
        key = hashlib.sha256(repo.encode()).hexdigest()[:12]
        name = f"pr-{key}-{number}"
        # Reconcile fresh PR state inside a repository/PR lock, including
        # comment publication and removal.
        with self.sandboxes._locked(f"github-{key}-{number}"):
            pull = github.request(f"/pulls/{number}")
            existing = name in self.sandboxes.names()
            if pull["state"] == "closed":
                if existing:
                    saved = self.sandboxes._settings(self.sandboxes.root / name)
                    self.sandboxes.delete(name)
                    self._comment(github, number, "Preview removed.", key, saved.get("comment_id"), create=False)
                else:
                    self._comment(github, number, "Preview removed.", key, None, create=False)
                return {"pull_request": number, "state": "closed"}
            head_repo = pull["head"].get("repo") or {}
            if head_repo.get("full_name", "").lower() != repo:
                raise SandboxError("PR previews require a source branch in the attached repository.")
            target = pull["base"]["ref"]
            head = pull["head"]["ref"]
            # Check the target mapping and sanitizer before allocating a preview.
            base = self._base(repo, target)
            with self.sandboxes._locked(base) as base_directory:
                base_settings = self.sandboxes._settings(base_directory)
                if (base_directory / ".recovery/ready").exists():
                    raise SandboxError("The PR target has an interrupted deployment awaiting recovery.")
                relative = Path(base_settings["release"]) / SANITIZER
                if not relative.is_file() or relative.is_symlink() or relative.parent.is_symlink():
                    raise SandboxError(f"The deployed PR target must provide {SANITIZER}.")
                sanitizer = relative.read_text()
                self.databases.ensure()
                if self.databases.sql(
                    f"SELECT 1 FROM pg_database WHERE datname = '{base_settings['database']}';"
                ) != "1":
                    raise SandboxError(f"No database exists for the PR target branch {target!r}.")
                if not existing:
                    self.sandboxes.reserve(name, enterprise=base_settings.get("enterprise", True), metadata={
                        "repository": repo, "branch": head, "pull_request": number,
                        "target_branch": target, "admin_password": secrets.token_urlsafe(24),
                    })
                with self.sandboxes._locked(name) as directory:
                    saved = self.sandboxes._settings(directory)
                    updated = {**saved, "branch": head, "target_branch": target}
                    reseed = saved.get("target_branch") != target or not saved.get("commit")
                    result = self._deploy(
                        directory, updated, base=(base_settings, sanitizer) if reseed else None,
                    )
                    confirmed = self.sandboxes._settings(directory)
                    reply = (
                        f"Preview ready: **[Open Odoo]({result['url']})**\n\n"
                        f"Source commit: `{confirmed['commit'][:12]}`"
                    )
                    confirmed["comment_id"] = self._comment(
                        github, number, reply, key, confirmed.get("comment_id"),
                    )
                    write_json(directory / "sandbox.json", confirmed)
                    return result

    @staticmethod
    def _comment(github, number, reply, key, comment_id, *, create=True):
        marker = f"<!-- odoo-envd:{key}:{number} -->"
        if comment_id is None and github.token:
            # Reuse comments across cleanup/reopen and after a process crash.
            page = 1
            login = github.actor()
            while True:
                comments = github.request(f"/issues/{number}/comments?per_page=100&page={page}")
                matched = next((comment for comment in comments if comment["body"].startswith(marker)
                                and comment["user"]["login"] == login), None)
                if matched or len(comments) < 100:
                    comment_id = matched["id"] if matched else None
                    break
                page += 1
        if create or comment_id is not None:
            return github.comment(number, f"{marker}\n{reply}", comment_id, create=create)
        return None

    def _deploy(self, directory, settings, *, base=None):
        if (directory / ".recovery/ready").exists():
            self._restore(directory)
        previous = self.sandboxes._settings(directory)
        github = GitHub(settings["repository"])
        release, sha, modules = github.release(settings["branch"], directory)
        ready = directory / "initialized"
        if ready.exists() and sha == previous.get("commit") and base is None:
            return self.sandboxes._start(directory, previous)

        proxy.ensure(self.sandboxes.root)
        self.databases.ensure()
        compose = self.sandboxes.configure(directory, previous)
        had_database = ready.exists()
        if had_database:
            self._backup(directory, previous, compose)

        database = settings["database"]
        try:
            if not ready.exists() or base:
                self.databases.drop(database)
                self.databases.create(database, settings["odoo_db_password"])
                self._clear_filestore(compose)
                if base:
                    base_settings, sanitizer = base
                    recovery = directory / ".seed.dump"
                    try:
                        self.databases.dump(base_settings["database"], recovery)
                        self.databases.restore(
                            database, recovery, extensions=self.databases.extensions(base_settings["database"]),
                        )
                    finally:
                        recovery.unlink(missing_ok=True)
                    compose = self.sandboxes.configure(directory, settings, release=base_settings["release"])
                    self.sandboxes.odoo(compose, "neutralize", "-d", database)
                    # Changing the copied login is part of preview setup. The
                    # project sanitizer is executed before any PR code loads.
                    script = (
                        sanitizer + "\n"
                        "env['ir.config_parameter'].sudo().init(force=True)\n"
                        f"env.ref('base.user_admin').write({{'login': 'admin', 'password': {settings['admin_password']!r}}})\n"
                        "env['ir.attachment'].regenerate_assets_bundles()\n"
                        "env.cr.commit()\n"
                    )
                    self.sandboxes.odoo(compose, "shell", "-d", database, "--no-http",
                                       script=script, secrets=(settings["admin_password"],))
                else:
                    standard = "web_enterprise" if settings.get("enterprise", True) else "base"
                    self.sandboxes.odoo(compose, "server", "-d", database, "-i", standard,
                                       "--stop-after-init", "--no-http")
            compose = self.sandboxes.configure(directory, settings, release=release)
            installed = set(self.databases.sql(
                "SELECT name FROM ir_module_module WHERE state = 'installed';", database,
            ).splitlines())
            install = [module for module in modules if module not in installed]
            upgrade = [module for module in modules if module in installed]
            arguments = ["server", "-d", database, "--stop-after-init", "--no-http"]
            if install:
                arguments.extend(("-i", ",".join(install)))
            if upgrade:
                arguments.extend(("-u", ",".join(upgrade)))
            self.sandboxes.odoo(compose, *arguments)
            for module in modules:
                if self.databases.sql(
                    f"SELECT state FROM ir_module_module WHERE name = '{module}';", database,
                ) != "installed":
                    raise SandboxError(f"Odoo did not install requested module {module!r}.")
            if settings.get("pull_request"):
                self.sandboxes.odoo(compose, "neutralize", "-d", database)
            compose.run("up", "-d", "--wait", "--wait-timeout", "180", "odoo")
            write_json(directory / "sandbox.json", {**settings, "release": release, "commit": sha})
            ready.touch(mode=0o600)
        except (ComposeError, SandboxError, OSError):
            if (directory / ".recovery/ready").exists():
                self._restore(directory)
            elif not had_database:
                compose.run("stop", "odoo")
            raise
        shutil.rmtree(directory / ".recovery", ignore_errors=True)
        for entry in (directory / "releases").iterdir():
            if entry.is_dir() and str(entry) not in {release, previous.get("release")}:
                shutil.rmtree(entry)
        return self.sandboxes._status(directory, self.sandboxes._settings(directory))

    def _backup(self, directory, previous, compose):
        recovery = directory / ".recovery"
        recovery.mkdir(mode=0o700, exist_ok=True)
        compose.run("stop", "odoo")
        try:
            self.databases.dump(previous["database"], recovery / "database.dump")
            compose.stream(
                "run", "--rm", "--no-deps", "-T", "--entrypoint", "tar", "odoo",
                "-C", "/var/lib/odoo", "-cf", "-", ".", output=recovery / "filestore.tar",
            )
            write_json(recovery / "sandbox.json", {
                "settings": previous, "extensions": self.databases.extensions(previous["database"]),
            })
            (recovery / "ready").touch(mode=0o600)
        except (ComposeError, OSError):
            compose.run("up", "-d", "--wait", "--wait-timeout", "180", "odoo")
            raise

    def _restore(self, directory):
        recovery = directory / ".recovery"
        snapshot = json.loads((recovery / "sandbox.json").read_text())
        previous = snapshot["settings"]
        compose = self.sandboxes.configure(directory, previous)
        compose.run("stop", "odoo")
        self.databases.ensure()
        database = previous["database"]
        self.databases.drop(database)
        self.databases.create(database, previous["odoo_db_password"])
        self.databases.restore(database, recovery / "database.dump", extensions=snapshot["extensions"])
        self._clear_filestore(compose)
        compose.stream(
            "run", "--rm", "--no-deps", "-T", "--entrypoint", "tar", "odoo",
            "-C", "/var/lib/odoo", "-xf", "-", input=recovery / "filestore.tar",
        )
        write_json(directory / "sandbox.json", previous)
        compose.run("up", "-d", "--wait", "--wait-timeout", "180", "odoo")
        shutil.rmtree(recovery)

    @staticmethod
    def _clear_filestore(compose):
        compose.run(
            "run", "--rm", "--no-deps", "-T", "--entrypoint", "sh", "odoo", "-c",
            "find /var/lib/odoo -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +",
        )
