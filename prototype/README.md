# Lab 8 — Activity #1 test harness

This isolated laboratory belongs to the **Paperless-ngx repository**. It references
the sibling OCR Service and Search Service repositories in the existing SD6
workspace. It adds no application routes, contracts, flags or dependencies.
The English laboratory report belongs to the separate documentation repository:
`repository-docu/analysis-artifacts/labs/lab08-dreamTeam.md`.

## Layout and ownership

```text
prototype/
├── README.md
├── compose.lab.yaml
└── tests/
    ├── collect_evidence.py        # validates and publishes sanitized reports
    ├── contract/
    │   ├── run.py                 # wrappers around original suites
    │   ├── django_runner.py       # disposable Django test storage
    │   └── test_runner.py         # harness safety/reporting checks
    └── e2e/
        ├── browser.cjs            # real Chromium, Django and Angular
        ├── disposable_backend.py  # reuses original Playwright seed functions
        ├── make_fixture.py        # unique raster PDF, existing Pillow dependency
        ├── ocr_http.py            # guarded real HTTP upload scenarios
        ├── observe_django.py      # read-only, one-task Django observation
        ├── runtime_evidence.py    # operator-only service/broker diagnostics
        ├── preflight.py           # existing-container identities and HTTP checks
        └── search_probe.py        # readiness only; integrated Search stays skipped
```

## Prerequisites

Use the existing .NET 10 SDK, Python development dependencies (pytest,
pytest-django, pytest-mock and Pillow), and Playwright/Chromium. No additional
package manifest is introduced. Select an existing development interpreter with
`LAB8_PYTHON` for the Django wrapper. If dependencies live in an existing external
environment, `LAB8_PYTHONPATH` supplies its import paths to that wrapper.
Use a fresh output directory for each run; reports are never silently overwritten.

Commands below run from the workspace containing all three implementation projects.
Build outputs and temporary databases stay outside the repositories.

## Existing contract/component tests

```sh
python3 -B paperless-ngx/prototype/tests/contract/run.py \
  --suite all --output /tmp/lab08-contracts --artifacts /tmp/lab08-build
```

`--suite ocr|acl|django|search` selects one original suite. Use `--no-restore` only
after that external .NET artifacts directory has been restored. Existing NuGet
packages may need restoration; no project dependency is changed. SCM/source-link
queries are explicitly disabled. Local VSTest sockets must be permitted.

| Selection | Original owner/source                                                                                                                   | Scope                                                                                                                                        |
| --------- | --------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| OCR       | `ocr-service/tests/OcrService.EventContract.Tests/CanonicalCatalogTests*.cs`                                                            | Pinned catalog, positive/negative event vectors, missing schema, roundtrip                                                                   |
| ACL       | `paperless-ngx/PaperlessAcl/tests/PaperlessAcl.Tests/ContractTests.cs`, `G5DocumentInputTests.cs`, one `G5ConnectorTests.cs` regression | Historical v1 serialization plus current G5 inputs and truncated-PDF rejection with fake transport                                           |
| Django    | `paperless-ngx/src/documents/tests/test_ocr_g5_connector.py`, `test_ocr_intake.py`                                                      | Five selected functions, ten parametrized cases: identity, uncertain publication, definitive rejection, receipt deduplication and redelivery |
| Search    | `search-service/tests/SearchService.Api.Tests/Contracts/`                                                                               | Proposed OpenAPI/schema examples and semantic invariants, not live indexing                                                                  |

Outputs are `summary.json`, TRX/JUnit and per-suite logs. Counts include discovery,
passes, failures and skips. A zero-test run is an error. The wrapper returns the
first nonzero suite exit code and still records subsequent suites. Django uses
temporary SQLite/media/configuration and explicitly loaded plugins. Its targeted
invocation disables inherited coverage/xdist command-line options; repository gates
and configuration remain unchanged.

External symlinks give original .NET tests their expected catalog ancestry. They
point to original catalogs; no contract snapshot is copied or changed.

## Browser tests with disposable fixtures

The default lane reuses `paperless-ngx/src-ui/e2e/backend.py` seed functions. It
creates 61 synthetic documents in temporary SQLite and uses eager Celery and the
legacy index. It is **not remote OCR or Search Service E2E**. DEBUG is false and
the browser signs in through the real Django login form using the existing
disposable `playwright` fixture account. That account never exists in the SD6
deployment as a result of this harness.

If frontend dependencies have already produced collected assets, point the
launcher to that static root. The executed lane exported only compiled public
English UI assets from the running image, without rebuilding it:

```sh
mkdir -p /tmp/lab08-static/frontend
docker cp -L sd6-ocr-local-django-1:/usr/src/paperless/src/documents/static/frontend/en-US \
  /tmp/lab08-static/frontend/
python3 -B paperless-ngx/prototype/tests/e2e/disposable_backend.py \
  --static /tmp/lab08-static --port 18082
```

Run in a second terminal using the existing environment that can import Playwright:

```sh
LAB8_DISPOSABLE=true LAB8_BASE_URL=http://127.0.0.1:18082 \
LAB8_OUTPUT=/tmp/lab08-browser \
node paperless-ngx/prototype/tests/e2e/browser.cjs
```

If Playwright is already cached outside normal module resolution, set
`LAB8_PLAYWRIGHT_MODULE` to its package directory. The executed lane reused an
existing cached Playwright package; it did not install a new browser or package.
Stop only the launcher process with Ctrl+C after the run. Its context removes its
own temporary database/media; no user document cleanup is performed.

The scenarios validate session login, the document list with legacy search,
selection of a result, visible content matching the API, and a successful preview request with a visible PDF
canvas. They produce genuine screenshots and JSON with sanitized API paths,
statuses and time to response headers. No request headers, cookies, JWTs, body
contents or query strings are recorded.

A real-stack browser lane additionally requires `LAB8_AUTH_FILE`, an authorized
synthetic `LAB8_DOCUMENT_ID`, `LAB8_SYNTHETIC_DOCUMENT=true`, and a unique
`LAB8_SEARCH_TERM`. It remains unexecuted until that lane is authorized.

## Guarded distributed OCR E2E

Preparation performs no HTTP upload:

```sh
python3 -B paperless-ngx/prototype/tests/e2e/make_fixture.py /tmp/lab08-raster.pdf
python3 -B paperless-ngx/prototype/tests/e2e/ocr_http.py --output /tmp/lab08-ocr-prepared
```

The second command explicitly records two skipped cases. Before execution, the
owner must identify an authorized disposable environment and an existing fixture
account with upload/read permissions. Do not point this scenario at an ordinary
user account merely because its credentials are available. Credentials are read
from an external private JSON file containing either `token` or `username` and
`password`; never place that file in prototype or evidence.

Only after those prerequisites are confirmed:

```sh
python3 -B paperless-ngx/prototype/tests/e2e/ocr_http.py \
  --base-url http://127.0.0.1:18000 \
  --credentials-file /private/path/lab08-auth.json \
  --fixture /tmp/lab08-raster.pdf \
  --negative-fixture analysis-artifacts/e2e-document-corpus/08-malformed-corrupted/SD6-E2E-PDF-TRUNCATED-348.pdf \
  --output /tmp/lab08-ocr-execution --execute --confirm-disposable-environment
```

The operator needs Docker read/exec permissions for scoped diagnostics. The
positive scenario requires remote intake, terminal service/outbox metadata,
matching outcome/receipt identity, confirmed broker delivery, complete canonical
mutation, expected OCR markers and unchanged downloaded original. The negative
scenario requires the retained 64-byte corpus input, terminal INPUT_CONTENT
rejection, one send, no receipt, no service job and no canonical binding.

The client sends its own X-Correlation-ID but separately records the actual
persisted distributed correlation ID; it does not assume Django adopts the header.
Polling is bounded. On failure, it retains the task and stops instead of replaying
or deleting it. No public result endpoint, database write or recovery dispatch is
introduced. Operator SQL runs inside the owning service's database container with
read-only transactions; it is evidence collection, not an application data path.
Broker checks use XPENDING only, never XREADGROUP, ACK, replay or claim.

## Read-only provisioning and Search availability

```sh
python3 -B paperless-ngx/prototype/tests/e2e/preflight.py --output /tmp/lab08-preflight.json
python3 -B paperless-ngx/prototype/tests/e2e/search_probe.py --output /tmp/lab08-search.json
```

Preflight captures existing SD6 container identities, the actual Compose file list,
HTTP login availability and anonymous API rejection. It never dumps environment
variables. Search probing accepts `--base-url` only when an actual host is available;
health/readiness are explicitly connectivity checks. Integrated Django→Search→UI is
reported skipped because the current source has no operational query/indexing ACL.
The Lab 6 PoC is historical and was not checked out or reconstructed.

## Optional isolated Compose tool

```sh
docker compose -p sd6-lab08 -f paperless-ngx/prototype/compose.lab.yaml \
  --profile lab run --rm --no-deps --pull never lab-harness
```

This runs the seven harness safety/reporting checks in the existing local Django
image. It does not run the .NET suites or distributed E2E. It has no network, a
read-only root filesystem/source mount, no capabilities, a non-root user and
disposable tmpfs mounts masking the image's VOLUME declarations. It creates no
application volume and does not include, rebuild or recreate SD6 services.

Activity #2 uses the separate [existing-control characterizations](toggles/README.md).
Its original results are retained independently from subsequent Activity #1 executions.

### Manual OCR verification continuation

The authorized positive upload produced task `bcd65740-77f3-40b5-a8ee-86908c6081c8`
and document 594, but its original runner failed with `SERVICE_LOCAL_METADATA_UNAVAILABLE`.
The diagnostic query now uses the existing PostgreSQL peer map (`postgres` OS identity
to `ocr_admin` database role), remains read-only and stops on SQL errors. Read-only
collection subsequently succeeded, including the service outbox and broker pending check.
The owner subsequently completed every positive HTTP assertion against the same
task: one PASS, zero FAIL, exit 0, 11.4846 s verification time, with screenshot.

