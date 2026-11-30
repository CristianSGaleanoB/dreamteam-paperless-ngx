# Paperless Docker operations

Compose V2 **2.38.2** was inspected. Project-controlled configurations use `.yaml`;
upstream `.yml` examples and genuine editor/laboratory configurations keep their
established paths. Dockerfiles remain beside their source contexts. No dependency,
image-base version, runtime user, public port, security policy or application contract
is changed by this reorganization. No `container_name` is added.

Use `scripts/docker/` from any working directory. `scripts/dev/*.sh` are compatibility
forwarders because those commands were already published; they contain no parallel
provisioning implementation. Move existing automation to the new paths before a future
explicit removal of these wrappers. The Python implementation is `deployment.py`.

The fresh default projects are `paperless` and `ocr`. Set both a unique
`SD6_PAPERLESS_PROJECT`/`SD6_OCR_PROJECT` and external
`SD6_PAPERLESS_STATE`/`SD6_OCR_STATE` for parallel installations; also select available
`SD6_WEB_PORT`/`SD6_IAM_PORT` **before setup**. Existing ready.json project identities
remain authoritative by default. An explicit conflicting project is refused; changing
an environment variable does not migrate data. Legacy `_DEV_PROJECT`/`_DEV_STATE`
inputs and the internal `SD6_DEV_STATE` interpolation alias remain supported.

Container names follow `<project>-<service>-<replica>`. Internal service DNS keys stay
unchanged: they participate in TLS certificates, issuers, connection strings and
recovery configuration. `container.sh SERVICE` resolves exactly one running container
through Compose labels; `project.sh` prints the selected project. Neither depends on
the physical container name. Multiple replicas require an explicitly selected instance.

The naming update is an operational refactor, not production-readiness acceptance.
Historical specification commands retain their citation context; the table below maps
their original paths. No compatibility versions or experimental configurations were
deleted or consolidated. Existing `extends`/overlays share runtime definitions without
mixing distinct manifests, frozen profiles or security boundaries.

## Layout and composition

```text
Dockerfile                         # Upstream application/source build, unchanged
.dockerignore                      # Existing source allowlist, unchanged
PaperlessAcl/Dockerfile             # Existing .NET ACL source build, unchanged
PaperlessAcl/Dockerfile.dockerignore
docker/
  compose/                         # Upstream examples plus project runtime/integration
  rootfs/                          # Runtime scripts and application image inputs
scripts/
  docker/                          # Independent and integrated deployment operations
  dev/*.sh                         # Compatibility forwarders
```

The supported launcher loads **docker-compose.postgres-tika.yml → compose.runtime.yaml**.
After explicit integration preparation it adds **compose.integration.yaml**. A migrated
installation loads **compose.retained-resources.yaml** last. Standalone Paperless needs
no OCR checkout, network, certificate, manifest or credential. Its existing webserver
image includes the web application, worker/scheduler and consumer processes; this
refactor does not invent a separate worker service.

All first Compose files remain in `docker/compose/`, preserving the repository-root
build context and relative mount resolution. Project-owned historical ACL prototypes
are centralized there with explicit `prototype` names. Their sample paths now resolve
against the actual upstream base file. They are preserved for history and are not
selected by the supported G5 integration.

## Compose inventory

