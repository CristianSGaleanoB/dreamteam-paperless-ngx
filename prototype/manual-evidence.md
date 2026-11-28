# Lab 8 — Manual evidence continuation

Status: original 13 harness regressions, five additional regressions and positive
verification passed manually. The five added cases also passed a focused source
recheck (0.040 s); negative upload retains FAIL and corrected live verification is
blocked. Search's seven-PASS screenshot already exists as `image-4.png`.
AI assistance: Codex. No application code, contracts, authentication rules,
container lifecycle, broker delivery or recovery state was changed.

Run one numbered step at a time and return its actual output before continuing.
All commands run from `/home/university/Documents/kikiki`. Screenshots belong in
`repository-docu/analysis-artifacts/labs/images/lab08/activity1/`.
Do not display the external credentials file or copy its directory into the report.

Current execution prerequisites: `sd6-ocr-local` remains stopped. Both original
fixtures were recovered read-only from their retained request artifact directories
into `/tmp/lab08-recovered-fixtures-7ggty_8x/`; their SHA-256 values match the
original evidence exactly. The original credentials JSON remains unavailable.
The recovery record is `repository-docu/analysis-artifacts/labs/images/lab08/activity1/recovery-inspection.json`.
No normal application startup is authorized: Django's `/init` runs initialization,
migrations, Celery, scheduler and consumer services, while the stored OCR controls
are enabled. Nine named volumes and nine networks exist, including mounts from the
previous SD6-project workspace; all inspected bind sources exist and all three
PostgreSQL volumes contain an initialized version-18 marker.

The prepared `/tmp/lab08-ocr-readonly-start.py` is a reviewable proposal, not an
executed command. Without `--start` it prints a plan only. After explicit owner
approval, `--start` would start only django-db, ocr-db and g5-broker, then a temporary
`lab08-ocr-readonly` HTTP container on loopback 18085 using the retained Django image.
It bypasses `/init`, mounts inherited data read-only, sets PostgreSQL sessions to
read-only, and uses local-memory caches/channels and temporary logs. Credentials
are reused in memory without printing values or rewriting existing files. The
original Django/ACL/OCR processors remain stopped. Runtime behavior of this proposal
is NOT VERIFIED; syntax only was checked. Database/broker startup itself can perform
normal storage recovery. This is retained-task verification, not a fresh OCR run.

Supply an external JSON containing an existing authorized account's `token` or
`username`/`password`; provide its path only, never its contents in chat. No new
account, password reset or token issuance is part of this recovery. Preserve all
existing PASS/FAIL records. Existing legacy Angular results are four PASS;
`image-5.png` is a terminal summary, not a document-interface screenshot.

## Inspection checklist

