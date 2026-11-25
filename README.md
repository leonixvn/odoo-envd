# odoo-envd

Manage multiple standalone Odoo sandboxes on one Linux Docker host. Each sandbox is a
separate Compose project with its own Odoo service, PostgreSQL service, database
network, database volume, and Odoo filestore volume.

## Run it

Use Python 3.10+ and Docker Compose v2 with support for `up --wait`. Run the CLI
on the Docker host as a user with Docker access. From this checkout:

```sh
export ENVD_DOMAIN=odoo.example.com
python3 -m envd create trial-a --port 8069
python3 -m envd create trial-b --subdomain sales-demo
python3 -m envd list
python3 -m envd status trial-b
python3 -m envd credentials trial-b
```

A sandbox gets a random, persistent hostname by default, such as
`https://3d908af39dbd586c.odoo.example.com/web/login`. The CLI reports it as
`url` and reports the loopback fallback as `local_url`. An explicit
`--port` keeps the loopback URL fixed. When omitted, Docker selects a port.

Use `--subdomain sales-demo` at creation to choose the label under the base
domain. Labels use lowercase letters, digits, and interior dashes. An assigned
hostname is reserved in the engine inventory, including while stopped. The
planned API will expose the same optional `subdomain` creation field and return
the assigned `subdomain` and `hostname`.

### Host routing

Point wildcard DNS for your base domain (for example `*.odoo.example.com`)
to this host. On create or start, envd starts its own Traefik Compose
project on TCP ports 80 and 443. If another listener occupies either port,
envd fails before starting the sandbox. Use one engine state root per host.

Traefik discovers envd sandbox routes from Docker labels and obtains HTTPS
certificates through HTTP-01. Its certificate storage persists across
restarts. Odoo joins the proxy's ingress network. PostgreSQL remains on
the sandbox's private database network with no published host port.
HTTPS may take a moment to become ready after Odoo starts.

```sh
python3 -m envd logs trial-a
python3 -m envd stop trial-a
python3 -m envd start trial-a
python3 -m envd delete trial-a --yes
```

Stop retains data. Delete permanently removes that sandbox's PostgreSQL and
filestore volumes. A failed create retains its saved state. Run `start` to
retry or `delete --yes` to discard it. The first initialization runs with
temporary database-creation permission, which the engine revokes before
starting the Odoo web service. Cron is disabled for base trials.

New sandboxes run Odoo 20 Enterprise using the official Odoo image and a
read-only mount of the host's `/opt/enterprise` checkout. Keep the checkout
compatible with the pinned Odoo image. Use `create --community` for a sandbox
without Enterprise addons. The database uses `pgvector/pgvector:pg18`,
and provisioning enables the `vector` extension. AI apps and providers can
be configured in Odoo as needed.

This release is for fresh sandboxes. Remove PostgreSQL 16 sandboxes with the
previous version before switching. The engine stores local state under `${XDG_DATA_HOME:-~/.local/share}/odoo-envd` by default. Use
`--root PATH` before the command to choose a different location. Keep this
directory private. It holds credentials and maps sandboxes to their Compose
projects. New sandboxes use Odoo’s default initial login, `admin` / `admin`. The
`credentials` command reports the initial login saved at creation. Change
the default password before sharing a sandbox URL.

## Phases

1. **Local sandbox lifecycle.** The CLI calls the lifecycle service in
   `envd/sandbox.py`. Compose handles container, network, and volume operations.
2. **Optional repository attachment.** A project sandbox will own PostgreSQL.
   Each selected branch will get its own Odoo service, database, and checkout.
3. **API.** A future API can call the lifecycle service used by the CLI.

This rebuild starts with a new sandbox inventory. Existing deployments from
the previous engine are outside that inventory. The new CLI does not migrate
or remove them.

## Verification

Run `python3 -m unittest discover -s tests -v`. For a live smoke test, create
two sandboxes, log in to both, and add a record and an attachment to each.
Stop and start the first sandbox and verify its records and attachments.
Delete the first sandbox and verify the second still serves its own data.
