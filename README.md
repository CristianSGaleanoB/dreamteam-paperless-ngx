[![ci](https://github.com/paperless-ngx/paperless-ngx/workflows/ci/badge.svg)](https://github.com/paperless-ngx/paperless-ngx/actions)
[![Crowdin](https://badges.crowdin.net/paperless-ngx/localized.svg)](https://crowdin.com/project/paperless-ngx)
[![Documentation Status](https://img.shields.io/github/deployments/paperless-ngx/paperless-ngx/github-pages?label=docs)](https://docs.paperless-ngx.com)
[![codecov](https://codecov.io/gh/paperless-ngx/paperless-ngx/branch/main/graph/badge.svg?token=VK6OUPJ3TY)](https://codecov.io/gh/paperless-ngx/paperless-ngx)
[![Chat on Matrix](https://matrix.to/img/matrix-badge.svg)](https://matrix.to/#/%23paperlessngx%3Amatrix.org)
[![demo](https://cronitor.io/badges/ve7ItY/production/W5E_B9jkelG9ZbDiNHUPQEVH3MY.svg)](https://demo.paperless-ngx.com)

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://github.com/paperless-ngx/paperless-ngx/blob/main/docs/assets/logo_full_white.png" width="50%">
    <source media="(prefers-color-scheme: light)" srcset="https://github.com/paperless-ngx/paperless-ngx/blob/main/docs/assets/logo_full_black.png" width="50%">
    <img src="https://github.com/paperless-ngx/paperless-ngx/blob/main/docs/assets/logo_full_black.png" width="50%">
  </picture>
</p>

<!-- omit in toc -->

# Paperless-ngx

## SD6 deployment

Paperless-ngx owns documents, metadata, extracted content, users and permissions.
This SD6 modernization uses the Strangler Fig pattern with an existing **C#/.NET 10
PaperlessAcl** and an independent **ASP.NET Core/.NET 10 OCR Service**. Paperless
runs standalone with original legacy OCR. Integrated operation supports Local OCR and
optional Azure Document Intelligence inside the same OCR Service. Local needs no Azure.

The SD6 instructions below are the current onboarding procedure. Upstream features,
credits, community links and installation references are preserved afterward under
[Upstream Paperless-ngx](#upstream-paperless-ngx); its installer is a separate procedure.

### Table of contents

- [Quick Start: standalone Paperless](#quick-start-standalone-paperless)
- [Prerequisites](#prerequisites)
- [Clone and workspace](#clone-and-workspace)
- [Integrated deployment](#integrated-deployment)
- [Web access and user management](#web-access-and-user-management)
- [User Management and Account Recovery](#user-management-and-account-recovery)
- [Use Local OCR](#use-local-ocr)
- [Optional Azure Cloud OCR](#optional-azure-cloud-ocr)
- [Daily operations and logs](#daily-operations-and-logs)
- [Configuration changes and source updates](#configuration-changes-and-source-updates)
- [Private configuration and secrets](#private-configuration-and-secrets)
- [Docker architecture and containers](#docker-architecture-and-containers)
- [Persistence and safe lifecycle](#persistence-and-safe-lifecycle)
- [Troubleshooting](#troubleshooting)
- [Verification evidence and limits](#verification-evidence-and-limits)
- [Upstream Paperless-ngx](#upstream-paperless-ngx)

### Quick Start: standalone Paperless

After checking prerequisites and cloning this repository, from its parent directory:

```bash
cd paperless-ngx

./scripts/docker/setup.sh
./scripts/docker/config.sh
./scripts/docker/build.sh
./scripts/docker/up.sh
./scripts/docker/status.sh
```

Run each command only after the preceding command succeeds. Open
**http://localhost:18000** after status passes. A first start can take several minutes.
Retrieve generated credentials [locally](#web-access-and-user-management).
Standalone requires only this repository and starts **five containers**; ACL is added
only for integration. To use the external OCR Service, follow
[Integrated deployment](#integrated-deployment) instead.

| Command     | Purpose                                                                                                                                                   |
| ----------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `setup.sh`  | Generate private database/Django credentials and initial-admin configuration outside the checkout. Repeated setup validates and preserves existing state. |
| `config.sh` | Validate generated inputs, bind sources and the Compose model without printing resolved secrets.                                                          |
| `build.sh`  | Build Django/Angular from source, build ACL when integration is saved, and pull missing infrastructure images; start no services.                         |
| `up.sh`     | Start the saved standalone stack from prepared images with no build, pull or container recreation.                                                        |
| `status.sh` | Check expected services and HTTP availability; with integration, also verify ACL HTTPS readiness and remote backend selection.                            |

Fresh setup sets `OCR_SERVICE_MICROSERVICE=false` and disables remote connectors.
Original in-process OCR keeps working without an OCR checkout, Keycloak or external
G5 broker. The webserver also runs the existing worker, scheduler and folder consumer.
Initialization applies Django migrations and creates the configured administrator on
an empty database; existing users/passwords are preserved.

### Prerequisites

The documented host target is Linux with a local **rootful Docker Engine**, Docker
Compose **v2** and Buildx. Linux under WSL2 must meet the same filesystem/UID requirements.
Compose must support `!override` and `--wait`; **2.38.2** is the qualified reference
version, not a newly measured minimum.

Required: Git for cloning, Bash for examples, a POSIX shell for wrappers, host
**Python 3.10+**, permission to use the Docker daemon, and network access to the image
registries/package sources used by the checked-in Dockerfiles. These include Docker
Hub, GHCR and, for ACL/OCR builds, Microsoft Container Registry and Quay. No developer's
prebuilt image or private state is required. Verify locally:

```bash
docker --version
docker compose version
docker buildx version
git --version
bash --version
python3 --version
docker info
```

For **integration only**, OCR provisioning additionally requires host **OpenSSL 3+**,
`setfacl`/`getfacl` (Debian/Ubuntu package `acl`), an ACL-capable filesystem and host UID
mappings covering **999, 1000, 1654**:

```bash
openssl version
command -v setfacl
command -v getfacl
```

Docker supplies .NET, Django/Celery, Node.js/Angular, Java, OCR engines, PostgreSQL,
Valkey, Keycloak and converters. Do not install them on the host for Docker onboarding.
The default UI binds loopback **18000**; OCR's IAM binds loopback **19443**. Other
application/database/broker ports in this procedure are internal. Rootless/remapped
Docker, remote daemons, native Windows/macOS binds and SELinux labeling are unqualified.

**Operational recommendation:** reserve substantial free disk space for source builds,
image layers/caches and persistent documents, plus RAM headroom for concurrent services.
No official hardware minimum has been measured. Check `docker system df`, `df -h /`
and `free -h` before building. Dozzle is an optional external log viewer, not a dependency.

### Clone and workspace

Obtain the SD6 fork URLs and matching delivery revision/branch from the team. The
upstream Paperless URL is not a verified SD6 delivery URL. Replace the quoted
placeholders below; use your credential helper rather than credentials in a URL:

```bash
mkdir -p SD6-System
cd SD6-System

git clone --branch '<PAPERLESS_BRANCH>' '<PAPERLESS_REPOSITORY_URL>' paperless-ngx
# Required only for integrated operation:
git clone --branch '<OCR_BRANCH>' '<OCR_REPOSITORY_URL>' ocr-service
```

Replace both URL and branch placeholders with the team's delivery values; the two
repositories may use different branch names. If the team confirms the remote default
branch is correct, omit its `--branch '<...>'` option. Do not assume `main` is the
SD6 delivery branch.

These are **independent repositories**. Paperless standalone needs only `paperless-ngx`;
OCR standalone needs only `ocr-service`. Integration expects named sibling directories:

```text
<workspace>/
├── paperless-ngx/
└── ocr-service/
```

The parent name/location is arbitrary; scripts resolve paths from their own checkout.
The ACL source build uses the common parent as context and selected OCR trust source.
Use matching team-supplied revisions; neither remote URLs nor a delivery branch were
verified through Git. References below to `ocr-service/README.md` mean the README in
that sibling checkout, not a file shipped inside this repository.

### Integrated deployment

For a fresh installation, start in the parent directory containing both checkouts.
Run each command only after the preceding command succeeds.

**1. Prepare and start OCR Service (Local, without Azure):**

```bash
cd ocr-service

./scripts/docker/setup.sh
./scripts/docker/config.sh
./scripts/docker/build.sh
./scripts/docker/up.sh
./scripts/docker/status.sh
```

**2. Initialize Paperless, configure integration, then build and start it:**

```bash
cd ../paperless-ngx

./scripts/docker/setup.sh
ocr_state=$(../ocr-service/scripts/docker/paths.sh)
./scripts/docker/integrate.sh --ocr-state "$ocr_state"
./scripts/docker/config.sh
./scripts/docker/build.sh
./scripts/docker/up-integrated.sh
./scripts/docker/status.sh
```

**Build Paperless after integration configuration:** the saved integration adds the
ACL image to its build. OCR's build must already have exported its measured manifests;
OCR's database, TLS G5 broker, Keycloak, worker and conversion services must be ready
before integrated Paperless starts. Both projects use the same local Docker daemon.

`paths.sh` prints only the private state path for that OCR checkout. `integrate.sh`
validates those generated inputs and measured provider manifests, then writes private
Django/ACL configuration, a dedicated connector credential and the saved binding. It
prepares configuration without starting containers or creating networks. Compose joins
the existing OCR `g5` and `iam` networks and creates a private Paperless connector
network at startup. Generated CA/certificates, role-specific broker credentials,
signing/trust inputs and IAM configuration secure the connection; no manual TLS or
internal-file editing is needed. Azure endpoints and keys stay with OCR Service.

`up-integrated.sh` retains persistent dependencies and explicitly recreates ACL and
webserver to apply the selected images, configuration and networks. Default projects
are **`paperless`** and **`ocr`**, with **six + eight = 14 runtime containers**.
Open **http://localhost:18000** once Paperless status passes. Integrated status checks
ACL HTTPS readiness and prints `Remote general-multiformat backend configured`;
readiness alone does not demonstrate completed OCR.

If Paperless is already running standalone, finish/quiesce imports and run its
`stop.sh` before this first integrated transition. Repeating `setup.sh` preserves a
saved integration; it does not switch that installation back to standalone.

### Web access and user management

The default UI is **[http://localhost:18000](http://localhost:18000)**, or the port saved
at setup. See [User Management and Account Recovery](#user-management-and-account-recovery)
for initial credentials, additional accounts and password recovery.

### User Management and Account Recovery

These instructions apply to both standalone and integrated Docker deployments.
Run all commands below from the **Paperless repository root** (`paperless-ngx/`),
using the same state/project overrides as your installation. Administrative commands
require a running Paperless installation and authorized Docker access. Always use
`./scripts/docker/container.sh webserver` to resolve the running service; it supports
custom saved Compose project names without hardcoded container names.

#### Initial administrator account

Setup generates the initial `admin` credentials. Paperless automatically creates that
administrator during the first startup with an empty database. Retrieve the generated
credentials only in your local terminal:

```bash
state=$(./scripts/docker/paths.sh)
cat "$state/login.txt"
```

`login.txt` contains the initial credentials and URL; it may not reflect subsequent
password changes. Changing a password in Paperless does not update this file.
Never share or commit credentials, this file or its output. Do not edit
integrity-tracked generated files or reset database volumes to change a password.

#### Create a regular user

1. Open **http://localhost:18000** (or your configured port) and sign in with an
   administrator account.
2. In the sidebar, under **Administration**, open **Users & Groups**.
3. In **Users**, choose **Add User** and enter the username and password.
4. Assign the required **Groups** and **Permissions**, keep **Active** enabled and
   choose **Save**. Follow the principle of least privilege: grant only the access
   needed, leaving **Admin** and **Superuser** disabled for regular users.

Edit existing users from the same list. **Admin** enables administrative screens
(system status, logs and the Django backend); **Superuser** grants all permissions
and access to all objects.

#### Create an additional administrator

To create an additional account with full administrative privileges:

```bash
docker exec -it "$(./scripts/docker/container.sh webserver)" \
  python3 manage.py createsuperuser
```

The command interactively requests a username, email address and password. Choose a
new username for the additional account and enter the password interactively.

#### Change or recover a user's password

```bash
docker exec -it "$(./scripts/docker/container.sh webserver)" \
  python3 manage.py changepassword admin
```

Replace `admin` with the username of the account requiring a password change. The
command prompts for the new password interactively; the old password is not required.
To explicitly run either management command as the application OS user, add
`--user paperless` after `-it`.

#### List existing users

This read-only administrative command lists only usernames, superuser status and
active status:

```bash
docker exec -it "$(./scripts/docker/container.sh webserver)" \
  python3 manage.py shell -c \
  "from django.contrib.auth import get_user_model; print(list(get_user_model().objects.values('username', 'is_superuser', 'is_active')))"
```

Do not extend the output to include passwords, password hashes, tokens or other
sensitive information.

Paperless owns application users, groups, permissions and authentication. OCR Service
and its Keycloak infrastructure do not manage Paperless application users. Accounts
are persisted in **Paperless PostgreSQL** and survive normal container recreation and
restart when persistent database volumes are preserved. User management requires no
image rebuild or container restart.

### Use Local OCR

1. Open **http://localhost:18000** (or the port saved at setup) and sign in with
   the generated Paperless account.
2. Open **Configuration → OCR Settings → Remote OCR**. There is no separate
   “OCR Local” button: use **Remote OCR Mode = `workflow_only`** with no Cloud
   workflow/reprocess override. An empty effective engine also selects Local unless
   Cloud was explicitly requested. Save the application configuration.
3. Upload a synthetic scanned PDF or PNG through the Paperless web upload control.
   A reproducible example is `paperless-ngx/src/documents/tests/samples/simple.png`
   in the Paperless checkout: its text is **“This is a test document.”** Keep the
   fixture unchanged; select it in the browser. Do not upload it again if already
   imported: duplicate detection may reject an identical document.
4. Wait for the consumption task to finish, open the document and inspect its
   **Content** text, preview and archive. An upload acknowledgement is only task
   admission; a waiting task is not completion.
5. Check Paperless, ACL and OCR logs using the commands below. Correlate request ID,
   correlation ID and generation; confirm provider `local` and successful outcome,
   followed by Paperless materialization and completed consumption.

The integrated flow is:

```text
Paperless → ACL → G5 Broker → OCR Service → Local OCR Provider
         ← ACL / Paperless ← durable result / outbox event
```

OCR Service persists its own jobs, result artifacts and durable outbox. ACL consumes
validated signed outcomes into durable receipt/materialization state; Django obtains
checked artifacts through its own ACL requests, then continues original canonical
persistence and marks the intake applied after consumption completes. OCR Service
never calls Django or writes Paperless's database. Event delivery, receipt and final
canonical application are distinct stages.

Authenticated API uploads to `/api/documents/post_document/` and web uploads using
that API are eligible for integrated new-document intake. Existing-document reprocess
has its own guarded integration. The `consume` folder, mail ingestion and other
noneligible channels can retain legacy handling; **copying a file into `consume` is
not an integrated API upload**. Remotely selected multiformat preparation/conversion
runs inside OCR Service and its dependencies. Full format/option parity is not implied
by this example.

If the remote connector is conclusively unavailable **before registration/admission**,
existing guards may choose original legacy processing. Admitted work or uncertain
publication remains remote for durable recovery. An outage, timeout or Cloud
configuration failure is not permission to replay the document through legacy OCR.
Inspect the task and correlated logs instead of uploading duplicates.

### Optional Azure Cloud OCR

Start the normal integrated environment with the existing setup/build/start commands.
Local OCR is the fresh-install default and needs no Azure credentials.

1. Sign in to Paperless with application-configuration change permission.
2. Open **Configuration → OCR Settings → Remote OCR**.
3. Select **Azure AI**, enter the resource HTTPS endpoint and API key, and select
   the existing Remote OCR mode (`always` or `workflow_only`).
4. Check the explicit authorization to send document content to external Azure
   when Cloud processing is intended. Credential, engine and mode changes clear this confirmation.
   Saving credentials without this authorization keeps new Cloud admission disabled.
5. Save and review the returned configuration status. A save measures and persists
   configuration; it does not test the Azure key or perform recognition.
6. Upload only documents authorized for Cloud processing. Existing option/format,
   data-use, security and budget restrictions continue to apply. No document was
   submitted by this implementation task.

Credentials travel over authenticated HTTPS from Django through PaperlessAcl to
OCR Service, separately from document events. OCR Service owns encrypted effective
credentials. Paperless returns only a masked placeholder and non-sensitive status;
its existing legacy key, if any, is preserved for legacy selection. Unchanged masks
preserve the service key. New microservice keys are not written to Paperless's DB.

Provider selection and credential rotation need no rebuild, environment-file edit,
API-key file, policy-generation command or terminal submission authorization.
Select an empty Remote OCR engine for Local, or use `workflow_only` without a Cloud
override. Local selection preserves credentials and admitted Cloud recovery.

If save fails, Cloud is not reported active. Retry an unchanged failed save using
its retained operation ID. On a revision conflict, reload and review before saving
again. An uncertain cross-service commit is shown as out of sync and blocks new
Cloud snapshots until reconciled. Do not resubmit documents to work around it.

Existing Cloud provider restrictions remain: unsupported transforms/modes fail
explicitly; UI configuration does not expand OCR compatibility. In particular,
use supported Cloud OCR options (clean `none`, deskew/rotation disabled, color `RGB`)
when recognition is required. Tier and finite budgets stay service deployment policy;
normal fresh runtime uses the existing conservative F0 policy. No paid fallback.

Implementation and upgrade details: [UI configuration lifecycle](docker/README.md#ui-driven-azure-configuration-and-upgrades).

For an existing IAM realm, normal OCR startup verifies the new scopes. Apply the
[additive operator upgrade](../ocr-service/docker/keycloak/README.md#azure-administration-scope-migration) if prompted; it preserves
clients, users and existing credentials. Fresh installations need no IAM upgrade
command. Startup applies Django migration 0017 and OCR migration 005 automatically
through their existing migration entries. Back up the OCR database with its persistent
`azure-keyring` volume; container recreation keeps both. Historical credential files
remain compatibility inputs and never override UI-managed configuration.

This change is compiled and covered by focused component/offline checks. On
November 27, 2026, both updated Docker stacks passed readiness and one synthetic
Local API upload completed through ACL/G5 with durable publication, receipt and
canonical text. Authenticated configuration reads passed without Azure credentials.
Real Azure E2E, manual browser interaction and post-publication fresh-clone verification
are **NOT RUN**. Designated Critical security review remains required. See [current validation](#verification-evidence-and-limits).

### Daily operations and logs

From the parent directory containing both repositories, for an already configured
integrated installation:

```bash
# Start OCR first, then Paperless.
./ocr-service/scripts/docker/up.sh
./ocr-service/scripts/docker/status.sh
./paperless-ngx/scripts/docker/up-integrated.sh
./paperless-ngx/scripts/docker/status.sh

# View containers and focused live logs (default project names).
docker ps
docker logs -f ocr-ocr-service-1
docker logs -f paperless-acl-1
```

Finish/quiesce imports before shutdown; stop Paperless before OCR:

```bash
./paperless-ngx/scripts/docker/stop.sh
./ocr-service/scripts/docker/stop.sh
```

**Do not repeat setup or build on every start.** `up` uses prepared images and saved
configuration without a build or registry pull. OCR startup runs the explicit migrator
and recreates OCR/converter applications; integrated Paperless startup recreates its
ACL/webserver. Their persistent services/data are retained. For standalone operation,
use only that repository's `up.sh`, `status.sh` and `stop.sh`.

For bounded log snapshots from `paperless-ngx/`:

```bash
./scripts/docker/logs.sh
# Dynamic container resolution also supports a custom saved project:
docker logs --since 1m -f "$(./scripts/docker/container.sh webserver)"
docker logs --since 1m -f "$(./scripts/docker/container.sh acl)"
```

`logs.sh` accepts **no service or follow arguments**. It shows the last 100 lines of
webserver and, when integrated, ACL, redacting generated 64-hex values. For OCR's
corresponding snapshot, run `./ocr-service/scripts/docker/logs.sh` from the parent.
Direct `docker logs` is unredacted; keep document contents, credentials and payloads local.

OCR logs identify `Provider`, `RequestId`, `CorrelationId`, `Generation`, `Disposition`
and `OutcomeType` at relevant stages. Providers are `local` and
`azure-document-intelligence`. Verify successful terminal outcome **and** confirmed
outbox publication, receipt/materialization and final document content. Paperless emits
`ocr.remote.materialized`, then `ocr.remote.completed` and `ocr.processing.completed`;
materialization alone precedes successful final consumption.

### Configuration changes and source updates

Daily starts need no setup/build. UI provider changes affect only subsequent work and
need no recreation. Deployment/image changes need coordinated application recreation.
Never hand-edit generated credentials, policies or pins; validation intentionally refuses
partial/altered state.

For an **existing Local integration**, after draining imports/jobs, from the parent:

```bash
./ocr-service/scripts/docker/stop-apps.sh
./ocr-service/scripts/docker/build.sh
./paperless-ngx/scripts/docker/integrate.sh --refresh-provider
./paperless-ngx/scripts/docker/setup.sh
./paperless-ngx/scripts/docker/config.sh
./paperless-ngx/scripts/docker/build.sh
./ocr-service/scripts/docker/up.sh
./ocr-service/scripts/docker/status.sh
./paperless-ngx/scripts/docker/up-integrated.sh
./paperless-ngx/scripts/docker/status.sh
```

Refresh precedes Paperless setup because stale bindings make setup fail. `stop-apps.sh`
stops paired idle Paperless applications and OCR/converters while retaining persistent
infrastructure. It discovers a matching sibling integration; check both installations
when custom paths/state are used. For Paperless-only changes, quiesce imports and stop
its owned applications from `paperless-ngx/`:

```bash
docker stop "$(./scripts/docker/container.sh webserver)" \
    "$(./scripts/docker/container.sh acl)"
```

Then run the refresh, Paperless build/start/status steps above; omit the OCR build.

For **standalone Paperless** source changes, quiesce imports and stop only its webserver,
then build and explicitly recreate it from `paperless-ngx/`:

```bash
docker stop "$(./scripts/docker/container.sh webserver)"
./scripts/docker/setup.sh
./scripts/docker/config.sh
./scripts/docker/build.sh
state=$(./scripts/docker/paths.sh)
docker compose --env-file "$state/compose.env" -p "$(./scripts/docker/project.sh)" \
    -f docker/compose/docker-compose.postgres-tika.yml \
    -f docker/compose/compose.runtime.yaml \
    up -d --no-deps --force-recreate --no-build --pull never --wait webserver
./scripts/docker/status.sh
```

This recreation is only for standalone state using those standard overlays and running
dependencies; retained-resource migrations need their reviewed overlay. Ordinary
`up.sh` uses `--no-recreate`, so it will not deploy a rebuilt standalone image.
For Cloud-configured source updates, use the sibling OCR README's policy-refresh
sequence before Paperless refresh/start. Preserve images/policies for admitted recovery.

For an existing installation update, first review the team-provided release/source
changes, back up volumes **and private state**, drain work and follow the applicable
rebuild path above. Builds pull **missing** dependency images; they do not refresh
cached tags. Intentional dependency-image updates and optional data-preserving project
migration are covered in [Docker operations](docker/README.md). A fresh collaborator
does **not** run `migrate-project.sh`.

### Private configuration and secrets

Setup normally uses
`${XDG_STATE_HOME:-$HOME/.local/state}/sd6/paperless-<checkout-path-hash>/`.
`./scripts/docker/paths.sh` prints only its absolute path. `compose.env`, `paperless.env`,
`login.txt` and integrity metadata are generated there; integration adds `connector.env`,
`acl.env`, connector credentials and saved OCR manifest/state bindings. OCR owns its
CA/certificates, signing material, broker policy and IAM bootstrap; integration consumes
its appropriate inputs rather than inventing a second credential set.

No repository `.env` copy is required. Keep generated files private, outside source
control, with their associated volumes. Repeated setup validates existing state without
rotating credentials. Do not copy another developer's state/certificates. Paths bind to
the checkout; moving a configured checkout/state is not an automatic migration.

For a separate parallel installation, choose a distinct external absolute
`SD6_PAPERLESS_STATE`, unique `SD6_PAPERLESS_PROJECT` and free `SD6_WEB_PORT` **before
setup**, and retain the same overrides for every command. OCR equivalents are
`SD6_OCR_STATE`, `SD6_OCR_PROJECT`, `SD6_IAM_PORT`. Changing project variables does not
migrate data. Local secret provisioning is not production security acceptance.

### Docker architecture and containers

```text
paperless-ngx/
├── Dockerfile
├── PaperlessAcl/
│   └── Dockerfile
├── docker/
│   ├── compose/
│   ├── rootfs/
│   └── README.md
└── scripts/
    ├── docker/
    └── dev/
```

`scripts/docker/` is the primary operating interface; `scripts/dev/*.sh` are
compatibility forwarders. The launcher combines the PostgreSQL/Tika base with the
runtime overlay and, when configured, the integration overlay. Avoid bare Compose
commands or historical prototype launchers for new installations.

| Default container       | Responsibility                                                              |
| ----------------------- | --------------------------------------------------------------------------- |
| `paperless-webserver-1` | Django/Angular, existing Celery worker/scheduler and folder consumer        |
| `paperless-db-1`        | Paperless PostgreSQL; canonical documents, metadata, users and coordination |
| `paperless-broker-1`    | Paperless Valkey for legacy task queue/cache; separate from G5              |
| `paperless-tika-1`      | Paperless standalone text/document extraction                               |
| `paperless-gotenberg-1` | Paperless standalone document conversion                                    |
| `paperless-acl-1`       | Integrated C# ACL, event translation, receipts and checked materialization  |

The first five run standalone; ACL is the sixth in integrated mode. OCR has eight own
containers: worker, converter gateway, OCR PostgreSQL, IAM PostgreSQL, Keycloak,
G5 Valkey, Tika and Gotenberg. They let OCR run independently. Integrated mode uses
OCR-owned converters for remotely selected work; the Paperless pair is retained.
ACL/OCR/databases/brokers expose no host ports in this deployment. Container names
follow Compose conventions; `container.sh SERVICE` resolves the running saved project.
See [Docker operations](docker/README.md) for full composition and network ownership.

### Persistence and safe lifecycle

| Operation                       | Effect on persisted data                                                         |
| ------------------------------- | -------------------------------------------------------------------------------- |
| Stop                            | Stops processes; retains containers, networks, named volumes and external state. |
| Start                           | Uses saved state/images and the same persistent resources.                       |
| Restart                         | Stop then the documented ordered startup; initialization reuses existing data.   |
| Build                           | Prepares images/manifests; does not deploy them or delete data.                  |
| Container recreation            | Replaces selected containers while reusing named volumes/private bind paths.     |
| Permanent volume/state deletion | Destroys databases, documents or recovery/trust state; not routine maintenance.  |

Paperless persists data/indexes, media, PostgreSQL, broker data, export and consume in
named volumes. OCR persists its databases/broker in separate volumes and keeps artifacts,
checkpoints and private inputs in its generated external state. Back up both forms.
No volume deletion or global Docker cleanup belongs to onboarding/troubleshooting.
There is no supported in-place standalone rollback wrapper; retained remote work requires
reviewed recovery. See the [specialized lifecycle/migration guide](docker/README.md)
for optional older-installation maintenance, backup and rollback consequences.

### Troubleshooting

Use these non-destructive diagnostics locally:

```bash
docker info
docker ps -a
docker system df
docker stats --no-stream
df -h /
free -h
```

| Symptom                                           | Action                                                                                                                                                                                       |
| ------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Docker daemon unavailable                         | Start the local Docker daemon and confirm `docker info` succeeds. Check the selected local Docker context.                                                                                   |
| Docker permission denied                          | Ask the host administrator for Docker socket access through the approved host configuration. Docker access is privileged; avoid making the socket world-writable.                            |
| Image build/download failure                      | Check disk/RAM, registry access and the named build step. Rerun `build.sh` after resolving the cause; startup does not build or pull. Do not substitute another developer's temporary image. |
| Insufficient disk/RAM                             | Inspect the commands above, free unrelated capacity through the owner's normal process or allocate more resources. Do not reset project volumes.                                             |
| Missing generated configuration                   | On a fresh clone run `setup.sh`. On an existing install check `paths.sh`, the original user and state overrides; preserve partial/changed state for review.                                  |
| Paperless slow on first start                     | Database initialization, migrations and worker startup can take several minutes. Inspect webserver logs and retry status after initialization; do not delete data.                           |
| Keycloak slow on first start                      | Allow database initialization/realm import and inspect Keycloak logs. Wait for OCR status before integrated Paperless startup.                                                               |
| OCR Service unavailable                           | Check OCR status/logs and its database, broker, IAM and converter health. Keep admitted/uncertain work for recovery.                                                                         |
| Integration configuration missing                 | Complete OCR build/start/status, then Paperless setup/integrate/config/build/up-integrated in that order. Both checkouts must use the same Docker daemon.                                    |
| Provider/manifest binding changed                 | On an existing integration run `integrate.sh --refresh-provider` before Paperless setup/config/build/start. Do not hand-edit measured pins.                                                  |
| TLS, broker or authentication failure             | Check host time, certificate validity, matching state/volumes and supported ACL/UID mappings. Preserve TLS, authentication and integrity checks.                                             |
| Cloud disabled / `OCR_CLOUD_POLICY_CONFIGURATION` | Save the endpoint/key in Paperless and explicitly authorize Cloud. Review service status and IAM scope migration for an existing realm. Local needs no Azure.                                |
| Missing Azure configuration                       | Enter the approved endpoint/key in Paperless Remote OCR. Saving credentials alone grants no submission authorization.                                                                        |
| Cloud configured but no recognition               | Check pause gate, effective UI mode/overrides, accepted policy and supported options. Source-text handling may need no external recognition.                                                 |

If **18000 is occupied**, choose `SD6_WEB_PORT=18010` before setup of a fresh,
separately owned configuration, retaining that value. Existing state preserves its
saved port; do not regenerate it. If port **19443** conflicts during OCR setup, use its
`SD6_IAM_PORT` before provisioning. For logs/status, use the scripts above. If UI works
but ACL is stopped, integrated status will fail: quiesce work and use explicit
`up-integrated.sh`, not UI health alone.

### Verification evidence and limits

Recorded **November 27, 2026** campaigns passed Paperless standalone, OCR Service
standalone, integrated Local OCR, clean deployment, authentication, durable receipt
and intake materialization, restart/persistence qualification, Cloud offline
qualification, and synthetic project migration/rollback. The infrastructure regression
campaign recorded **94 passed, one skipped, zero failures**; it was not rerun for this
README update.

The clean installation used the existing workspace and qualified build cache/images;
earlier reproducibility checks used independent source copies. **A real clone from
remote repositories and a full build without cache have not been verified.** No real
Azure request was made during the current clean installation. Historical Azure
experiments are separate evidence. These results do not establish complete format
parity, full CI/CD, production/security acceptance or human approval.
The updated UI configuration deployment now passes OCR/Paperless readiness and
synthetic Local E2E: eight + six runtime containers, authenticated administrative
connectivity, successful Local `OcrCompleted`, published outbox, received receipt and
applied intake. Document 1 contains “This is a test document.” No Azure endpoint/key
is configured; Cloud remains unauthorized. Real Azure and manual browser verification
remain pending. The Paperless build emitted missing-translation warnings; these did
not prevent compilation or readiness. See [Docker qualification evidence](docker/README.md)
for the earlier campaigns and their boundaries.

## Upstream Paperless-ngx

Paperless-ngx is a document management system that transforms your physical documents into a searchable online archive so you can keep, well, _less paper_.

Paperless-ngx is the official successor to the original [Paperless](https://github.com/the-paperless-project/paperless) & [Paperless-ng](https://github.com/jonaswinkler/paperless-ng) projects and is designed to distribute the responsibility of advancing and supporting the project among a team of people. [Consider joining us!](#community-support)

Thanks to the generous folks at [DigitalOcean](https://m.do.co/c/8d70b916d462), a demo is available at [demo.paperless-ngx.com](https://demo.paperless-ngx.com) using login `demo` / `demo`. _Note: demo content is reset frequently and confidential information should not be uploaded._

- [Features](#features)
- [Getting started](#getting-started)
- [Contributing](#contributing)
  - [Community Support](#community-support)
  - [Translation](#translation)
  - [Feature Requests](#feature-requests)
  - [Bugs](#bugs)
- [Related Projects](#related-projects)
- [Important Note](#important-note)

<p align="right">This project is supported by:<br/>
  <a href="https://m.do.co/c/8d70b916d462" style="padding-top: 4px; display: block;">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://opensource.nyc3.cdn.digitaloceanspaces.com/attribution/assets/SVG/DO_Logo_horizontal_white.svg" width="140px">
      <source media="(prefers-color-scheme: light)" srcset="https://opensource.nyc3.cdn.digitaloceanspaces.com/attribution/assets/SVG/DO_Logo_horizontal_blue.svg" width="140px">
      <img src="https://opensource.nyc3.cdn.digitaloceanspaces.com/attribution/assets/SVG/DO_Logo_horizontal_black_.svg" width="140px">
    </picture>
  </a>
</p>

# Features

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/paperless-ngx/paperless-ngx/main/docs/assets/screenshots/documents-smallcards-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/paperless-ngx/paperless-ngx/main/docs/assets/screenshots/documents-smallcards.png">
  <img src="https://raw.githubusercontent.com/paperless-ngx/paperless-ngx/main/docs/assets/screenshots/documents-smallcards.png">
</picture>

A full list of [features](https://docs.paperless-ngx.com/#features) and [screenshots](https://docs.paperless-ngx.com/#screenshots) are available in the [documentation](https://docs.paperless-ngx.com/).

# Getting started

The easiest way to deploy paperless is `docker compose`. The files in the [`/docker/compose` directory](https://github.com/paperless-ngx/paperless-ngx/tree/main/docker/compose) are configured to pull the image from the GitHub container registry.

If you'd like to jump right in, you can configure a `docker compose` environment with our install script:

```bash
bash -c "$(curl -L https://raw.githubusercontent.com/paperless-ngx/paperless-ngx/main/install-paperless-ngx.sh)"
```

More details and step-by-step guides for alternative installation methods can be found in [the documentation](https://docs.paperless-ngx.com/setup/#installation).

Migrating from Paperless-ng is easy, just drop in the new docker image! See the [documentation on migrating](https://docs.paperless-ngx.com/setup/#migrating-to-paperless-ngx) for more details.

<!-- omit in toc -->

### Documentation

The documentation for Paperless-ngx is available at [https://docs.paperless-ngx.com](https://docs.paperless-ngx.com/).

# Contributing

If you feel like contributing to the project, please do! Bug fixes, enhancements, visual fixes etc. are always welcome. If you want to implement something big: Please start a discussion about that! The [documentation](https://docs.paperless-ngx.com/development/) has some basic information on how to get started.

## Community Support

People interested in continuing the work on paperless-ngx are encouraged to reach out here on github and in the [Matrix Room](https://matrix.to/#/#paperless:matrix.org). If you would like to contribute to the project on an ongoing basis there are multiple [teams](https://github.com/orgs/paperless-ngx/people) (frontend, ci/cd, etc) that could use your help so please reach out!

## Translation

Paperless-ngx is available in many languages that are coordinated on Crowdin. If you want to help out by translating paperless-ngx into your language, please head over to https://crowdin.com/project/paperless-ngx, and thank you! More details can be found in [CONTRIBUTING.md](https://github.com/paperless-ngx/paperless-ngx/blob/main/CONTRIBUTING.md#translating-paperless-ngx).

## Feature Requests

Feature requests can be submitted via [GitHub Discussions](https://github.com/paperless-ngx/paperless-ngx/discussions/categories/feature-requests), you can search for existing ideas, add your own and vote for the ones you care about.

## Bugs

For bugs please [open an issue](https://github.com/paperless-ngx/paperless-ngx/issues) or [start a discussion](https://github.com/paperless-ngx/paperless-ngx/discussions) if you have questions.

# Related Projects

Please see [the wiki](https://github.com/paperless-ngx/paperless-ngx/wiki/Related-Projects) for a user-maintained list of related projects and software that is compatible with Paperless-ngx.

# Important Note

> Document scanners are typically used to scan sensitive documents like your social insurance number, tax records, invoices, etc. **Paperless-ngx should never be run on an untrusted host** because information is stored in clear text without encryption. No guarantees are made regarding security (but we do try!) and you use the app at your own risk.
> **The safest way to run Paperless-ngx is on a local server in your own home with backups in place**.