| Item                              | Evidence/state                                                                                                                                                          | Remaining work                                                                                                                      | Report section    |
| --------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------- | ----------------- |
| Contracts                         | Existing recorded OCR 34, ACL 11, Django 10, Search 79 PASS                                                                                                             | Retain counts and original timing boundary; no rerun needed merely for this correction                                              | 2.1               |
| Original OCR positive             | Original runner FAIL; later verification-only PASS, exit 0, 11.4846 s; screenshot inspected                                                                             | Keep both records; do not repeat upload                                                                                             | 2.2, 3, 4         |
| OCR collector                     | Exact failure: SERVICE_LOCAL_METADATA_UNAVAILABLE; PostgreSQL peer authentication rejected original OS identity                                                         | Corrected to existing OS postgres → role ocr_admin mapping; read-only collection succeeds                                           | 2.2, 4            |
| Distributed OCR state             | Django success/applied/complete; document 594; service completed/published; event matches receipt; zero pending tested deliveries; HTTP markers/original integrity PASS | Positive verification complete; preserve original upload identity                                                                   | 2.2               |
| OCR negative                      | Existing upload FAIL at EXPECTED_INPUT_CONTENT_DIAGNOSTIC; durable rejection invariants passed                                                                          | API v10 stores exact diagnostic in result_data.error_message, while old runner read result; re-verify same task read-only           | 2.2               |
| Harness changes                   | Original 13 regressions PASS; five additional cases PASS in a separate run and focused recheck                                                                          | No new unique coverage or live E2E result follows; no repeat needed without source changes                                          | 4                 |
| Search contracts                  | 79 recorded contract cases PASS                                                                                                                                         | These validate draft specifications, not live document search                                                                       | 2.1, 2.3          |
| Search HTTP                       | Seven recorded PASS; real Elasticsearch 8.19.0; dependency 503; routes 404                                                                                              | Reuse image-4.png; step 4 is optional saved-evidence rendering, not a live rerun                                                    | 2.3, 3            |
| Search indexing/query/suggestions | NOT IMPLEMENTED                                                                                                                                                         | Separate bounded implementation and unresolved contract/integration decisions                                                       | 2.3, 5            |
| Search Django/ACL/UI              | ACL stub returns empty success; no extracted query path                                                                                                                 | Implement approved delegation and final authorization; existing Angular API can be retained if compatible                           | 2.3, 2.4          |
| Legacy browser                    | Four recorded PASS against disposable Django/Angular/legacy index                                                                                                       | No retained Activity #1 visualization screenshot has yet been matched to that run; a new capture must preserve this legacy boundary | 2.4               |
| Observability                     | Real upload admission 1.6055 s; persisted task duration 24.803004 s; failed runner 37.1387 s                                                                            | Keep these distinct; verification-only duration is not new-upload latency                                                           | 3, Activity #2 §5 |
| Flags/rollback                    | Existing Activity #2 isolated checks and captures                                                                                                                       | Preserve them; no live rollback is established by the collector repair                                                              | Activity #2       |
| Rubric                            | No separate official Lab 8 assignment/rubric found in the reviewed documentation                                                                                        | Use the owner's requested scenarios as the checklist; official rubric compliance remains NOT VERIFIED                               | Submission review |

The original task is `bcd65740-77f3-40b5-a8ee-86908c6081c8`, request
`e8a3b499-db3a-4a4a-aeb9-28cc47839c80`, correlation
`bda5be25-d134-4812-be06-67eab78e8c31`, document `594`.
The original failed run is preserved separately from the successful read-only
observation and later completed positive verification. The positive screenshot and
JSON agree on `PASS=1 FAIL=0 EXIT=0`; no positive resubmission occurred.

## 1. Offline harness regression

Prerequisite: Python 3 standard library. No Docker, HTTP, database or credentials
are used. The synthetic mock credentials exist only in temporary test fixtures.

```sh
cd /home/university/Documents/kikiki
python3 -B -m unittest discover -s paperless-ngx/prototype/tests/contract -p test_runner.py -v
```

The original 13-case selection passed manually (`OK`, exit 0; screenshot retained).
The five added cases passed separately, including the focused 0.040 s follow-up.
Do not repeat those completed checks to collect another screenshot. The command
above is full-suite reproduction only: expected success is `Ran 18 tests` and
`OK`, exit 0, but no fresh combined 18-case execution is claimed. Step 3 reuses the
completed regression evidence and does not repeat the suite. If harness code
changes, rerun only affected checks before using it for new verification.
Any failure blocks using the changed runner as passing evidence. Capture the final test names and summary
after the command finishes, before scrolling or closing the terminal.

- Original screenshot: `ocr-harness-regression-pass.png` (13 actual passes; preserve it).
- New screenshot, if separately captured: `ocr-harness-v10-regression-pass.png`, only if all 18 pass.
- Section: Activity #1 §4.
- Caption: _Offline harness regressions verify read-only observation, existing-task verification, integrity failures and isolated negative-scenario selection._

## 2. Positive OCR — verify the existing upload

COMPLETED manually: one PASS, zero FAIL, exit 0; verification 11.4846 s. Both the
JSON and screenshot are retained. The command below is historical reproduction;
do not rerun or overwrite its evidence during negative diagnosis.