Use `--scenario positive --verify-task-id <existing-task-uuid>` with the original
`--fixture` to run all existing positive assertions without another upload. This
records `verification_seconds`, not a new upload's end-to-end duration. Use
`--scenario negative --negative-fixture <retained-64-byte-pdf>` separately for the
malformed-input upload, only in the authorized disposable lane. The default `all`
selection and stop-on-failure behavior remain. Safe failure codes are allowlisted;
raw exceptions, credentials and task failure bodies are not printed.

The first negative upload is retained as task `df2fb788-3432-48dc-afa0-7e8cd4c7ae5e`.
Its original runner failed at `EXPECTED_INPUT_CONTENT_DIAGNOSTIC`: the API returns
the exact rejection under v10 `result_data.error_message`, while the runner read
the v9 `result` field. A scoped read-only HTTP observation confirmed the exact
`OCR_PUBLICATION_REJECTED:INPUT_CONTENT` diagnostic. The harness now reads the
appropriate version's error field, preserves every rejection/state assertion,
and supports `--scenario negative --verify-task-id <existing-task-uuid>` with the
retained `--negative-fixture`, checking its SHA-256 against the intake. No upload,
ACK or recovery action occurs in that mode. The original negative FAIL remains
unchanged; corrected manual verification is pending.

Exact manual commands, prerequisites, evidence limits and screenshot captions are in
[manual-evidence.md](manual-evidence.md). The original 13 regressions passed
manually; the expanded 18-case selection is prepared and NOT EXECUTED. Its new
cases reject missing/wrong diagnostics, traceback-only matches and fixture mismatch.

## Published Activity #1 evidence

`tests/collect_evidence.py` validates the recorded TRX/JUnit counters and publishes
sanitized JSON, log excerpts and actual screenshots into the documentation repository.
The final continuation uses a versioned `images/lab08/final/` directory, preserving
the earlier snapshot. See the English Lab 8 report for the selected run and limits.

## Search HTTP continuation

`compose.search.lab.yaml` provisions only Elasticsearch 8.19.0 under a distinct
project. It matches the engine version already declared by Search Service. Data
is disposable tmpfs, the published port is loopback-only and no operational
network or volume is attached. This uses the existing Development configuration;
it is not production IAM qualification. Run from the workspace root:

```sh
docker pull docker.elastic.co/elasticsearch/elasticsearch:8.19.0
docker compose -p sd6-lab08-search -f paperless-ngx/prototype/compose.search.lab.yaml \
  up -d --no-build --pull never search-engine
python3 -B paperless-ngx/prototype/tests/e2e/search_http.py \
  --output /tmp/lab08-search-http --artifacts /tmp/sd6-lab08/build/search
```

The artifacts path must contain the restored existing Search projects. If setting
up a fresh artifacts directory, restore the existing API project there first,
with `EnableSourceControlManagerQueries=false` and `EnableSourceLink=false`; no
dependency declaration or application file needs changing. The executed lane
reused the restored external directory from the 79 contract cases.

The script builds the unmodified API, checks the owned engine's cluster name and
version, and starts two owned loopback API processes on ports 19882 and 19883.
One uses the real engine; the other points to an unused local port to verify
dependency failure. It terminates only those child processes after the tests.
It records seven HTTP cases and skips document indexing/query/visualization,
because those application APIs do not exist. No index write is issued.
The log formatter is configured as JSON in the test-process environment only.

One original live-integration test can also be reused without repeating contracts:

```sh
SEARCH_TEST_ELASTICSEARCH=http://127.0.0.1:19920 \
dotnet test search-service/tests/SearchService.Api.Tests/SearchService.Api.Tests.csproj \
  --artifacts-path /tmp/sd6-lab08/build/search --no-build --no-restore \
  --filter FullyQualifiedName~Elasticsearch_readiness_uses_a_real_engine \
  --results-directory /tmp/lab08-search-live --logger 'trx;LogFileName=search-live.trx' \
  -p:EnableSourceControlManagerQueries=false -p:EnableSourceLink=false
```

`search_view.cjs` renders actual recorded HTTP diagnostics with the existing
Playwright package; it does not provide document search or a production UI:

```sh
node paperless-ngx/prototype/tests/e2e/search_view.cjs \
  /tmp/lab08-search-http/search-http.json /tmp/lab08-search-view
docker compose -p sd6-lab08-search -f paperless-ngx/prototype/compose.search.lab.yaml \
  stop search-engine
```

Set `LAB8_PLAYWRIGHT_MODULE` if using an already cached package outside normal
module resolution. No container image build, operational lifecycle command,
volume deletion or network deletion is required. The stopped test container and
its isolated project network are retained. New Search evidence is published
separately in `labs/images/lab08/search/`; previous reports remain unchanged.
