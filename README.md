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

## Capstone SD6 development

Paperless has its **own Docker Compose environment**, `sd6-paperless-dev`, and
does not require OCR Service to be cloned or running. Remote OCR is an optional
connection to a separate `sd6-ocr-dev` project. The existing `sd6-ocr-local`
deployment and all its private configuration, data and launchers are preserved.

This onboarding is **IMPLEMENTED**, with independent startup and scoped synthetic
integrated UI ingestion **VERIFIED** on 2026-11-24. See the
[incident report](../specs/verification/ocr-processing-incident-2026-11-24.md) for
eight representative formats, remaining legacy/UI defects and non-green regressions.
Clean image builds and complete qualification remain **NOT VERIFIED**. Secret
provisioning is a **Critical-review draft**, for local development only.

### Prerequisites

Use Linux (or a Linux WSL2 distribution), a rootful local Docker Engine, Docker
Compose **2.38.2+**, Buildx, Python **3.10+** and Git. Optional OCR integration also
needs OpenSSL **3+**, POSIX ACL utilities (`setfacl`/`getfacl`, Debian/Ubuntu package
`acl`) and a filesystem supporting POSIX ACLs. Native Windows/macOS bind mounts,
remote Docker, SELinux labels and rootless/user-remapped Docker are not qualified.
The image builds its frontend and includes Django/Celery and legacy OCR dependencies;
host Node, .NET, PostgreSQL and OCR engines are not required for the Docker procedure.

Check Docker access, registry/package connectivity, disk space and memory before
the first build (`docker compose version`, `docker buildx version`, `df -h`,
`free -h`, `docker system df`). A measured clean-build resource minimum is pending.
GitLab SSH access to this repository is also required.

### Quick Start

Select the SD6 delivery branch explicitly:

```bash
git clone --branch sprint-1 git@gitlab.com:jala-university1/cohort-3/ES.CSSD-365.GA.T2.26.M2/SC/dreamteam/paperless-ngx.git
cd paperless-ngx

./scripts/dev/setup.sh
./scripts/dev/config.sh
./scripts/dev/build.sh
./scripts/dev/up.sh
./scripts/dev/status.sh
```