Prerequisites: step 1 passes; the authorized `sd6-ocr-local` services remain
available; Docker read/exec access; the existing fixture and private credentials
file remain at the paths below. The account must retain read access to task and
document 594. This command issues authenticated GET requests and owner-local
read-only metadata queries. It never uploads, ACKs, replays or deletes anything.
The original fixture must remain unchanged.

```sh
cd /home/university/Documents/kikiki
python3 -B - <<'PY'
import json, shutil, subprocess, sys, tempfile
from pathlib import Path
target = Path('repository-docu/analysis-artifacts/labs/images/lab08/activity1/ocr-positive-verification.json')
if target.exists():
    raise SystemExit('Evidence already exists; inspect it instead of replacing it.')
output = Path(tempfile.mkdtemp(prefix='lab08-ocr-positive-', dir='/tmp'))
command = [sys.executable, '-B', 'paperless-ngx/prototype/tests/e2e/ocr_http.py',
           '--base-url', 'http://127.0.0.1:18000', '--scenario', 'positive',
           '--verify-task-id', 'bcd65740-77f3-40b5-a8ee-86908c6081c8',
           '--fixture', '/tmp/lab08-e2e-evidence/fixtures/ocr-positive.pdf',
           '--credentials-file', '/tmp/lab08-e2e-evidence/ocr-credentials.json',
           '--output', str(output), '--execute', '--confirm-disposable-environment']
run = subprocess.run(command, capture_output=True, text=True)
source = output / 'ocr-http.json'
if not source.is_file():
    raise SystemExit('FAIL: runner did not produce a result; no upload was requested. Exit=' + str(run.returncode))
data = json.loads(source.read_text())
shutil.copy2(source, target)
rows = data['records']
passed = run.returncode == 0 and len(rows) == 1 and rows[0].get('result') == 'passed'
row = rows[0] if rows else {}
evidence = row.get('distributed_evidence', {})
print('OCR POSITIVE — EXISTING UPLOAD VERIFICATION; NO NEW UPLOAD')
print('Task:', row.get('task_id'))
print('Request:', evidence.get('request_id'))
print('Correlation:', evidence.get('correlation_id'))
print('Intake / mutation / canonical:', evidence.get('state'), evidence.get('mutation_state'), evidence.get('canonical_id'))
print('Service / published:', (evidence.get('service') or {}).get('state'), bool((evidence.get('service') or {}).get('published_at')))
print('Tested pending deliveries:', evidence.get('broker', {}).get('pending_test_deliveries'))
print('Content markers + downloaded original integrity:', 'PASS' if passed else 'NOT VERIFIED')
print('Verification seconds (not upload E2E latency):', row.get('verification_seconds'))
print('Safe diagnostic:', row.get('safe_code', row.get('error_category', 'none')))
print('PASS=' + str(int(passed)), 'FAIL=' + str(int(not passed)), 'EXIT=' + str(run.returncode))
print('Evidence:', target)
raise SystemExit(0 if passed else 1)
PY
```

Success requires the unchanged original positive assertions: task success,
intake applied, complete mutation, completed/published service job, exactly one
received receipt, matching outcome ID, zero pending tested deliveries, both
`SD6 LAB EIGHT` and `12345` in authenticated API content, and identical SHA-256 of
the downloaded original and original fixture. A partial collector result is not PASS.

Expected final summary: `PASS=1 FAIL=0 EXIT=0`, canonical 594, service completed,
published True and zero pending deliveries. Capture the whole concise summary
after the command exits. If it fails, return the safe diagnostic; do not upload again.

- Screenshot: `ocr-positive-e2e-pass.png`, only on PASS; otherwise `ocr-positive-verification-fail.png`.
- Section: Activity #1 §2.2.
- Caption: _Verification of the original synthetic OCR upload confirms distributed completion, canonical content and original-file integrity without resubmission._

## 3. Negative OCR — verify the existing rejected task, without upload

