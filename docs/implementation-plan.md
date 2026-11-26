# odoo-envd implementation plan

> Coolify is reserved for existing Odoo 19 deployments and gives the technical
> team a place to quickly deploy non-Odoo services such as OpenObserve and
> Woodpecker when evaluating new tools and platforms.

## Goal and scope

`odoo-envd` manages Odoo sandboxes on a Docker host. A sandbox represents
one project or preview and owns its database and persistent filestore.
All new Odoo services in one engine state directory share a private PostgreSQL 18 service. It can
run base Odoo independently or attach to a GitHub repository of custom
addons. The repository's default branch gets the primary Odoo deployment.
Other base branches can be mapped explicitly. Pull requests get separate
preview services and databases on the engine's PostgreSQL server. Each
preview has its own writable filestore for newly generated files.

The technical team already runs build verification and tests during local
development. This engine handles delivery after a push, including runtime
dependency preparation when needed, database provisioning, module
installation and upgrades, and deployment health checks. Repository
automation and a management API are planned. The current engine is CLI-only
and provisions standalone sandboxes.

### Why build a dedicated CD engine?

The project needs a single Docker host to turn a GitHub branch into an
Odoo environment, apply module changes to the matching database, and
clean up branch resources when the branch is deleted. The old pipeline
used Woodpecker to lint, test, and build an image, then used a registry and
Coolify to deliver it. Local development already covers CI. The rebuild
keeps the remaining delivery work in one engine that can also provision
base Odoo trials and later expose the same lifecycle to the Odoo GUI.

The following platforms remain candidates for later adoption, in priority
order. The fit assessments are specific to this project's requirements.

