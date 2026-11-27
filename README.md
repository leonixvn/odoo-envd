# odoo-envd

Manage multiple standalone Odoo sandboxes on one Linux Docker host. Each sandbox is a
separate Compose project with its own Odoo service and filestore. New deployments
share one private PostgreSQL service per engine state directory. Each Odoo login
can access only its own database. Existing standalone Compose projects keep
their original PostgreSQL service.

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
the engine's private database network with no published host port.
HTTPS may take a moment to become ready after Odoo starts.

```sh
python3 -m envd logs trial-a
python3 -m envd stop trial-a
python3 -m envd start trial-a
python3 -m envd delete trial-a --yes
```

Stop retains data. Delete permanently removes that sandbox’s database, login,
and filestore. The shared PostgreSQL service continues running. A failed create retains its saved state. Run `start` to
retry or `delete --yes` to discard it. The first initialization runs with
temporary database-creation permission, which the engine revokes before
starting the Odoo web service. Cron is disabled for base trials.

New sandboxes run Odoo 20 Enterprise using the official Odoo image and a
read-only mount of the host's `/opt/enterprise` checkout. Keep the checkout
compatible with the pinned Odoo image. Use `create --community` for a sandbox
without Enterprise addons. The database uses `pgvector/pgvector:pg18`,
and provisioning enables the `vector` extension. AI apps and providers can
be configured in Odoo as needed.

Existing sandboxes keep their saved Compose configuration and database.
Recreate a legacy sandbox to move it to the shared server. The engine stores local state under `${XDG_DATA_HOME:-~/.local/share}/odoo-envd` by default. Use
`--root PATH` before the command to choose a different location. Keep this
directory private. It holds credentials and maps sandboxes to their Compose
projects. New sandboxes use Odoo’s default initial login, `admin` / `admin`. The
`credentials` command reports the initial login saved at creation. Change
the default password before sharing a sandbox URL.

## GitHub deployments

Set `ENVD_GITHUB_TOKEN` to a fine-grained GitHub personal access token with repository Contents
read access and Pull requests write access for comments. Deploy the default
branch, or pass `--branch` to register an additional base:

```sh
python3 -m envd deploy tutorials --repository https://github.com/leonixvn/leonix-tutorials
python3 -m envd deploy tutorials
python3 -m envd preview https://github.com/leonixvn/leonix-tutorials 42
```

Each repo declares modules in `apps.txt` and provides
`.envd/sanitize.py` on the deployed target branch. The script runs with
`env` in an Odoo shell before PR code is loaded. Configure and review the
policy for the base database before opening a preview. Previews use fresh
filestores and require source branches in the attached repository.

For automatic delivery, set `ENVD_WEBHOOK_SECRET` and run
`python3 -m envd webhook`. Point a TLS reverse proxy at
`127.0.0.1:8765/github/webhook` and register the public URL as a GitHub
webhook using JSON and the same secret. Subscribe to Push and Pull request
events. Use `python3 -m envd deliveries` to inspect recent outcomes and
redeliver failed jobs from GitHub after addressing the error.

## Phases

1. **Local sandbox lifecycle.** The CLI calls the lifecycle service in
   `envd/sandbox.py`. Compose handles container, network, and volume operations.
2. **Repository attachment and PR previews.** Default and mapped base
   branches deploy into their own sandboxes. A PR preview restores and
   sanitizes the target database without copying its filestore.
3. **API.** A future API can call the lifecycle service used by the CLI.

This rebuild starts with a new sandbox inventory. Existing deployments from
the previous engine are outside that inventory. The new CLI does not migrate
or remove them.

## Verification

Run `python3 -m unittest discover -s tests -v`. For a live smoke test, create
two sandboxes, log in to both, and add a record and an attachment to each.
Stop and start the first sandbox and verify its records and attachments.
Delete the first sandbox and verify the second still serves its own data.

## Private instance management API

Run `python3 -m envd api` with a secret `ENVD_API_TOKEN` of at least 32
characters. The listener defaults to `127.0.0.1:8766`. Give the Odoo 19
`leo_envd` addon the same token and set its server-side `ENVD_API_URL` to
the engine origin. Use a private HTTPS route when the management database
runs on another host.

Clients send a bearer token for inventory, status, logs, and jobs.
Create, start, stop, and delete also require a UUID `Idempotency-Key`
and return a job ID. A repeated key with the same request reuses the job.
The API manages standalone instances and excludes repository deployments.

### Batch instance operations

Submit the same JSON body through `POST /api/v1/instances/batch` or the CLI:

```sh
python3 -m envd batch batch.json
```

The body has an `action` of `create`, `start`, `stop`, or `delete` and an
`items` array of 1 to 30 objects. Each item needs a UUID `idempotency_key`.
A create item also needs `name` and accepts an optional `subdomain`.
Other actions take an `instance_id` from the engine inventory. Use the same
key and payload to retry an item after a connection failure.

The response returns `results` in input order. Each item contains HTTP-style
`status` and either an accepted `job_id` or an `error`. Query
`GET /api/v1/jobs/<job_id>` for the eventual outcome. The CLI reads
`ENVD_API_URL` and `ENVD_API_TOKEN`, and accepts `-` for standard input.
The URL defaults to `http://127.0.0.1:8766`.
