# OCR Service unavailable — separate engineering review

**Date:** 2026-11-23. **State:** source review and isolated characterizations VERIFIED;
generic-client-error requirement PARTIAL / NOT MET on the task API path. Production
changes PROPOSED ONLY. AI assistance: Codex; designated human/security review pending.
This document and its evidence are deliberately excluded from Lab 8 Markdown/PDF.

## Current behavior

- [CODE] Django selects remote admissions; the C# ACL coordinates events; OCR Service
  consumes them asynchronously. `G5HttpClient.check_available` probes **ACL
  `/health/live`**, not OCR Service readiness. ACL `/health/ready` also returns a
  constant ready result. An alive ACL cannot prove the OCR worker is consuming.
  `src/documents/ocr_g5_connector.py:634`;
  `PaperlessAcl/src/PaperlessAcl.Service/Endpoints/OcrEndpoints.cs:24`.
- [CODE] If ACL availability fails before registration, only network/timeout and
  502/503/504 availability failures become `RemoteUnavailableBeforeAdmission`.
  Certificate/trust and authorization failures do not qualify. I7 releases its
  mutation snapshot before selecting the original path; I8 rechecks registration
  under its guard. Concurrent registration blocks local selection.
  `src/documents/ocr_g5_connector.py:634`;
  `src/documents/ocr_reprocess_connector.py:291`;
  `src/documents/ocr_intake.py:578`.
- [CODE] When the ACL/broker accepts publication while OCR Service is stopped or
  unreachable, there is no synchronous OCR HTTP call to fail immediately. Published
  work can remain pending in the broker. A broker publish timeout becomes
  `unknown/PUBLICATION_UNKNOWN`, not a proof of nonpublication. Django persists
  reservation/send/outcome evidence, limits sends/deadlines and retains uncertain
  attempts. I7 polls within its configured wait budget and changes waiting work to
  `outcome_unknown` when it expires. I8 has durable pending-continuation checkpoints,
  receipt bindings and interruption/recovery guards. This is retained asynchronous
  work, not immediate success or an unconditional automatic legacy fallback.
  `PaperlessAcl/src/PaperlessAcl.Ocr/Infrastructure/G5/G5Connector.cs:77`;
  `src/documents/ocr_g5_connector.py:464`;
  `src/documents/ocr_reprocess_connector.py:464`;
  `src/documents/ocr_intake_pending.py:33`;
  `src/documents/ocr_intake_recovery.py:239`.
- [CODE] The current I7 completion loop makes at most `maximum_sends` dispatch calls
  and then polls for the retained receipt. It does not implement exponential
  backoff for those dispatch calls. ACL broker operations have explicit operation
  timeouts, `ConnectRetry=0` and fail-fast backlog. OCR's worker loops retain
  retryable broker/storage failures; its outbox retries bounded publication with
  configured backoff and leaves pending data durable. Permanent rejection pauses
  publication for explicit recovery. Lease/idempotency/outbox mechanisms do not
  establish unlimited availability or exactly-once engine execution.
  `src/documents/ocr_reprocess_connector.py:464`;
  `PaperlessAcl/src/PaperlessAcl.Service/G5StreamsTransport.cs:34`;
  `../ocr-service/src/OcrService.Infrastructure/Messaging/G5RequestWorker.cs:79`;
  `../ocr-service/src/OcrService.Infrastructure/Messaging/OcrOutboxPublisher.cs:24`.
- [CODE] An `AdmissionCircuit` implementation exists in
  `src/documents/ocr_publication.py:172`. It is used by the historical publication
  coordinator in that module. The inspected current G5 connector, intake and
  reprocess paths do not call it. **An active OCR-Service-health circuit breaker
  is NOT VERIFIED for the current G5/I8 path.** Do not count the historical class
  as runtime protection or introduce another breaker without a separate scope.

## Durability and fallback judgment