| Previous file                                               | Current file                                                | Responsibility and services                                                        | Composition / inputs                                                                                         | Consumers and disposition                                                    |
| ----------------------------------------------------------- | ----------------------------------------------------------- | ---------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------ | ---------------------------------------------------------------------------- |
| `docker-compose.acl-override.yml`                           | `docker/compose/compose.acl-adapter-prototype.yaml`         | Historical prototype adapter; webserver                                            | Upstream PostgreSQL/Tika first. Historical ACL flag/endpoint                                                 | Renamed/moved: Historical ACL README/setup guide; excluded from G5 launcher  |
| `PaperlessAcl/docker-compose.acl.yml`                       | `docker/compose/compose.acl-prototype.yaml`                 | Historical prototype ACL with S3 transport; acl                                    | Prototype adapter after upstream base. SD6_LOCAL_BUILD_ROOT and private acl.aws.env                          | Renamed/moved: Historical ACL README/setup guide; excluded from G5 launcher  |
| `.devcontainer/docker-compose.devcontainer.sqlite-tika.yml` | `.devcontainer/docker-compose.devcontainer.sqlite-tika.yml` | Editor development environment; broker, paperless-development, gotenberg, tika     | VS Code Dev Containers. Editor-only bind mounts                                                              | Kept: devcontainer.json; meaningful development names preserved              |
| `prototype/compose.lab.yaml`                                | `prototype/compose.lab.yaml`                                | Retained isolated laboratory; lab-harness                                          | Own lab project; toggle overlay follows lab base. Synthetic/offline lab inputs                               | Kept: prototype README/tests; preserved unchanged                            |
| `prototype/compose.search.lab.yaml`                         | `prototype/compose.search.lab.yaml`                         | Retained isolated laboratory; search-engine                                        | Own lab project; toggle overlay follows lab base. Synthetic/offline lab inputs                               | Kept: prototype README/tests; preserved unchanged                            |
| `prototype/toggles/compose.toggles.lab.yaml`                | `prototype/toggles/compose.toggles.lab.yaml`                | Retained isolated laboratory; lab-harness                                          | Own lab project; toggle overlay follows lab base. Synthetic/offline lab inputs                               | Kept: prototype README/tests; preserved unchanged                            |
| `docker/compose/docker-compose.postgres.yml`                | `docker/compose/docker-compose.postgres.yml`                | Upstream standalone example; broker, db, webserver                                 | Standalone upstream example. docker-compose.env; Portainer requires stack.env                                | Kept: Upstream installer/docs/CI as applicable; preserved unchanged          |
| `docker/compose/docker-compose.yml`                         | `docker/compose/docker-compose.yml`                         | Upstream standalone example; broker, db, webserver                                 | Standalone upstream example. docker-compose.env; Portainer requires stack.env                                | Kept: Upstream installer/docs/CI as applicable; preserved unchanged          |
| `docker/compose/docker-compose.mariadb.yml`                 | `docker/compose/docker-compose.mariadb.yml`                 | Upstream standalone example; broker, db, webserver                                 | Standalone upstream example. docker-compose.env; Portainer requires stack.env                                | Kept: Upstream installer/docs/CI as applicable; preserved unchanged          |
| `docker/compose/docker-compose.postgres-tika.yml`           | `docker/compose/docker-compose.postgres-tika.yml`           | Upstream standalone example; broker, db, webserver, gotenberg, tika                | Standalone upstream example. docker-compose.env; Portainer requires stack.env                                | Kept: Upstream installer/docs/CI as applicable; preserved unchanged          |
| `docker/compose/docker-compose.sqlite-tika.yml`             | `docker/compose/docker-compose.sqlite-tika.yml`             | Upstream standalone example; broker, webserver, gotenberg, tika                    | Standalone upstream example. docker-compose.env; Portainer requires stack.env                                | Kept: Upstream installer/docs/CI as applicable; preserved unchanged          |
| `docker/compose/compose.sd6-integration.yaml`               | `docker/compose/compose.integration.yaml`                   | Explicit connection to independent OCR; webserver, acl                             | Upstream PostgreSQL/Tika + runtime. Generated connector/ACL inputs; measured manifest; external OCR networks | Renamed/moved: scripts/docker/integrate.py + deployment.py; onboarding tests |
| `docker/compose/docker-compose.ci-test.yml`                 | `docker/compose/docker-compose.ci-test.yml`                 | Upstream CI dependencies; gotenberg, tika, greenmail, nginx                        | Standalone upstream example. docker-compose.env; Portainer requires stack.env                                | Kept: Upstream installer/docs/CI as applicable; preserved unchanged          |
| `docker/compose/docker-compose.portainer.yml`               | `docker/compose/docker-compose.portainer.yml`               | Upstream standalone example; broker, db, webserver                                 | Standalone upstream example. docker-compose.env; Portainer requires stack.env                                | Kept: Upstream installer/docs/CI as applicable; preserved unchanged          |
| `docker/compose/docker-compose.mariadb-tika.yml`            | `docker/compose/docker-compose.mariadb-tika.yml`            | Upstream standalone example; broker, db, webserver, gotenberg, tika                | Standalone upstream example. docker-compose.env; Portainer requires stack.env                                | Kept: Upstream installer/docs/CI as applicable; preserved unchanged          |
| `docker/compose/compose.sd6-dev.yaml`                       | `docker/compose/compose.runtime.yaml`                       | Independent source-built Paperless runtime; db, webserver, broker, tika, gotenberg | Upstream docker-compose.postgres-tika.yml. Generated state, DB password, web port, Paperless env file        | Renamed/moved: scripts/docker/deployment.py; onboarding tests                |
| `docker/compose/docker-compose.sqlite.yml`                  | `docker/compose/docker-compose.sqlite.yml`                  | Upstream standalone example; broker, webserver                                     | Standalone upstream example. docker-compose.env; Portainer requires stack.env                                | Kept: Upstream installer/docs/CI as applicable; preserved unchanged          |

