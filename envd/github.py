"""GitHub metadata, source retrieval, and preview comment updates."""

import base64
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class GitHubError(RuntimeError):
    pass


def repository_url(value):
    match = re.fullmatch(r"https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?", value, re.ASCII)
    if not match or any(part in (".", "..") for part in match.groups()):
        raise GitHubError("Use a GitHub repository URL such as https://github.com/leonixvn/leonix-tutorials.")
    return "/".join(match.groups()).lower()


class GitHub:
    def __init__(self, repository):
        self.repository = repository
        self.token = os.environ.get("ENVD_GITHUB_TOKEN")

    def request(self, path="", *, method="GET", data=None):
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "odoo-envd"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(
            f"https://api.github.com{path}" if path == "/user" else f"https://api.github.com/repos/{self.repository}{path}",
            data=json.dumps(data).encode() if data is not None else None,
            headers=headers, method=method,
        )
        try:
            with urlopen(request, timeout=30) as response:
                return json.load(response)
        except HTTPError as exc:
            raise GitHubError(f"GitHub {method} for {self.repository}{path} returned HTTP {exc.code}.") from exc
        except URLError as exc:
            raise GitHubError(f"Could not reach GitHub for {self.repository}.") from exc

    def actor(self):
        return self.request("/user")["login"]

    def release(self, branch, directory):
        env = os.environ.copy()
        env["GIT_TERMINAL_PROMPT"] = "0"
        if self.token:
            credential = base64.b64encode(f"x-access-token:{self.token}".encode()).decode()
            offset = int(env.get("GIT_CONFIG_COUNT", "0"))
            env.update({
                "GIT_CONFIG_COUNT": str(offset + 1),
                f"GIT_CONFIG_KEY_{offset}": "http.https://github.com/.extraheader",
                f"GIT_CONFIG_VALUE_{offset}": f"Authorization: Basic {credential}",
            })
        releases = directory / "releases"
        releases.mkdir(mode=0o700, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".fetch-", dir=releases) as temporary:
            checkout = Path(temporary) / "checkout"
            try:
                clone = subprocess.run(
                    ["git", "clone", "--depth=1", "--single-branch", "--branch", branch, "--",
                     f"https://github.com/{self.repository}.git", str(checkout)],
                    capture_output=True, text=True, env=env, timeout=180,
                )
            except subprocess.TimeoutExpired as exc:
                raise GitHubError(f"Clone of {self.repository} timed out.") from exc
            if clone.returncode:
                raise GitHubError(f"Could not clone branch {branch!r} from {self.repository}.")
            sha = subprocess.check_output(["git", "-C", str(checkout), "rev-parse", "HEAD"], text=True).strip()
            modules = read_modules(checkout)
            release = releases / sha
            if not release.exists():
                shutil.rmtree(checkout / ".git")
                (checkout / "third_party").mkdir(exist_ok=True)
                checkout.rename(release)
            return str(release), sha, modules

    def comment(self, number, body, comment_id=None, *, create=True):
        if not self.token:
            raise GitHubError("Set ENVD_GITHUB_TOKEN with permission to write PR comments.")
        if comment_id:
            try:
                return self.request(f"/issues/comments/{comment_id}", method="PATCH", data={"body": body})["id"]
            except GitHubError as exc:
                if "HTTP 404" not in str(exc):
                    raise
        if create:
            return self.request(f"/issues/{number}/comments", method="POST", data={"body": body})["id"]
        return None


def read_modules(checkout):
    addons = checkout / "addons"
    inventory = checkout / "apps.txt"
    if not addons.is_dir() or not inventory.is_file():
        raise GitHubError("The repository must contain addons/ and apps.txt.")
    roots = (addons, checkout / "third_party")
    for path in (*roots, inventory):
        if path.is_symlink() or (path.is_dir() and any(file.is_symlink() for file in path.rglob("*"))):
            raise GitHubError("Release addon directories and apps.txt must not contain symbolic links.")
    modules = []
    for line in inventory.read_text().splitlines():
        name = line.split("#", 1)[0].strip()
        if not name:
            continue
        if not re.fullmatch(r"[a-z][a-z0-9_]*", name) or sum(
            (root / name / "__manifest__.py").is_file() for root in roots
        ) != 1:
            raise GitHubError(f"Module {name!r} must identify exactly one addon in the release.")
        if name not in modules:
            modules.append(name)
    if not modules:
        raise GitHubError("apps.txt must declare at least one module.")
    return modules