Automatic legacy execution is safe only with conclusive pre-registration/
pre-admission proof and no conflicting retained work. It is unsafe after uncertain
publication, a send reservation, a durable remote receipt or an unresolved prior
effect. Turning off the public selector does not make those states disappear.
Keep G1, authenticated G5, artifacts and recovery available for admitted work.
The existing post-reservation gate deliberately refuses local selection even
after a definitive connector rejection; I8's bounded rejection completion is not
permission to replay original work through legacy. [CODE:
`src/documents/ocr_backend.py:14`, `:94`;
`src/documents/tests/test_ocr_backend.py:395`, `:581`;
`src/documents/ocr_intake.py:954`.]

No production fallback change is proposed. A dependency-health probe would be
advisory and cannot replace G5/I8 proof or authorize legacy replay after an
uncertain race.

## Client errors and diagnostic information

- [CODE / TEST] Django's connector retains only bounded allowlisted HTTP error
  codes. It logs safe operation/status/code plus sanitized request/correlation IDs,
  not response bodies, JWTs or the secret. Existing HTTP-scrubbing cases pass in
  the isolated review selection. `src/documents/ocr_g5_connector.py:683`;
  `src/documents/tests/test_ocr_g5_connector.py:352`.
- [CODE] OCR readiness returns health text only. Optional protected diagnostics
  map known storage unavailability to 503 without connection detail, suppress JWT
  error details and do not save bearer tokens. Worker/outbox logs use structured
  categories and request/event identity. This does not prove that every framework
  log, deployment configuration or unforeseen exception is scrubbed.
  `../ocr-service/src/OcrService.Infrastructure/Diagnostics/ReadinessChecks.cs:14`;
  `../ocr-service/src/OcrService.Api/DiagnosticEndpoints.cs:56`, `:87`;
  `../ocr-service/src/OcrService.Infrastructure/Messaging/OcrOutboxPublisher.cs:34`.
- [CODE / TEST — confirmed gap] The actual Django failure signal stores
  `str(exception)` and up to 5,000 traceback characters in `PaperlessTask.result_data`.
  The v10 serializer exposes that field; v9 reconstructs its result from the raw
  error message. The authenticated task endpoint and Angular task details expose
  these fields to permitted task readers. A synthetic test invokes the real
  signal, then `GET /api/tasks/{id}/` through DRF, and receives both synthetic
  internal-message and stack markers. This proves an information-exposure path,
  **not a real secret leak or anonymous-access incident**.
  `src/documents/signals/handlers.py:1295`;
  `src/documents/serialisers.py:2617`, `:2715`;
  `src/documents/views.py:4450`;
  `src-ui/src/app/components/admin/tasks/tasks.component.html:264`.
- [CODE] Internal legacy task paths also use `logger.exception` and interpolate
  exception text; filenames/internal paths can enter authorized diagnostics.
  Their actual sensitive content, log routing and retention are NOT VERIFIED:
  operational logs/documents/secrets were not read. Existing safe G5 logs are
  valuable and must remain. Do not replace diagnostics with silent failures.
  `src/documents/tasks.py:278`, `:496`;
  `src/documents/consumer.py:586`.
- [CODE] Active I7/I8 endpoints already map bounded operation expiry to a safe
  `504/CONNECTOR_OPERATION_TIMEOUT`, validate correlation and log structured
  stage/status/category/identity. Materialization logs sizes and hashes, not OCR
  text. These protections must be reused.
  `PaperlessAcl/src/PaperlessAcl.Service/Endpoints/G5ReprocessEndpoints.cs:35`,
  `:99`.
- [CODE / NOT VERIFIED] ACL G5 endpoints do not define an explicit catch/map for
  every receive/materialization transport exception; its Program has no explicit
  global generic-error boundary. Known publish failures already return safe typed
  results. Actual unexpected 500 body/log behavior across Development/Production
  hosts was not exercised here. A known machine category such as
  `I7_OUTCOME_UNKNOWN` is useful internally but is not an understandable user
  explanation. `PaperlessAcl/src/PaperlessAcl.Service/Program.cs:1`;
  `PaperlessAcl/src/PaperlessAcl.Service/Endpoints/G5Endpoints.cs:14`;
  `PaperlessAcl/src/PaperlessAcl.Ocr/Infrastructure/G5/G5Connector.cs:88`.

## Executed isolated evidence