New `compose.retained-resources.yaml` binds only existing external volumes/networks.
Its required old project identity has no machine-specific default. Upstream examples
are deliberately not deduplicated or renamed: installers, editor tooling and CI retain
their own requirements and compatibility. `.github/workflows/ci-docker.yml` still builds
the root Dockerfile; backend CI retains `docker-compose.ci-test.yml`.

## Standalone and integrated commands

From this repository, for a fresh standalone configuration:

```bash
./scripts/docker/setup.sh
./scripts/docker/config.sh
./scripts/docker/build.sh
./scripts/docker/up.sh
./scripts/docker/status.sh
./scripts/docker/logs.sh
./scripts/docker/stop.sh
```

Run the next command only after the previous one succeeds. The application is at
http://localhost:18000 unless a different free `SD6_WEB_PORT` was saved during setup.
Read the private `login.txt` locally; scripts do not print credentials. Existing state
and ports are preserved. `stop.sh` retains all data and private inputs.

Dependency pulls during `build.sh` use `--policy missing`: missing images are fetched
on new hosts, while cached tags are retained. This is not an update check. To refresh
the existing dependency references intentionally, from this repository and with the
same saved state override:

```bash
PYTHONPATH=scripts/docker python3 -B - <<'PY'
import deployment as d
d.check()
d.docker(*d.compose('pull', '--policy', 'always',
    'db', 'broker', 'tika', 'gotenberg'), show=True)
PY
```

No containers are started/recreated. Record resolved image IDs/digests and requalify
the affected images before a separately reviewed update; retained version tags can
resolve to new bytes. Source builds and application recreation remain separate steps.

For a fresh integrated installation, first complete independent OCR preparation and
verify its status, then prepare this repository without starting it standalone:

```bash
./scripts/docker/setup.sh
ocr_state=$(../ocr-service/scripts/docker/paths.sh)
./scripts/docker/integrate.sh --ocr-state "$ocr_state"
./scripts/docker/config.sh
./scripts/docker/build.sh
./scripts/docker/up-integrated.sh
./scripts/docker/status.sh
```

With an already running standalone environment, quiesce imports and stop it before
the explicitly requested remote selection. Integration uses the actual measured OCR
manifest and existing private connector inputs. It creates no substitute OCR database,
broker or IAM. The main README retains optional Cloud and provider-recovery procedures;
no Azure configuration is needed for Local OCR.

`integrate.sh` records the uid/gid the integrated webserver runs as (`SD6_PAPERLESS_UID`
and `SD6_PAPERLESS_GID`, from `PAPERLESS_UID` in `scripts/docker/integrate.py`), and
`build.sh` builds the image with that owner. Startup then has nothing to re-own, which
otherwise takes minutes on Docker Desktop/WSL. Rebuild after re-running `integrate.sh` on
an existing installation; standalone builds keep uid/gid 1000.