The original upload task is `df2fb788-3432-48dc-afa0-7e8cd4c7ae5e`, request
`f8f31de7-502c-4de1-9b63-45a2ab3a3c3a`. Its original FAIL is preserved in
`ocr-negative-execution.json`: quarantine, one send, no job/receipt/canonical
binding; the final diagnostic assertion failed after 10.3825 s.

Read-only HTTP diagnosis confirms API v10 has no `result` field and does expose
`OCR_PUBLICATION_REJECTED:INPUT_CONTENT` in `result_data.error_message`. Only the
matched safe code, field names and message hash were saved in
`ocr-negative-diagnostic.json`; the raw error/traceback was not published.

Prerequisites: explicit owner approval of the prepared diagnostic startup, an
available diagnostic HTTP host, existing authorized account, recovered fixture,
Python 3 and Docker read/exec access for owner-local metadata. Do not run this
command before startup is approved. It reuses the completed offline regression
evidence and verifies the existing negative task using authenticated GETs and
read-only metadata queries. It preserves
all original rejection assertions, adds fixture/intake SHA-256 binding and never
uploads, retries processing, ACKs, deletes or changes task state. Do not run the
old negative-upload command again.

The existing runner still requires its historical
`--confirm-disposable-environment` gate in verification-only mode. The retained
databases are not disposable: this flag does not authorize cleanup, upload or
state changes. The selected `--verify-task-id`, read-only mounts and PostgreSQL
sessions constrain this proposed execution to observation.

```sh
cd /home/university/Documents/kikiki
read -r -p "Path to the existing private credentials JSON: " LAB8_CREDENTIALS_FILE
export LAB8_CREDENTIALS_FILE
python3 -B - <<'PY'
import hashlib, json, os, shutil, subprocess, sys, tempfile
from pathlib import Path
root = Path('repository-docu/analysis-artifacts/labs/images/lab08/activity1')
target = root / 'ocr-negative-verification.json'
if target.exists():
    raise SystemExit('Verification already exists; preserve and inspect it rather than rerunning.')
fixture = Path('/tmp/lab08-recovered-fixtures-7ggty_8x/ocr-truncated.pdf')
credentials = Path(os.environ['LAB8_CREDENTIALS_FILE'])
if not fixture.is_file() or not credentials.is_file():
    raise SystemExit('BLOCKED: recovered fixture or existing credentials file unavailable.')
if hashlib.sha256(fixture.read_bytes()).hexdigest() != 'a5734e22831ef98694586e9a7380a3257723ea356667c6ad6df34a1d2df9ff64':
    raise SystemExit('BLOCKED: original fixture identity changed.')
output = Path(tempfile.mkdtemp(prefix='lab08-negative-verification-', dir='/tmp'))
command = [sys.executable, '-B', 'paperless-ngx/prototype/tests/e2e/ocr_http.py',
           '--base-url', 'http://127.0.0.1:18085', '--scenario', 'negative',
           '--django-container', 'lab08-ocr-readonly',
           '--verify-task-id', 'df2fb788-3432-48dc-afa0-7e8cd4c7ae5e',
           '--negative-fixture', str(fixture),
           '--credentials-file', str(credentials),
           '--output', str(output), '--execute', '--confirm-disposable-environment']
run = subprocess.run(command, capture_output=True, text=True)
source = output / 'ocr-http.json'
if not source.is_file():
    raise SystemExit('FAIL: no verification record. No upload was requested. Exit=' + str(run.returncode))
data = json.loads(source.read_text())
shutil.copy2(source, target)
rows = data['records']
row = rows[0] if rows else {}
evidence = row.get('distributed_evidence', {})
passed = run.returncode == 0 and len(rows) == 1 and row.get('result') == 'passed'
passed = passed and all(item['method'] == 'GET' for item in data['http'])
print('OCR NEGATIVE — EXISTING TASK VERIFICATION; NO NEW UPLOAD')
print('Task:', row.get('task_id'))
print('Request:', evidence.get('request_id'))
print('Diagnostic source:', row.get('diagnostic_source'))
print('Safe diagnostic:', row.get('safe_code', row.get('error_category', 'none')))
print('Intake / send count:', evidence.get('state'), evidence.get('send_count'))
print('Canonical / service job / receipts:', evidence.get('canonical_id'), evidence.get('service'), len(evidence.get('receipts', [])))
print('Original fixture binding:', 'PASS' if passed else 'NOT VERIFIED')
print('Verification seconds (not upload latency):', row.get('verification_seconds'))
print('PASS=' + str(int(passed)), 'FAIL=' + str(int(not passed)), 'EXIT=' + str(run.returncode))
print('Evidence:', target)
raise SystemExit(0 if passed else 1)
PY
```

