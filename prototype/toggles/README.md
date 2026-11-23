# Lab 8 — Activity #2 isolated characterizations

This directory adds no production flag or application behavior. The bounded owner
request authorizes laboratory tests, evidence and documentation only. AI assistance:
Codex. Human review remains pending.

Run from the workspace root with existing Python development dependencies:

```sh
python3 -B paperless-ngx/prototype/toggles/run.py --output /tmp/lab08-activity2-backend
```

`LAB8_PYTHON` selects an existing interpreter; `LAB8_PYTHONPATH` supplies its
existing dependency paths. The executed session used Python 3.12 with already
cached distributions under `/home/university/.cache/uv/archive-v0/`. It installed
nothing. `run.py` reuses Activity #1's disposable SQLite/media/config launcher and
executes five existing production test functions (nine cases) plus one laboratory
rollback test. The new test calls actual `admit_reprocess`, reads actual ORM rows,
and reuses original fixtures, including their stubbed availability boundary.
It submits nothing to the operational ACL, broker or OCR Service. The recorded
request is admitted but unpublished (`send_count=0`). Other existing cases verify
application of a retained result and preservation of I8 identity after switch-off.

## Network-free Compose demonstration

```sh
docker compose -p sd6-lab08-toggles \
  -f paperless-ngx/prototype/compose.lab.yaml \
  -f paperless-ngx/prototype/toggles/compose.toggles.lab.yaml \
  --profile lab config --format json
docker compose -p sd6-lab08-toggles \
  -f paperless-ngx/prototype/compose.lab.yaml \
  -f paperless-ngx/prototype/toggles/compose.toggles.lab.yaml \
  --profile lab run --rm --no-deps --pull never lab-harness
```

The second file extends the existing laboratory tool, mounting current Django
source read-only. Relative paths resolve against the **first** Compose file.
Only the already present Django image is used. There is no network or named
volume, no operational service, no private environment input and no image build.
Original image volume paths are masked by disposable tmpfs. Seven checks import
real settings and `ocr_backend` in fresh processes: initial/enabled/disabled/
restored configuration and three invalid prerequisite/profile configurations.
Each successful process also proves that changing `os.environ` after settings
initialization does not reload the public selector. No restart of an application
container is performed.

The effective values in the original integration overlays can also be verified
without starting a container:

```sh
python3 -B paperless-ngx/prototype/toggles/compose_flags.py \
  --output /tmp/lab08-compose-flags-resolution.json
```

This invokes only `docker compose config --no-env-resolution`, with `/dev/null`
as the interpolation env file, a clean synthetic environment and unused temporary
mount paths. Five checks cover default-disabled values, environment enablement,
literal overlay precedence over shell `false`, a final selector-only rollback
override preserving G1/connector, and restoration of the enabled model. Cloud OCR
remains unconfigured in every resolved model. Expected output is `passed: 5`,
`failed: 0`, `skipped: 0`, exit 0. This proves configuration resolution, separately
from the recorded ORM admission rollback; it does not apply a deployment change.

## Actual Angular availability control

Reuse the existing disposable backend with public compiled frontend assets:

```sh
python3 -B paperless-ngx/prototype/tests/e2e/disposable_backend.py \
  --static /tmp/sd6-lab08/static-resolved --port 18084
LAB8_DISPOSABLE=true LAB8_BASE_URL=http://127.0.0.1:18084 \
LAB8_PLAYWRIGHT_MODULE=/home/university/.npm/_npx/e41f203b7505f1fb/node_modules/playwright \
LAB8_OUTPUT=/tmp/lab08-activity2-frontend \
node paperless-ngx/prototype/toggles/frontend.cjs
```

The assets/package paths above are the exact existing local paths used; on another
host supply its collected English assets and installed Playwright package. Stop
only this owned backend with Ctrl+C after testing. The browser varies only the
disposable `GET /api/ui_settings/` response. It exercises the compiled Angular
reprocess modal in four fresh contexts and records real screenshots. API writes
are aborted and counted. It closes the modal without submitting. No actual cloud
engine or cloud credentials are configured. This control belongs to the legacy
cloud parser and does **not** select the .NET service.

## Existing service tests, without Activity #1 contract suites

Use an external already restored artifacts directory, and preserve source-control
query disabling. The exact executed Search command is:

```sh
dotnet test search-service/tests/SearchService.Api.Tests/SearchService.Api.Tests.csproj \
  --artifacts-path /tmp/sd6-lab08/build/search --no-restore \
  --filter 'FullyQualifiedName~SearchEngineConfigurationTests|FullyQualifiedName~Readiness_uses_configured_provider_endpoint_and_credentials|FullyQualifiedName~Readiness_reflects_the_engine_while_liveness_stays_independent|FullyQualifiedName~Readiness_rejects_a_different_engine_than_the_selected_provider' \
  --results-directory /tmp/lab08-activity2-search --logger 'trx;LogFileName=search.trx' \
  -m:1 -nr:false -p:UseSharedCompilation=false \
  -p:EnableSourceControlManagerQueries=false -p:EnableSourceLink=false -p:NuGetAudit=false
```

The original OCR controls/JWT selection used
`ocr-service/tests/OcrService.Api.Tests/OcrService.Api.Tests.csproj`, external
artifacts `/tmp/sd6-commit-audit-9vwspem5/dotnet-ocr`, the same build switches,
and filter
`FullyQualifiedName~DiagnosticsDisabledByDefaultLeavesStatusUnmapped|FullyQualifiedName~RejectedRequestsFailClosedBeforeTheHandler|FullyQualifiedName~ArtifactStorageCompositionTests`.
It tests standard middleware against the existing fake IdP and temporary artifact
directories. It does not authenticate against operational Keycloak or run OCR.

## Separate engineering review

```sh
python3 -B paperless-ngx/prototype/toggles/run.py \
  --review --output /tmp/lab08-engineering-review
```

This selects the existing outage/fallback/log-scrubbing characterizations plus
`test_error_exposure.py`, an actual failure-signal/authenticated-task-API proof.
The latter intentionally characterizes a current defect; its passing result means
the synthetic exposure was reproduced, **not** that generic-error requirements
are satisfied. See [engineering-review.md](engineering-review.md). Keep that
review and its evidence outside Lab 8 Markdown/PDF and laboratory image exports.

## Evidence and limits

Published Activity #2 evidence is in the documentation repository at
`analysis-artifacts/labs/images/lab08/activity2/`. Every inventory record includes
ownership, source/default, on/off behavior, dependencies, layer, restart behavior,
source/test evidence, classification and verification status. Production source,
tests, configuration, contracts, durable state and Activity #1 evidence are retained.
No deployment/cutover, parity, coverage, live OpenSearch or distributed OCR E2E
acceptance follows from these component checks.