Fresh projects generate `paperless-webserver-1`, `paperless-db-1`,
`paperless-broker-1`, `paperless-tika-1`, `paperless-gotenberg-1` and, when integrated,
`paperless-acl-1`. Fresh source image tags are `paperless/django:local` and
`paperless/acl:local`. Service keys/DNS stay compatible with legacy and TLS inputs.
Use `./scripts/docker/project.sh` and `./scripts/docker/container.sh webserver` to
discover the actual saved installation rather than assuming those generated names.

## Persistence and network boundaries

| Logical volume | Existing physical volume    | Consumer / mount                     |
| -------------- | --------------------------- | ------------------------------------ |
| data           | sd6-paperless-dev_data      | webserver /usr/src/paperless/data    |
| media          | sd6-paperless-dev_media     | webserver /usr/src/paperless/media   |
| export         | sd6-paperless-dev_export    | webserver /usr/src/paperless/export  |
| consume        | sd6-paperless-dev_consume   | webserver /usr/src/paperless/consume |
| pgdata         | sd6-paperless-dev_pgdata    | db /var/lib/postgresql               |
| redisdata      | sd6-paperless-dev_redisdata | broker /data                         |

Paperless owns these databases/documents/users and canonical OCR materialization.
ACL private inputs/artifact bindings remain at their original paths. The existing
default network isolates standalone components; integration adds the private connector
network and explicitly joins the OCR `g5`/`iam` networks. Databases, brokers and ACL
gain no host ports. Web access remains loopback-only. Existing users, trust inputs,
TLS and broker grants remain required. The independent OCR broker's derived key/ACL
staging uses its private tmpfs so it can regenerate safely after restart.

## Existing installation migration and rollback