Expected success: `PASS=1 FAIL=0 EXIT=0`;
source `result_data.error_message`; safe diagnostic
`OCR_PUBLICATION_REJECTED:INPUT_CONTENT`; quarantined/1; canonical None, service
None, receipts 0. A missing or different diagnostic must still FAIL, even when
all absence-of-effects checks pass. No diagnostic is accepted from a traceback.

Take the screenshot once the concise summary finishes and the terminal returns.
If it fails, return the actual safe diagnostic; retain the evidence and task.
Do not change the old failed JSON or claim this verification as new-upload latency.
Completed regression evidence stays separate; return the new verification summary
rather than authentication data.

- Screenshot: `ocr-negative-verification-pass.png`, only after the corrected verification passes; otherwise `ocr-negative-verification-fail.png`.
- Section: Activity #1 §2.2.
- Caption: _Read-only verification of the original malformed-PDF task confirms the exact input-content rejection, fixture identity and absence of service or canonical effects._

## 4. Search — summarize the actual retained HTTP execution

Prerequisite: the preserved sanitized `search-http-continuation.json` exists.
No live host, engine startup, API build, index operation or secret is needed.
This checks saved evidence, not the current health of a stopped laboratory engine.

```sh
cd /home/university/Documents/kikiki
python3 -B - <<'PY'
import json
from pathlib import Path
path = Path('repository-docu/analysis-artifacts/labs/images/lab08/activity1/search-http-continuation.json')
data = json.loads(path.read_text())
rows = data['records']
http = [r for r in rows if r.get('type') == 'HTTP integration']
expected = [('search-http-health', 200), ('search-http-liveness', 200),
            ('search-http-real-engine-readiness', 200), ('search-http-dependency-unavailable', 503),
            ('search-http-liveness-during-engine-failure', 200),
            ('search-http-query-route-not-implemented', 404),
            ('search-http-suggestions-route-not-implemented', 404)]
ok = len(http) == 7 and [(r['test'], r['http_status']) for r in http] == expected
ok = ok and all(r['result'] == 'passed' for r in http)
ok = ok and data['engine'] == {'cluster_name': 'lab08-search', 'version': '8.19.0'}
ok = ok and data['operational_unchanged'] and data['index_writes'] == 0
e2e = [r for r in rows if r.get('type') == 'document E2E']
ok = ok and len(e2e) == 1 and e2e[0]['result'] == 'skipped'
print('SEARCH HTTP — RECORDED EXECUTION; NOT A NEW LIVE RUN')
print('Recorded:', data['timestamp'], '| Elasticsearch', data['engine']['version'])
for row in http:
    print(row['result'].upper(), row['method'], row['path'], 'HTTP', row['http_status'], str(row['response_seconds']) + ' s')
print('Operational identities unchanged:', data['operational_unchanged'], '| Index writes:', data['index_writes'])
print('HTTP PASS=7 FAIL=0' if ok else 'FAIL: saved execution does not match the required assertions')
print('Document indexing/query/UI E2E: SKIP — NOT IMPLEMENTED')
print('404 establishes route absence; no search results or indexing are verified.')
raise SystemExit(0 if ok else 1)
PY
```