The final `run.py --review` selection passed **27 cases / 0 failures / 0 skips**:
existing pre-registration availability classification; I7/I8 safe fallback;
trust rejection; concurrent-registration conflict; admitted-work retention;
post-reservation refusal; bounded HTTP diagnostic scrubbing; and the new actual
task-API exposure proof. All run with temporary SQLite/media, existing fixtures
and controlled errors. No operational OCR outage, broker mutation, durable-state
cleanup or document submission was performed.

[Sanitized summary](engineering-evidence/summary.json) and
[exposure finding](engineering-evidence/exposure.json). Raw outputs remain outside
repositories at `/tmp/sd6-lab08-activity2-zw64qhqw/engineering-02/`.
The initial 26-case review run remains distinct; the final selection adds the
API exposure proof. A passing exposure characterization means the defect was
reproduced; the desired non-disclosure requirement remains **NOT MET** on that path.

Reproduce using the existing development Python environment:

```sh
python3 -B paperless-ngx/prototype/toggles/run.py \
  --review --output /tmp/lab08-engineering-review
```

## Minimal proposed production patch plan — NOT APPLIED

1. **Sanitize the public task projection first.** In
   `paperless-ngx/src/documents/serialisers.py`, project OCR task failures through
   one bounded allowlist shared by `TaskSerializerV10` and V9 `get_result`.
   Return an understandable generic message (for example, “OCR is temporarily
   unavailable. Your request has been retained for recovery.”), a stable category
   and safe task/request/correlation identity **only when that retained state is
   actually established**. Do not label an unadmitted/trust/invalid-input failure
   as retained. Remove traceback/raw exception strings from client output for the
   approved task scope; preserve status and useful non-sensitive success data.
   Legacy protection means this serializer change requires explicit bounded owner
   authorization; a user-facing security correction is not incidental Lab work.
2. **Retain diagnostics internally.** Inspect the existing logger configuration
   before changing `paperless-ngx/src/documents/signals/handlers.py` failure handling.
   If necessary, add an OCR-scoped structured internal failure record with safe
   category and identities, then sanitize interpolated external exception content.
   Keep stack context in authorized diagnostics subject to secret/path filtering;
   do not publish it in `result_data` projections. No new table or duplicate durable
   receipt store is needed. Public-projection filtering must also protect existing
   historical rows; changing only future persistence is insufficient.
3. **Bound unexpected ACL transport responses.** In
   `paperless-ngx/PaperlessAcl/src/PaperlessAcl.Service/Program.cs` and the active
   G5 endpoint files under `Endpoints/` (`G5Endpoints.cs`,
   `G5ReprocessEndpoints.cs`, which also maps intake), reuse a single narrow
   exception-to-safe-response boundary for known dependency failures and a generic
   unexpected-error response. Keep structured internal category/operation plus
   safe correlation IDs; never echo `Exception.Message` or stack traces. Do not
   convert uncertain publication into `rejected` or a fallback authorization.
   Preserve the current dispatch contract/status semantics; first characterize
   actual Production response bodies before selecting the exact minimal edit.
4. **Regression acceptance for that separate task.** In authorized production test
   locations, convert the synthetic exposure proof into non-disclosure assertions
   for V9/V10/Angular task rendering, and cover known/unknown failure categories,
   archived failures, diagnostic log usefulness, no secrets, correlation and
   unchanged retained receipt/generation/send counts. Add ACL receive/publish
   failure HTTP assertions and service-down integration tests in an explicitly
   disposable distributed lane. Required review: Reinforced and Critical for
   sensitive-data handling; full CI/QA and owner acceptance remain separate.

No OCR algorithm, retry budget, public selection default, database schema,
idempotency policy, receipt ACK ordering or automatic legacy fallback needs to
change to address the confirmed public-projection gap. No OCR Service production
file change is currently justified by this review; unexpected-host-error coverage
there remains a separate verification item.

**Production source and existing production tests were not modified.** No proposed
patch was applied. No operational deployment/container/environment/durable job
state was changed. The next step is human review and explicit authorization for
the bounded public-error/diagnostic correction; this review grants none.