Current `sd6-paperless-dev`/`sd6-ocr-dev` resources are still running under their saved
identities. Renamed files do not migrate containers. The complete two-project
[migration/backup/rollback sequence](../../ocr-service/docker/README.md#existing-integrated-installation-migration-and-rollback)
must be reviewed and explicitly authorized before stopping either active project.

Paperless's helper defaults to a read-only plan:

```bash
./scripts/docker/migrate-project.sh --to paperless
```

It preserves the six physical volumes, `default`/`connector` networks, all private
inputs and the original image namespace. Its `--apply` mode only changes backed-up
metadata, requires stopped source/target projects and refuses foreign/occupied
resources. It never stops or removes containers. The inspected installed integrated
topology must be present; this helper does not invent missing resources for a different
historical installation. Metadata rollback requires both projects stopped and uses
`./scripts/docker/migrate-project.sh --rollback`; refresh OCR integration before restart.
The original installation has not been migrated. Synthetic migration qualification
is recorded separately; it does not authorize downtime for the original projects.

## Repository paths and source build contexts

Standalone operations are rooted in this checkout, independent of the shell directory.
For non-sibling integration, export `SD6_OCR_REPOSITORY` for discovery and pass the
selected OCR `paths.sh` output to `integrate.sh --ocr-state`. The state records its
source checkout; current bindings no longer assume that source is a fixed sibling.
OCR's guarded stop/selection tooling needs `SD6_PAPERLESS_REPOSITORY` and the applicable
Paperless state override when that checkout is elsewhere.

The existing ACL Dockerfile consumes canonical workspace-shaped paths for shared
contract/trust build inputs. Keep that Dockerfile beside its project. With arbitrary
checkout locations, use the existing packager to build a source-only context with
canonical directory names, without changing the actual checkout paths:

```bash
# Set these to the selected source checkouts; no fixed username/workspace is required.
context_parent=$(mktemp -d "${TMPDIR:-/tmp}/sd6-acl-context.XXXXXX")
python3 "$SD6_OCR_REPOSITORY/docker/prepare-build-contexts.py"   --paperless-repository "$PWD" --ocr-repository "$SD6_OCR_REPOSITORY"   --output "$context_parent/source"
export SD6_ACL_BUILD_CONTEXT="$context_parent/source"
./scripts/docker/build.sh
```

Run that example from this repository root. Keep the selected build-context override
available for related config commands, and repackage into a new directory after source
changes. The default conventional sibling layout needs no exported context override.
The packager excludes caches/generated .NET output but preserves legitimate rootfs
`usr/local/bin` runtime scripts; it includes Azure/PDF-A, manifests and multiformat
build inputs. No private environment, certificate or document tree is packaged.

## Verification boundaries

Review the session report for exact static/build/runtime evidence. The frozen v4
helper mismatch is resolved by preserving exact runtime bytes separately from the
documented source, with raw integrity and scoped AST gates. Source-copy standalone
Paperless and authenticated integrated Local materialization have runtime evidence.
Paperless's 180-second initial healthcheck grace covers measured cold initialization;
the original probe, interval, timeout and retry count remain unchanged. Real Azure
E2E and production acceptance are separate and were not executed by this refactor.
The [integrated qualification record](../../ocr-service/docker/README.md#refactor-qualification)
records the completed restart, synthetic migration/rollback and Cloud offline checks,
their exact boundaries and the original installation's pending authorization.
The workspace `run-kikiki-compose.sh` remains historical and unmodified; current
repository entry points replace it operationally and never depend on `/tmp` overlays.

## Public OCR contract resources

Integrated onboarding mounts the canonical [OCR catalog](../contracts/ocr/README.md)
from `contracts/ocr/`, read-only with automatic host-directory creation disabled.
The ACL image copies the same catalog. Private `specs/` documentation is not a
deployment prerequisite. Standalone Paperless still requires no OCR checkout.

If integration previously stopped with `Missing bind source`, update the source
and rerun `integrate.sh --ocr-state "$ocr_state"`, then `config.sh`, `build.sh`,
`up-integrated.sh` and `status.sh` as documented. Existing private configuration,
credentials and data must be retained. Integration refresh validates their
integrity and does not generate a replacement credential.

See the [contract deployment verification record](contract-deployment-verification.md)
for scope, tests, candidate-source evidence and publication/recovery commands.

## UI-driven Azure configuration and upgrades

Use the existing Paperless Remote OCR fields and explicit Cloud authorization.
The application control plane uses authenticated HTTPS; OCR events remain unchanged.
Local is the default without Azure credentials. No terminal Azure provisioning,
manual policy generation or provider activation is required on a fresh installation.

OCR Service encrypts Azure versions in its own PostgreSQL database. Its automatically
created Data Protection keys persist in the private `azure-keyring` volume mounted
at `/var/ocr-secrets`. Back up and restore that volume together with the OCR database.
Host/root access to both permits decryption; this is local deployment secret storage,
not an external KMS. Losing the key ring makes retained credentials unrecoverable.
Never publish it, put it in images, or remove it as cleanup.

Normal Paperless startup applies Django migration **0017** for non-secret accepted
configuration metadata. OCR startup applies its explicit **005** migration for encrypted
configuration and revision/idempotency state. Preserve the OCR database and key-ring
volume together. No active database was migrated by this task.

For existing IAM realms, follow the additive
[scope upgrade](../../ocr-service/docker/keycloak/README.md#azure-administration-scope-migration)
using a separate operator token, then start OCR before integrated Paperless. Normal
OCR startup verifies scopes; application service accounts receive no realm management.
Historical file-based Cloud policies/credentials remain compatibility inputs; UI-managed
revisions take precedence. No private files or policies are automatically deleted.

The UI preserves explicit authorization when loading/saving/discarding configuration,
clears it when credentials, engine or mode change, and retains the same operation identity
for an unchanged uncertain-save retry. API key masks are omitted from updates;
actual service keys are never returned or newly persisted in Django. Local selection
revokes new Cloud admission while retained jobs keep their execution identity. Its
UI-managed empty engine overrides a historical Azure deployment setting in the
microservice adapter; legacy preference resolution remains unchanged. The affected
configuration/General routing suite passed 45 tests and two subtests.

Focused compilation and offline tests are recorded in
[OCR validation](../../ocr-service/docker/README.md#focused-verification-of-the-ui-configuration-change).
They include Django permission, masking, persistence, uncertain retry and policy checks,
Angular component/service tests and ACL authentication/transport checks. Updated Docker
deployment, real Azure E2E and post-publication fresh-clone verification remain **NOT RUN**.
Critical security review remains required. Earlier historical qualification results
have not been relabeled as evidence for this change.