Expected success: seven HTTP passes, including the expected 503 and two 404s;
document E2E remains SKIP. Capture all lines after exit.

- Screenshot: `search-http-integration-pass.png`, only if the saved-evidence checks pass.
- Section: Activity #1 §2.3.
- Caption: _Recorded Search HTTP integration results verify Elasticsearch readiness, dependency failure and absent query routes; document-search E2E remains unimplemented._

A fresh live rerun reuses `tests/e2e/search_http.py` and
`compose.search.lab.yaml`; it requires separate confirmation to start the owned
laboratory engine and available loopback ports 19920, 19882, 19883 and 19921.
Do not start, recreate or stop any operational service for a screenshot. The
existing seven successful checks already supply real execution evidence.

## Search implementation boundary and minimal proposed plan

`search-service/src/SearchService.Api/Program.cs` maps only health routes and
controllers; no document controllers exist. Infrastructure provides engine
transport/identity/readiness, while Application/Domain contain no document-search
use cases. `PaperlessAcl.Search/SearchAclStub.cs` returns an empty successful
result and accepts index requests without indexing. Draft schemas are not running
endpoints. Existing Angular tests call Django's legacy search/index route.

No valid command can currently produce `search-index-query-e2e-pass.png` or
`search-angular-visualization-pass.png`. Direct Elasticsearch writes/queries
would test the engine and bypass the missing Search Service integration.

The following bounded work is PROPOSED, not implemented by this continuation.
A minimal laboratory slice is feasible without completing all Search migration
stories. Only three approvals block that slice: use of the existing draft's TEXT
query/UPSERT subset for synthetic data, the isolated async transport, and the
test-only trust/selection configuration of Django → existing C# ACL → Search.
Recommended for review: a disposable Valkey stream alongside the existing laboratory
Elasticsearch, a default-off Search selector and the project's existing JWT mechanism
with separately approved laboratory identities/audiences. This does not approve any
new production scope, client grant, secret or broker policy.

Use two or three synthetic roots, a unique simple-text term and one initial UPSERT
per root (`revision=1` in this frozen fixture only). Retrieve the complete bounded
candidate set before Django's existing permission filter/count/pagination; reject
an unexpectedly incomplete candidate traversal rather than return a false count.
Global revision allocation, delete tombstones, durable publication/rebuild, advanced
query parity, autocomplete, similarity and multi-page production cursors are broader
migration work and do not block this frozen scenario. Inter-service trust, final
document authorization, async indexing and proof of the extracted path cannot be
deferred or replaced by mocks.

1. Approve only the existing draft projection/event and TEXT candidate-query subset
   needed by the frozen synthetic scenario, plus the isolated transport and test
   trust/selection configuration. Reuse the existing C# ACL host; a production
   deployment decision is unnecessary for this isolated demonstration. No suggestions,
   similarity or full legacy-search parity is included in this bounded Lab 8 plan.
2. Add the approved synthetic projection consumer/indexing and text-query use cases
   under `search-service/src/SearchService.Application/Indexing/` and `Search/`,
   implement adapters under `SearchService.Infrastructure/`, and map the candidate
   endpoint in the existing API. Reuse its engine transport and existing disposable
   Compose dependency. These are missing implementations, not disconnected routes.
3. Replace `paperless-ngx/PaperlessAcl/src/PaperlessAcl.Search/SearchAclStub.cs`
   with the approved mapping/client/publication behavior and register it in the
   existing `PaperlessAcl.Service` host. For this frozen scenario, the laboratory
   setup can export its actual Django fixture projection to the real C# publisher;
   automatic hooks for every production document change are unnecessary. Add only
   the reversible Django simple-text read delegation hook. Preserve final permissions, document
   hydration and authorized counts in Django. Reuse Angular's existing document
   service, list, Content tab and preview; do not add another frontend selector.
