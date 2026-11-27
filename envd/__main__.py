"""Local command-line interface for the sandbox manager."""

import argparse
import json
import os
import sys
from pathlib import Path

from envd.api import serve_management
from envd.client import submit_batch
from envd.compose import ComposeError
from envd.deploy import Deployments
from envd.github import GitHubError
from envd.webhook import Deliveries, serve
from envd.sandbox import SandboxError, Sandboxes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="envd", description="Manage Odoo sandboxes.")
    default_root = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share") / "odoo-envd"
    parser.add_argument("--root", type=Path, default=default_root, help="sandbox state directory")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="list saved sandboxes")
    for command, description in (
        ("create", "provision and start a base Odoo sandbox"),
        ("start", "start a sandbox or retry interrupted provisioning"),
        ("stop", "stop a sandbox and retain its data"),
        ("status", "show container state and the login URL"),
        ("credentials", "show the initial Odoo administrator login"),
        ("logs", "show recent container logs"),
        ("delete", "destroy a sandbox and its database and filestore"),
    ):
        subparser = commands.add_parser(command, help=description)
        subparser.add_argument("name")
        if command == "create":
            subparser.add_argument("--port", type=int, default=0, help="loopback port (default: auto)")
            subparser.add_argument("--subdomain", help="custom hostname label (default: random)")
            subparser.add_argument("--community", action="store_true", help="use Odoo without Enterprise addons")
        elif command == "delete":
            subparser.add_argument("--yes", required=True, action="store_true", help="confirm data deletion")
        elif command == "logs":
            subparser.add_argument("--lines", type=int, default=100)
    deploy = commands.add_parser("deploy", help="attach or update a GitHub base deployment")
    deploy.add_argument("name")
    deploy.add_argument("--repository", help="GitHub repository URL")
    deploy.add_argument("--branch", help="base branch (defaults to the repository default)")
    deploy.add_argument("--subdomain")
    preview = commands.add_parser("preview", help="reconcile a GitHub pull request preview")
    preview.add_argument("repository")
    preview.add_argument("number", type=int)
    webhook = commands.add_parser("webhook", help="serve the signed GitHub webhook endpoint")
    webhook.add_argument("--listen", default="127.0.0.1")
    webhook.add_argument("--port", type=int, default=8765)
    commands.add_parser("deliveries", help="show recent GitHub delivery results")
    api = commands.add_parser("api", help="serve the private standalone management API")
    api.add_argument("--listen", default="127.0.0.1")
    api.add_argument("--port", type=int, default=8766)
    batch = commands.add_parser("batch", help="submit a management batch through the API")
    batch.add_argument("file", help="JSON file or - for standard input")
    args = parser.parse_args(argv)
    manager = Sandboxes(args.root)
    try:
        match args.command:
            case "api":
                serve_management(manager, args.listen, args.port)
                return 0
            case "batch":
                result = submit_batch(args.file)
            case "deploy":
                result = Deployments(manager).deploy(args.name, args.repository, args.branch, args.subdomain)
            case "preview":
                if args.number < 1:
                    parser.error("PR number must be positive.")
                result = Deployments(manager).preview(args.repository, args.number)
            case "webhook":
                serve(Deployments(manager), args.listen, args.port)
                return 0
            case "deliveries":
                result = Deliveries(manager.root).list()
            case "list":
                result = manager.names()
            case "create":
                result = manager.create(
                    args.name, args.port, subdomain=args.subdomain, enterprise=not args.community,
                )
            case "logs":
                print(manager.logs(args.name, args.lines), end="")
                return 0
            case "start":
                result = manager.start(args.name)
            case "stop":
                manager.stop(args.name)
                result = {"name": args.name, "stopped": True}
            case "status":
                result = manager.status(args.name)
            case "credentials":
                result = manager.credentials(args.name)
            case "delete":
                manager.delete(args.name)
                result = {"name": args.name, "deleted": True}
        print(json.dumps(result, indent=2))
        return 0
    except (ComposeError, GitHubError, SandboxError, ValueError, OSError) as exc:
        print(f"envd: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