No manual `.env`, password, certificate or host-directory preparation is needed.
After a successful start and status check, open **[http://localhost:18000](http://localhost:18000)** and
use the automatically initialized `admin` account. Read its generated credentials locally:

```bash
state=$(./scripts/dev/paths.sh)
cat "$state/login.txt"
```

An independent clone can live anywhere. Sibling directories are required only for
the existing ACL source build used by optional integration:

```text
any-directory/
  paperless-ngx/
  ocr-service/        # Optional; absent for standalone Paperless
```

### Generated configuration and startup

The scripts resolve paths from their own location and also work when invoked by
absolute path from another directory. They select
`docker/compose/docker-compose.postgres-tika.yml` followed by
`docker/compose/compose.sd6-dev.yaml`; no manual overlay selection is needed.
The official PostgreSQL/Valkey/Tika/Gotenberg setup is reused with a local Django
source build, generated passwords, named persistence and a loopback-only UI port.
Standalone selection is `OCR_SERVICE_MICROSERVICE=false`.

`setup` generates distinct cryptographic database, Django signing and initial-admin
credentials, outside both repositories. It never reads, sources or replaces a
repository `.env`. Defaults are under
`${XDG_STATE_HOME:-$HOME/.local/state}/sd6/paperless-<checkout-path-hash>/`.
`./scripts/dev/paths.sh` prints only that path. An explicit external absolute
`SD6_PAPERLESS_DEV_STATE` may select another directory; retain the same setting
for all commands. Keep that private directory together with its Docker volumes.
Repeated preparation verifies existing files and permissions without changing
credentials. Missing/changed inputs cause refusal, with no automatic replacement.

`config` validates Compose without printing its resolved secrets. `build` prepares
the Django image and pulls the four dependency images. `up` uses existing images
without building, pulling or recreating existing containers. PostgreSQL initializes
only an empty volume. The image's existing initialization applies Django migrations
and creates the generated admin only if no admin already exists; no user reset is
added here. See the existing [migration initialization](docker/rootfs/etc/s6-overlay/s6-rc.d/init-migrations/run)
and [superuser command](src/documents/management/commands/manage_superuser.py).

### Access, logs, stop and later starts

Open **[http://localhost:18000](http://localhost:18000)**. The username is `admin`. Obtain the generated
password locally from `login.txt` in the private state directory, for example:

```bash
state=$(./scripts/dev/paths.sh)
cat "$state/login.txt"
./scripts/dev/logs.sh         # Django/Celery; includes ACL after integration
./scripts/dev/stop.sh         # Stop this project; keep all persistent data
./scripts/dev/up.sh           # Normal later start; reuse configuration and images
./scripts/dev/status.sh
```

`status` checks expected running/healthy containers and HTTP availability. After
integration it also checks trusted ACL HTTPS readiness and the selected multiformat
backend. That does not establish successful OCR or canonical receipt application.
The logs wrapper suppresses generated 256-bit hexadecimal credentials (and public
digests of the same shape); still keep application logs private. Rebuild explicitly
after source changes. Applying a rebuilt image to an existing container needs a
separately reviewed targeted recreation; ordinary `up` does not silently deploy it.

### Optional remote OCR integration

For the isolated Azure F0 environment, follow the sibling OCR service's
[cloud Quick Start](../ocr-service/README.md#azure-f0-isolated-submissions-paused).
Then, from this checkout:

```sh
./scripts/dev/cloud.sh setup
./scripts/dev/cloud.sh integrate
./scripts/dev/cloud.sh build
./scripts/dev/cloud.sh up-integrated
```

Cloud commands preserve the existing local environment and save a separate project,
state, volumes, image names and free web port (18001 preferred). Integration discovers
the selected OCR networks and measured policy; Azure credentials stay in OCR Service.
Only after explicit synthetic-data/security/F0-budget authorization, run
`./scripts/dev/cloud.sh test --authorize-f0-single-page` to upload one generated
synthetic page through Paperless and pause submissions afterward. Real Azure and
the integrated cloud runtime still require that qualification. The commands below
retain their existing local OCR behavior.

First clone `ocr-service` beside `paperless-ngx` and
prepare/start OCR in its own project:

```bash
git clone --branch sprint-1 git@gitlab.com:jala-university1/cohort-3/ES.CSSD-365.GA.T2.26.M2/SC/dreamteam/ocr-service.git ../ocr-service
../ocr-service/scripts/dev/setup.sh
../ocr-service/scripts/dev/config.sh
../ocr-service/scripts/dev/build.sh
../ocr-service/scripts/dev/up.sh
../ocr-service/scripts/dev/status.sh
```

Then, from `paperless-ngx/`, prepare the connection and explicitly select remote OCR:

```bash
./scripts/dev/setup.sh
ocr_state=$(../ocr-service/scripts/dev/paths.sh)
./scripts/dev/integrate.sh --ocr-state "$ocr_state"
./scripts/dev/config.sh
./scripts/dev/build.sh
./scripts/dev/up-integrated.sh
./scripts/dev/status.sh
```

`integrate` only generates private connector/ACL configuration. It requires the
measured OCR manifest exported by `build.sh`; hand-entered pins are not installation
inputs. It consumes the **explicit generated state path**, rather than either
repository's private `.env`. The integration overlay adds the existing PaperlessAcl
host to the Paperless project and joins the external `sd6-ocr-dev_g5` and
`sd6-ocr-dev_iam` networks. It shares the required artifact directory, public CA,
pinned trust registry and dedicated ACL credentials. No replacement OCR database,
broker, Keycloak or converter is created by Paperless.
Every later Paperless command rechecks the referenced OCR generated inputs and
measured manifest/pin. Changed or missing inputs require review before reconnecting;
they are never silently adopted.

The G5/I8 contracts, machine clients/issuer/audiences/scopes, event signatures,
TLS verification, event-only results, canonical permissions and retained-work
recovery are unchanged. The existing integration defaults are rendered from
[Django inventory](.env.example) and [ACL inventory](PaperlessAcl/.env.example).
The direct source dependency on OCR's trust implementation exists only in the ACL
build; it does not affect either standalone environment.

`up-integrated` starts missing dependencies/ACL without recreation, then **explicitly
recreates only this development project's webserver** to attach its networks and
select `general-multiformat`. Finish/quiesce standalone imports and stop Paperless
before that step if it is already running. The same image starts its existing
workers/scheduler. Subsequent `up.sh` reuses the connected containers. These commands
never target `sd6-ocr-local` or the original Paperless installation.

Use synthetic documents only. Upload through this local UI, then correlate the
G5/I8 request, OCR job/outbox, signed result, durable receipt and canonical document;
check text/archive/thumbnail and duplicates. Backend readiness alone is not proof
of that flow. This E2E qualification is pending. For an orderly stop:

```bash
./scripts/dev/stop.sh
../ocr-service/scripts/dev/stop.sh
```

### Troubleshooting and configuration ownership

- Port 18000 occupied: startup fails with a clear error and leaves the existing
  owner untouched. The historical `sd6-ocr-local` deployment uses that port on this
  host. There is no automatic port change. To choose another port for a fresh
  development environment, set the existing override before setup:

  ```bash
  export SD6_WEB_PORT=18010
  ./scripts/dev/setup.sh
  ./scripts/dev/config.sh
  ./scripts/dev/build.sh
  ./scripts/dev/up.sh
  ./scripts/dev/status.sh
  ```

  The selected port is saved; generated URLs, login instructions, standalone and
  integrated Compose, conflict checks and status probes use it consistently.
  Existing generated state keeps its saved port and credentials. To select a
  different port without changing that state, also set `SD6_PAPERLESS_DEV_STATE`
  to a new external directory before setup. Do not edit private generated files.

- Missing images: complete `build.sh`. No automatic build occurs during ordinary start.
- Docker permission/build/download error: check daemon access, disk space and registry
  connectivity. Resolved private configuration is suppressed in error output.
- Incomplete setup or changed private input: inspect and back up the external state.
  Do not reset volumes, regenerate database passwords or overwrite `.env` to repair it.
- Integration requires missing networks/pin: start OCR with its own scripts and complete
  its measured build first. Both environments must use the same local Docker daemon.
- TLS/authentication failure: check clocks, one-year development certificate/trust
  validity, state/volume pairing and permissions. Do not disable authentication or
  certificate validation. Credential/certificate rotation requires reviewed handling.
- `setfacl` fails in a restricted UID namespace: run preparation on the Docker host
  with the documented UID mapping; never grant world-read access to private keys.
- Existing project resources belong to another checkout: use their owning state;
  scripts refuse adoption. State-path labels keep separate clones from accidentally
  taking over persistent resources.

Root and ACL `.env.example` files are public integration inventories with empty
secrets; they are not complete standalone runtime configuration. The generated
external files are the new development procedure. Existing manual deployment
runbooks remain for their existing targets. The upstream installation directions
below describe upstream Paperless, not this Capstone setup.
The [scenario-specific variable inventory](specs/dev-onboarding-environment-audit.csv)
records generated values, defaults and manual-deployment-only settings without secrets.

See [onboarding evidence and remaining gates](specs/dev-onboarding-verification.md).
No protected OCR documentation, application source, contract or private `.env` is
modified by this onboarding. Production use, runtime acceptance and Critical security
review remain separate human decisions.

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