4. Extend `prototype/tests/e2e/` to assert synthetic document availability,
   asynchronous projection/index completion, Search Service candidate identity,
   Django-authorized content and actual Angular rendering. Include a private
   candidate excluded by Django so authorized output cannot be inferred from an
   unfiltered engine response. Retain service-side request/correlation evidence
   proving the extracted path was used. Only then replace the existing E2E SKIP.

Proposed file scope, to review before implementation:

| Existing area or proposed file                                                                                                            | Minimum purpose                                                                                                                                                                  |
| ----------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `search-service/src/SearchService.Application/Indexing/DocumentProjection.cs`, `Search/DocumentSearch.cs` (new)                           | Projection and TEXT candidate use cases only                                                                                                                                     |
| `search-service/src/SearchService.Infrastructure/SearchEngine/DocumentIndex.cs` (new)                                                     | Index/query through the existing `ISearchEngineTransport`; no second engine client                                                                                               |
| `search-service/src/SearchService.Infrastructure/Messaging/SearchProjectionWorker.cs` (new), its `.csproj` and `Directory.Packages.props` | Consume isolated UPSERT events; if Valkey is approved, a Search reference to the Redis package already used by OCR/ACL needs compatibility/license verification before addition  |
| `search-service/src/SearchService.Api/Controllers/SearchCandidatesController.cs` (new), `Program.cs`                                      | Real candidate endpoint and composition; no public unauthenticated document endpoint                                                                                             |
| `paperless-ngx/PaperlessAcl/src/PaperlessAcl.Search/SearchAclStub.cs`, `SearchModels.cs`, existing `PaperlessAcl.Service/Program.cs`      | Real query mapping/client and event publication; Django supplies the projection, never a cross-service database read                                                             |
| `paperless-ngx/src/documents/search_service_adapter.py` (new), `views.py::UnifiedSearchViewSet.list`, `paperless/settings/__init__.py`    | Minimal reversible delegation for simple text; retain existing final permission filtering and default legacy route                                                               |
| `paperless-ngx/prototype/tests/e2e/`, `compose.search.lab.yaml`                                                                           | Django fixture export, real C# publisher/API/browser assertions and isolated dependencies; update the existing query-route-absence assertion when that route becomes implemented |

No Angular production source change is needed for the proposed TEXT scenario:
`DocumentService.listFiltered` and `queryParamsFromFilterRules` already support
simple-text filters, while the existing list, Content tab and preview render Django
documents. The new browser test must use that real UI and API, not intercept results.

There is currently no executable document-Search E2E command: the endpoints and
their acceptance test do not exist. `search_http.py` verifies health and route
absence only; `browser.cjs` uses legacy search. Neither command closes this gap.
The exact full-path execution command must be added with the approved implementation,
not presented now as an already runnable test.

The missing index/query screenshot belongs in §2.3, with caption _An approved
synthetic projection update becomes queryable through Search Service with matching
document identity._ The missing extracted-Search UI screenshot belongs in §2.4,
with caption _Angular displays a Django-authorized document returned through the
extracted Search path and renders its stored content and preview._ Use these only
after the corresponding implementation and assertions pass.

## Documentation completion gate

- Preserve the original failed OCR artifact, later successful read-only observation
  and corrected HTTP verification as separate evidence with distinct timing scopes.
- Add image links only after the actual screenshots exist; no placeholder images or
  fabricated terminal output. Keep existing images and sprint-1 links intact.
- Update §§2.2, 3, 4 and 5 from the manual OCR JSON results; retain Search §2.3 limits
  until development and execution establish the missing capabilities.
- Keep §2.4's four legacy browser passes distinct from extracted Search. Add a genuine
  legacy capture only after matching it to its own run or executing a new authorized
  disposable browser run; never rename it as extracted Search visualization.
- Update Activity #2 latency wording only to the scope newly measured; this repair
  does not resolve live rollback, a shared UI/backend selector or Search consistency.
- Check every local image path, preserved external link and PASS against actual
  evidence. The current PDF predates this continuation and must be regenerated
  after manual evidence and report review. Full official-rubric acceptance and
  distributed Search completion remain open.