| Priority | Engine | License | Fit and trade-off |
|---|---|---|---|
| 1 | Komodo | GPL-3.0 | Closest fit. It deploys Compose stacks and exposes an HTTP automation API. Running Core, Periphery, and a database adds operational overhead. We would still implement the branch-to-database lifecycle and Odoo module operations. [Project and license](https://github.com/moghtech/komodo) · [Setup](https://komo.do/docs/setup) · [API](https://komo.do/docs/ecosystem/api) |
| 2 | Harness Open Source | Apache-2.0 | Offers SCM, CI/CD pipelines, and artifact registries in a broader developer platform. Its scope exceeds the needs of a single Docker host, and Odoo's database and module lifecycle would still need custom steps. Revisit if delivery expands beyond one host. [Project and license](https://github.com/harness/harness) |
| 3 | GitLab CE Review Apps | MIT for CE, open-core platform | The Free tier supports per-branch review environments, cleanup on branch deletion, and time-based expiry through CI jobs. GitHub's external-repository integration is documented for Premium and Ultimate. Review Apps become the first option to evaluate if the project moves to GitLab and adopts its runners. [License](https://gitlab.com/gitlab-org/gitlab/-/blob/master/LICENSE) · [Review Apps](https://docs.gitlab.com/ci/review_apps/) · [GitHub integration](https://docs.gitlab.com/ci/ci_cd_for_external_repos/github_integration/) |
| 4 | Dokku | MIT | Supports direct Git push deployment. The open-source edition uses CLI and SSH, and the documented REST API is in Dokku Pro. Its app model leaves branch checkouts, database lifecycle, and Odoo upgrades to custom orchestration. [Project and license](https://github.com/dokku/dokku) · [Git deployment](https://dokku.com/docs/deployment/methods/git/) · [Pro API](https://pro.dokku.com/docs/features/api/) |
| 5 | Coolify / CapRover | Apache-2.0 | Both deploy applications and offer automation entry points. Coolify has a REST API and CapRover documents Git webhooks. Either would add a deployment layer while the engine still needs to map branches to databases and run Odoo installs and upgrades. [Coolify license](https://github.com/coollabsio/coolify/blob/main/LICENSE) · [Coolify API](https://coolify.io/docs/api/overview) · [CapRover license](https://raw.githubusercontent.com/caprover/caprover/master/LICENSE) · [CapRover deployments](https://caprover.com/docs/deployments/git) |
| 6 | Argo CD / Flux | Apache-2.0 | Both reconcile deployments on Kubernetes. Revisit them if the runtime moves from Docker Compose to Kubernetes. [Argo CD](https://github.com/argoproj/argo-cd) · [Flux](https://github.com/fluxcd/flux2) |

## Target architecture

```text
                 GitHub custom-addon repository
                              │
                       Signed webhook
                              │
             ┌────────────────┴─────────────────┐
             ▼                                  ▼
    Push to a deployed base branch         Pull request
             │                                  │
    Fetch latest branch code        Fetch latest PR source code
             │                                  │
    Update existing Odoo service    Require a database for the PR target
                                                │
                                    Dump target database only
                                                │
                                    Restore and neutralize preview DB
                                                │
                                    Obfuscate and sanitize copied data
                                                │
                                    Install or upgrade PR modules
                                                │
                                    Verify separate Odoo preview
                                                │
                                    Publish HTTPS URL and status
```

The CLI can also provision a repo-free sandbox with base Odoo and its own
database and restricted login. New sandboxes default to Odoo 20 Enterprise using the
host's read-only `/opt/enterprise` checkout and PostgreSQL 18 with pgvector.
The CLI offers `--community` for trials without Enterprise addons. The planned management API will call the same
lifecycle operations. The shared PostgreSQL service uses a private Docker network.
On `main`, the engine runs its own Traefik proxy and reports a conflict if
TCP port 80 or 443 is occupied. On `greeni`, Odoo joins Coolify's existing
proxy network and receives a persistent `*.greeni.leonix.cc` hostname. Sandbox creation
accepts an optional `subdomain` label and assigns a random label by default.
The planned API will accept the same optional `subdomain` field and return
the assigned label and full hostname.

## GitHub deployment and PR previews

### Phase 2a · Attach a repository and deploy its default branch

1. Attach [leonixvn/leonix-tutorials](https://github.com/leonixvn/leonix-tutorials)
   to a project sandbox and discover the default branch from GitHub.
2. Shallow-clone the latest branch code into temporary storage. Validate
   the addon layout and `apps.txt`, then save the deployable files in
   persistent storage for Odoo to mount read-only. Record the fetched SHA
   for diagnosis. The operator selects a branch, and deployments use its
   latest code.
3. Provision the primary Odoo service and database. Configure other
   eligible base branches, such as `staging`, by explicitly mapping them
   to an existing deployment. A base branch push updates its existing
   deployment. PR events create preview instances.

### Phase 2b · Seed, sanitize, and deploy a PR preview

1. Verify the signed GitHub webhook and resolve the PR source and target
   branches. Fetch the latest source-branch code into temporary storage.
   If the target branch has no mapped database, report an error and
   leave the preview unprovisioned.
2. **Seed from the target database without its filestore.** Export a
   PostgreSQL archive with `pg_dump` and restore it with `pg_restore` as
   the preview role into its own database on the shared server. The
   engine provisions pgvector and other extensions separately. Run
   `odoo neutralize` with the target deployment's addons. The preview
   gets a new writable filestore. Keep the dump private and remove it
   when the restore finishes or fails.
   [Odoo neutralization](https://www.odoo.com/documentation/20.0/administration/neutralized_database.html)
3. **Anonymize the private preview copy.** Each project repository must
   provide a versioned sanitization script for its standard and custom
   Odoo models. Run the script from the trusted target-branch deployment
   through `odoo shell` on the private preview database, using compatible
   base addons before loading PR code. Require the script to complete and
   commit its changes before proceeding. A missing or failed script blocks
   preview publication. The script lives at `.envd/sanitize.py` in the repository.
   - **Preserve structural data.** Keep record IDs, module-managed
     external IDs, relationship fields, and technical keys or state
     values on an explicit allowlist. Review custom external IDs and
     reference strings for embedded sensitive information.
   - **Replace business data with synthetic values.** Cover names,
     contact details, addresses, tax and banking identifiers, descriptions,
     chatter, and other free text. Replace dates, amounts, and quantities
     where feasible while preserving uniqueness, related totals, and
     workflow constraints. Preserve a business value only when there is
     a documented functional reason.
   - **Remove or reset sensitive payloads.** Clear database-stored
     binaries and copied integration secrets. Reset copied login
     credentials and provision preview-only access. Keep outbound
     integrations disabled.
   - **Verify coverage before publishing.** Report unclassified stored
     fields for the installed modules and hold publication when a field
     with sensitive data lacks a rule. Test referential integrity,
     module upgrades, and representative workflows using synthetic test
     data. Include project-specific rules for custom fields and models.
     Odoo's reversible `obfuscate` command can assist with selected fields.
     The masking policy and its verification determine what can be shared.
   [Odoo 20 obfuscation CLI and limitations](https://www.odoo.com/documentation/20.0/developer/reference/cli.html#obfuscate-obfuscate-database)
4. **Apply the PR code.** Regenerate web assets in the preview and
   account for file-backed attachment records whose bytes were excluded.
   Existing uploaded images and documents are unavailable. Mount the
   PR addons, install missing modules from `apps.txt`, upgrade installed
   modules, and check the resulting database and web service.
   [Odoo 20 attachment handling](https://raw.githubusercontent.com/odoo/odoo/20.0/odoo/addons/base/models/ir_attachment.py)
5. **Publish and maintain the preview.** Create or update one GitHub PR
   comment with the preview URL and status. Store the same URL and
   status for the future management API. The custom Odoo UI is outside
   this phase. Keep a stable URL on PR updates and preserve preview test
   data. On retargeting, reseed from the new target and sanitize again.
   On close or merge, remove only the PR preview’s resources. Serialize
   operations per PR and handle repeated webhook deliveries idempotently.

Before upgrading an existing deployment, keep a recovery point for its
own database and filestore. This includes files generated within a PR
preview. The base filestore stays outside the preview seed.

## Expected GitHub custom-addon repository

Keep project addons in a separate GitHub repository from the engine.
Every deployable branch uses the same layout.

```text
project-odoo/
├── .envd/
│   └── sanitize.py     # Required on a PR target branch
├── addons/
│   └── sale_custom/
│       ├── __init__.py
│       ├── __manifest__.py
│       ├── models/
│       ├── security/
│       ├── views/
│       └── tests/
├── third_party/        # Optional, pinned external addons
├── apps.txt            # Required, custom modules managed by CD
└── requirements.txt    # Optional, pinned Python dependencies
```

- Put each first-party module directly under `addons/`, with its technical
  name as the directory name and its Odoo dependencies declared in
  `__manifest__.py`. Include migration scripts in the owning module when
  needed.
- List one technical module name per line in `apps.txt`. Include every
  first-party module that should be installed on each deployment. Odoo
  resolves declared manifest dependencies. External addons may also be
  listed when they should be managed directly.
- Put optional external addons directly under `third_party/` and pin their
  source revision or version. Keep module names unique across addon roots.
- Pin optional Python dependencies in `requirements.txt` for use in the
  runtime image. Automated dependency-image builds are deferred. Keep
  credentials, database dumps, and generated Compose files out of the addon
  repository.

## Implementation progress

Runtime evidence below reflects the checks completed so far.

| Phase | Deliverable | Status | Evidence or completion criterion |
|---|---|---|---|
| 1 | Standalone sandbox CLI and isolated PostgreSQL | Implemented | Create, list, status, credentials, logs, stop, start, and delete are available. Standalone rebuild is in `428c61e`. |
| 1 | Host proxy behavior | Implemented | `main` at `6ba45f3` detected the live Coolify port conflict. `greeni` uses the existing Coolify proxy and was verified serving trusted HTTPS. |
| 1 | Greeni database hostname and live sandbox | Verified | `greeni` at `176013b` gives PostgreSQL a unique hostname. `trial-a` initialized, both containers became healthy, and the HTTPS Odoo login page was verified. All five Greeni unit tests passed. |
| 1 | Odoo Enterprise and pgvector defaults | Verified on Greeni | A fresh sandbox started healthy with PostgreSQL 18.7, pgvector 0.8.7, and `web_enterprise` installed. The disposable sandbox was deleted. |
| 1 | Shared PostgreSQL with one restricted role per deployment | Implemented | New sandboxes share PostgreSQL 18. Existing standalone sandboxes keep their original Compose layout. The shared-service prototype verified cross-database denial with actual runtime credentials. |
| 2a | Attach the GitHub repository and deploy its default branch | Implemented locally | The Greeni fixture deployed the tutorial repository's default branch and installed its declared addon. |
| 2b | Seed and sanitize PR previews | Implemented locally | A live Greeni fixture restored a database-only copy, masked a synthetic contact, verified the source file was absent, and rejected a PR targeting an unmapped database. |
| 2b | GitHub delivery and preview lifecycle | Implemented locally | Live Docker fixture verified addon upgrades, stable URL and data on update, rollback after a deliberately broken addon upgrade, and cleanup on closure. A local signed HTTP test verified signature and delivery handling. GitHub metadata and comments were simulated in the fixture. |
| 3 | Standalone management API and Odoo 19 addon | Implemented locally | The API covers standalone instance operations and logs. The addon in `leonix_krabby` enforces ownership and assignment rules. Native Odoo 19 tests exercised the addon with a mocked engine client. |
