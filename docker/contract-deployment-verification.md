# Reproducible OCR contract deployment

Date: 2026-11-27. AI assistance: Codex. Scope: the owner's explicit clean-clone
deployment correction. Reinforced human review and publication remain user-owned.

## Root cause and decision

The owner supplied remote-clone evidence showing that the webserver's bind source
`specs/ocr-migration-design/contracts` was absent. The private specifications tree
is intentionally excluded from delivery. Strict configuration validation correctly
stopped integration before building images. The ACL Dockerfile and source packager
had the same dependency, so removing only the bind would leave a second build failure.

Scenario C applies. Preserve Paperless contract ownership at **`contracts/ocr/`**,
outside specifications. Preserve all 25 JSON assets byte for byte, including test
vectors used by the independently pinned service distribution. Retain the
read-only `/opt/ocr-contracts` mount and `create_host_path: false`. The original
private catalog remains untouched as historical evidence; active consumers use the
public catalog. No schema, identifier, version, validator or service manifest changed.

Reusing the sibling service catalog as Paperless's only source would break independent
ownership and source tests. `PaperlessAcl/contracts/` is a different protocol, not
an interchangeable directory. No additional vendored service copy is introduced.

## Contract usage inventory

Source paths below are relative to the indicated repository. Line numbers can move;
the named classes/functions are the evidence anchors.

| Resource                                                                                              | Classification and evidence                                                                                                                                                                                                                                                                                         |
| ----------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `definitions.v1.schema.json`, `event-common.v1.schema.json`                                           | Required shared schema dependency closure. `PaperlessAcl/src/PaperlessAcl.Contracts/EventContracts.cs` enumerates every `*.schema.json`, registers `$id`, and resolves local `$ref`/JSON Pointers. Django's `src/documents/ocr_delivery.py:Catalog` does the same without network retrieval.                        |
| `document-received.v1.schema.json`, `ocr-completed.v1.schema.json`, `ocr-failed.v1.schema.json`       | Required frozen event validation. `EventContracts.ReadEvent` dispatches by event type; existing cross-language event/vector tests retain compatibility.                                                                                                                                                             |
| `g4.v1.schema.json`                                                                                   | Retained intake/identity compatibility registry; loaded by both dynamic schema registries and exercised by existing Python/.NET contract tests. Not obsolete merely because newer requests use G5.                                                                                                                  |
| `g5.v2.schema.json` through `g5.v6.schema.json`                                                       | Required current and retained request/outcome validation. `PaperlessAcl.Contracts/G5Contracts.cs` selects schema IDs by protocol revision. Current multiformat/cloud requests and old durable requests retain their versions.                                                                                       |
| `profiles/raster-pdf-force-eng.v1.json`, `raster-pdf-force-eng-ingest.v1.json`, `general-pdf.v1.json` | Required constructor reads/digests in `G5Contracts`; frozen compatibility lanes remain supported.                                                                                                                                                                                                                   |
| `profiles/general-document.v1.json`, `general-document.v2.json`, `general-document.v3.json`           | Required supported document/multiformat/cloud capability and digest declarations. `G5Contracts` reads these dynamically; `src/documents/ocr_general.py:input_media_types` reads the selected document/multiformat profile. Optional cloud registration is unchanged.                                                |
| `vectors/events.v1.json`, `identity.v1.json`, `jcs.v1.json`, `g5.v2.json` through `g5.v6.json`        | Compatibility-test resources, not processing input. Python `src/paperless/tests/ocr_contracts/`, `src/documents/tests/` and ACL tests read them. The OCR service's runtime `CanonicalCatalog.Verify` also integrity-checks the entire pinned catalog, including vectors; do not remove them from that distribution. |
| Former catalog `README.md`                                                                            | Private design documentation; not a runtime/build dependency. Not copied. Public `contracts/ocr/README.md` documents the delivery layout.                                                                                                                                                                           |
| `PaperlessAcl/contracts/`                                                                             | Separate connector schemas and historical camelCase prototype events/examples. Preserve them and their tests. They cannot replace the canonical snake-case catalog.                                                                                                                                                 |
| OCR `contracts/catalog/`                                                                              | Existing, independent A5 vendored copy. All 25 JSON files equal both the former and relocated canonical assets. Runtime integrity verification remains fail-closed.                                                                                                                                                 |
| OCR `contracts/runtime/`                                                                              | Eight validator source/project files included in the existing 33-entry distribution manifest. Unchanged; no imports from Django.                                                                                                                                                                                    |
| OCR `contracts/events/`                                                                               | Historical prototype event snapshot, tested separately by `OcrService.EventContract.Tests`; not interchangeable with canonical G5. Preserved.                                                                                                                                                                       |

Active consumers additionally include Django `ocr_intake.connector` and
`ocr_reprocess_connector.application_connector`, configured through
`PAPERLESS_OCR_BRIDGE_CATALOG`; the generated integration environment retains
`/opt/ocr-contracts`. `PaperlessAcl.Service/OcrConnectorServices.cs` validates the
configured `CatalogRoot` and composes validators. `PaperlessAcl/Dockerfile` copies
the public catalog to `/app/canonical-contracts`. Standalone legacy Paperless
does not select these remote consumers or require the mount.

```text
paperless-ngx/contracts/ocr/
  README.md                       public usage/ownership
  *.schema.json                   11 unchanged schemas
  profiles/*.json                  6 unchanged profiles
  vectors/*.json                   8 unchanged vector files
```

No executable JSON asset was classified obsolete. Only the former deployment
path is obsolete. Schema-reference closure is checked by the new regression.

## Focused deployment audit

The independent runtime compositions, inherited service definitions, Dockerfile
COPY/ADD inputs, Docker ignore allowlists, generated private-input templates,
source packager, runtime loaders and test resources were inspected as ordinary files.
The independent OCR build uses only its own source/contracts and generated measured
manifest. The optional ACL build deliberately uses the two documented sibling
repositories, including the existing `EventTrust.cs` compile link; it does not need
workspace-level coordination documents.

Confirmed additional occurrences of the same blocker were corrected in the ACL
Dockerfile/allowlist, source packager, retained OCR integration Compose file and
multiformat verification helper. The retained Compose `CatalogRoot` also incorrectly
added `/catalog` to the ACL image destination; it now matches the existing Dockerfile
and `control.validate` requirement, `/app/canonical-contracts`.

The old onboarding test created an empty ignored specifications directory, masking
the deployment defect. It now copies the actual public catalog. Standalone
onboarding tests continue to run with the sibling checkout absent.

Git ignore rules were **not inspected or changed**, as required by workspace rules.
The supplied `.gitignore:9:specs` diagnosis is owner-provided evidence. No assertion
of current tracking, branch, index or remote state is made.

## Diagnostics and failed-install recovery

`scripts/docker/deployment.py:config` still fails on any missing bind. Its diagnostic
now identifies service, host source and container target, and instructs restoring
the resource/provisioning the documented input before retrying. It does not dump
resolved environments or create empty directories.

`scripts/docker/integrate.py:main` intentionally writes `integration.json` and the
three generated environments before `dev.config()`. On the reported failure, that
valid binding and `connector/oauth-secret` survive. Retry first validates existing
integrity, rewrites deterministic templates, validates Compose and reuses the same
secret. No recovery implementation change was needed. The new test reproduces a
missing bind, installs the candidate source resource, retries, checks every private
file byte, and confirms tampering is still refused before refresh.

## Verification evidence

Raw local evidence is under `/tmp/sd6-contracts-repro/`; logs with generated
operational output are private and must not be published. The clean candidate
contains explicit ordinary deployment resources from the owner-identified remote
clone at `SD6-final-project`, plus the enumerated candidate edits. Neither `specs/`
tree, local `.env`, build output, repository metadata nor the full functional
workspace was copied. Baseline candidate input hashes matched ordinary functional
workspace files. This is **candidate-source verification**, not verification of an
unpublished remote revision or independent proof of tracking.

All 25 canonical JSON files equal their original and vendored versions. The
unchanged OCR manifest digest is
`7d3cf2770f8a5529e1d46ae9f006a27f9606ae9859907d85c805a93ac1a3e208`.
The Python parity test's stale 15-entry/old pin assertion was updated to the current
33-entry distribution, with the same strict reconstruction/digest assertion.

Final passing automated commands/results (logs retain earlier unsuccessful setup
attempts separately):

| Check                                                                                                                                    | Actual result                                                                                       |
| ---------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------- |
| `python3 -m unittest discover -s paperless-ngx/src/paperless/tests -p test_contract_deployment.py -v`                                    | 3 passed; the same 3 pass in the clean candidate                                                    |
| Saved original Compose/deployment inputs with the new regression cases                                                                   | RED: missing-bind retry fails and old diagnostic assertion fails                                    |
| `python3 -m unittest discover -s ocr-service/tools/testing -v`                                                                           | 94 passed, 1 opt-in container trust test skipped (95 discovered)                                    |
| `dotnet test paperless-ngx/PaperlessAcl/tests/PaperlessAcl.Tests/PaperlessAcl.Tests.csproj --no-build --no-restore`                      | 374 passed, 8 existing integration tests skipped; rerun after a regex timeout under concurrent load |
| `dotnet test ocr-service/tests/OcrService.EventContract.Tests/OcrService.EventContract.Tests.csproj --no-restore`                        | 986 passed                                                                                          |
| Python `test_ocr_contract_parity.py`, `PYTHONPATH=paperless-ngx/src`, synthetic test key, `--noconftest`                                 | 817 passed; strict current manifest reconstruction retained                                         |
| Django delivery/general/document/multiformat/intake/remote-reprocess selection, exported `PYTHONPATH=src`, `-n 0 -o addopts='' --no-cov` | 352 passed, 14 existing skips; child-process setup failure resolved by exporting source path        |
| Engine integration Azure offline CI selection (five existing fixture classes)                                                            | 91 passed; local fake endpoints only                                                                |
| `python3 -m unittest discover -s ocr-service/tests -p test_prepare_build_contexts.py -v`                                                 | 2 passed                                                                                            |
| Public `docker/prepare-build-contexts.py` against the clean candidate                                                                    | Passed without either specifications tree                                                           |
| Ruff check/format of all 7 changed Paperless Python files                                                                                | Passed; existing formatter/COM812 configuration advisory remains                                    |
| Scoped OCR Python fatal-error lint and changed-file AST checks                                                                           | Passed                                                                                              |

.NET commands explicitly disable SourceControlManager queries and SourceLink;
results are in `tests/*.trx`. This is not a full solution/coverage/CI campaign.
The older retained `test_local_multiformat_deployment.py` qualification suite was
also attempted: 13 passed, 4 could not resolve their required historical private
`.env` fixtures, and 1 retains a stale pre-refactor filename assertion. Its failures
were not suppressed or counted as passes; that separate historical fixture suite
was not rewritten in the initial deployment correction. They are resolved by the
final pre-publication gate below. Current independent onboarding and clean-source
E2E use generated private inputs instead.

## Clean-source runtime results

All four requested scenarios passed in the isolated candidate. No specifications
were copied into either repository. Runtime source/contracts/build definitions
(1,616 hashed paths) match the functional workspace candidate. The source assembly
explicitly includes public nested `.env.example` templates; real environment files
are excluded. The build-only packager intentionally omits those templates because
it produces image build inputs, not an onboarding checkout.

| Scenario                 | Observed evidence                                                                                                                                                                                                                                                                                                                                  |
| ------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Standalone Paperless     | Public setup/config/build; five runtime containers; HTTP UI and administrator token authentication; scanned synthetic legacy upload became document 1 with `SD6 CONTRACT SOURCE LEGACY VERIFIED`; actual PDF archive, PDF preview and thumbnail available                                                                                          |
| Standalone OCR           | Public setup/config/build exported the measured provider pin; migrations completed; eight runtime containers and readiness checks passed                                                                                                                                                                                                           |
| Integrated Paperless/OCR | Public integration/config/build passed; all seven bind sources exist inside candidate source or its generated state; six Paperless plus eight OCR runtime containers; TLS ACL readiness; remote General multiformat selection verified; authenticated scanned synthetic Local request became document 2 with `SD6 CONTRACT SOURCE REMOTE VERIFIED` |
| Restart/persistence      | Both projects stopped and restarted; UI/admin login, OCR and TLS ACL readiness restored; both document IDs/text and real artifacts preserved; every existing private-state file hash unchanged; the same completed job/confirmed publication/received receipt/applied intake and published outbox retained; no new specifications dependency       |

The remote request ID is `1121c63c-ec05-452b-bb68-9e061c158daf`, correlation ID
`bd711351-4d24-4788-bca3-2b6506c3a045`, upload task
`b62bf3fb-b9ad-46e0-ba2c-83d04a85c6e9`. Read-only verification of the isolated
service/monolith stores shows one completed Local job, confirmed request publication,
one received receipt, applied canonical intake for document 2, one published outbox
row and zero unpublished rows. This is processing/materialization evidence beyond
container readiness. No broker streams/groups were reset.

PDF archive/preview sizes were 25,294 bytes for document 1 and 25,037 bytes for
document 2; thumbnails were 1,620 and 1,804 bytes. Download/preview responses were
`application/pdf` with `%PDF-` content, and each document had a named archive.
These checks passed again after restart.

Build evidence is **mixed cache/fresh layers**, not fully uncached builds. OCR's
unchanged qualified engine layers were cached and the manifest exported into new
private state. Paperless/ACL builds included fresh candidate layers; the final
integrated build includes the final source/test files. No verification from a
newly published remote revision or fresh Docker installation is claimed.

Test-only Compose overlays bounded memory/CPU, reduced worker counts, set English
for the synthetic text, and bounded the Keycloak JVM heap for this shared host.
The public setup/config/build/integrate interfaces were exercised unchanged;
these capacity controls are not a new onboarding requirement. Unique projects
`ocr-contract-20261127` and `paperless-contract-20261127` used private state under
`/tmp/sd6-contracts-repro/`, UI port 18081 and IAM port 19543. They were stopped
at completion; their synthetic volumes/private state/artifacts are retained.
The original eight OCR containers and Dozzle retain all nine initial IDs, remain
running, started before verification and have zero restart counts. No original
workspace/runtime state was migrated, recreated or deleted.

Raw stage logs are `runtime-*.log`; durable/publication/artifact evidence is
`runtime.json`; original-container checks are `original-runtime-final.json`;
source hashes are `final-candidate-manifest.json`; immutable-resource checks are
`static.json`; ordinary-file deltas are `filesystem-diff-summary.json`.

## Remaining limits and review

- No confirmed blocker remains in the requested independent Docker onboarding or
  integrated Local OCR scenarios.
- Actual Git roots/branches/status, staged inclusion and post-publication remote
  clone verification remain user-owned and NOT VERIFIED. Publish/review all intended
  files below before claiming the GitLab delivery is corrected.
- No completely uncached build, fresh-host installation, full remote CI, all-format
  equivalence or real Azure execution was performed. The later quality gate runs
  the OCR solution and Paperless CI smoke selection with its coverage output. Optional Azure
  configuration/recovery has 91 passing offline integration cases and existing
  onboarding/policy tests; Azure submissions remain disabled.
- The historical five multiformat qualification failures are resolved below, with
  baseline evidence and stronger positive/tamper checks. No validation was disabled.
- Reinforced human review and applicable existing security/production acceptance
  remain separate. This report does not self-approve them.

## Final pre-publication quality gate

The owner authorized formatting/lint corrections, qualification-failure investigation
and publication readiness. The earlier clean-source Local E2E, standalone processing,
artifact persistence, integration retry and restart evidence remains valid. No OCR
business logic, C# source, event payload, schema/version, dependency lock, database
migration or active deployment configuration was changed by this gate.

### Exact historical failures and baseline classification

All five tests are in OCR Service:
`tests/OcrService.Engine.Integration.Tests/Fixtures/test_local_multiformat_deployment.py`,
class `DeploymentGuards`. The complete test method names follow.

| Test                                                                   | Recorded error                                                                                                                   | Cause and classification                                                                                                                                                                                                                       |
| ---------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `test_launcher_retains_project_and_existing_private_files`             | `AssertionError: 'compose.multiformat.local.yaml' not found in '.../docker/compose/compose.multiformat.yaml'`                    | Stale expectation from before the Docker filename refactor. Present before contract relocation; not an OCR functional regression. Now checks the actual overlay and all four exact input paths, including when checkout paths contain `/tmp/`. |
| `test_public_selector_does_not_require_ignored_historical_intake_flag` | `RuntimeError: Compose configuration failed; check required env-file/key names locally. Resolved private values are suppressed.` | Test called real Compose against missing machine-local environment fixtures before its assertion. Present before relocation. Synthetic fixtures now exercise the selector assertion.                                                           |
| `test_resolved_topology_rejects_incorrect_acl_catalog_directory`       | Same Compose configuration error                                                                                                 | Same missing-fixture cause, not evidence that catalog validation regressed. Its original rejection assertion is preserved.                                                                                                                     |
| `test_resolved_topology_rejects_legacy_profile`                        | Same Compose configuration error                                                                                                 | Same missing-fixture cause; its original profile rejection assertion is preserved.                                                                                                                                                             |
| `test_resolved_topology_rejects_public_converter_port`                 | Same Compose configuration error                                                                                                 | Same missing-fixture cause; its original internal-port rejection assertion is preserved.                                                                                                                                                       |

Baseline evidence is ordinary-source evidence, not a Git-authenticated revision.
The saved pre-relocation `control.py` and the candidate before gate fixes each reproduce
**18 tests: 13 pass, one failure, four errors**, with the exact names/errors above.
The original test file is byte-identical to the owner's pre-publication clone copy.
Reproduction redirects environment-file arguments only to deliberately absent synthetic
paths so no real environment files are opened. Logs and source hashes are retained in
`baseline-original-results.json` under the private evidence directory.

These Python qualification tests are not invoked by either current CI configuration:
OCR's normal pipeline tests `OcrService.sln`; its separate offline engine job selects
five named C# classes. Paperless's pipeline does not execute this OCR fixture file.
They therefore were not direct CI failures, but were legitimate portability defects
in the retained qualification harness and have been corrected without skips.

A new healthy synthetic-topology assertion exposed an additional **pre-existing retained
launcher defect**: `docker/multiformat/control.py` still required manifest digest
`c3895148dec53833a667e775e2c50708149539f38086c587182ca9bce0fa8a67`.
The saved pre-relocation validator also rejects the unchanged current 33-entry catalog
with `Contract distribution manifest differs from qualified source`, after its original
inputs are reconstructed synthetically. The production `CanonicalCatalog` and unchanged
manifest already require `7d3cf2770f8a5529e1d46ae9f006a27f9606ae9859907d85c805a93ac1a3e208`.
The retained validator now uses that same literal. No manifest was regenerated or
repinned; a new tampered-manifest test proves rejection remains strict. This defect
blocked the optional retained launcher, not standard generated-state onboarding or
worker processing, and was not introduced by relocation.

The qualification suite now has **20 passing tests**: all 18 original tests plus
healthy source-only topology and manifest-tamper regressions. It uses real Compose
resolution with only copied public definitions/catalogs and synthetic inputs, needs no
real keys, and starts no application containers. A standalone OCR source copy also
passes the same suite without a sibling Paperless checkout. Startup remains explicitly
unqualified when fixture certificates, images or measured provider inputs are absent.

### Formatting, lint and final checks

Both reported Docker README trailing blank lines are removed. The new verification
report and touched OCR Markdown/YAML/Python files are formatted. All 25 JSON assets
remain byte-identical to the former canonical catalog and the service distribution:
11 schemas, six profiles and eight vector files, plus the public README. Schema
reference/JSON-Pointer closure and cross-language vectors pass; all 33 distribution
manifest entries retain their existing hashes. No private-key/credential candidates
were found in the public assets. Active reviewed loaders, Dockerfiles/allowlists,
Compose definitions, packager and CI files have no ignored-specification dependency.

Native lint tools run on explicit publication paths, without changing rules or
validation: Ruff check/format (including the hook-pinned 0.16.5 for Paperless),
Prettier 3.9.6, Codespell 2.4.3, Hadolint 2.15.1, yamlfmt 0.21.0, and the pinned
text validators for EOF, whitespace, line endings, private keys, JSON, YAML and
Python docstrings. The first Prettier invocations used default ignore-file discovery;
subsequent checks explicitly use an empty ignore file. No Git commands ran.

Eighteen lint findings in the touched OCR files reproduce against saved pre-gate
sources. They are resolved by formatting/import cleanup, explicit existing
`check=False` subprocess behavior, per-iteration fixture bindings, equivalent
short-circuit/context-manager simplification and the executable bit on the
shebang-bearing retained launcher. No processing or security policy was redesigned.
The formatted retained Compose definition parses identically to its pre-gate model.

| Final check                                                                                            | Actual result                                                                                                                                                              |
| ------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| OCR pipeline solution, Release                                                                         | **1,340 passed, zero failures/skips** across discovered tests; the empty Domain test project discovers zero and contributes no coverage claim.                             |
| OCR contract/API jobs                                                                                  | **986 / 76 passed**, zero failures; subsets of the solution total, not additional unique tests.                                                                            |
| Offline Azure pipeline selection                                                                       | **91 passed**, zero failures/skips; synthetic endpoints only.                                                                                                              |
| ACL Release tests                                                                                      | **374 passed, eight existing external-infrastructure skips, zero failures**.                                                                                               |
| Paperless actual CI smoke selection with isolated SQLite/filesystem paths, one worker and coverage XML | **218 passed, two subtests passed, zero failures**.                                                                                                                        |
| Python contract parity                                                                                 | **817 passed**, zero failures.                                                                                                                                             |
| Generated-state deployment tests after lint fixes                                                      | **94 passed, one existing opt-in trust-container skip, zero failures**.                                                                                                    |
| Retained multiformat guards, including actual Compose resolution                                       | **20 passed**, including the independent OCR source-copy run; repeated selections are not additive.                                                                        |
| Paperless deployment/receipt-preserving retry regressions                                              | **Three passed**.                                                                                                                                                          |
| Source-packaging regressions                                                                           | **Two passed**; public source-only packager also passes with no specifications dependency.                                                                                 |
| Scoped formatting/lint/text/security-literal checks                                                    | **PASS**; no hook, lint rule, authentication, TLS or integrity validation disabled.                                                                                        |
| Preserved deployment                                                                                   | All eight original OCR container IDs and Dozzle remain running; all nine restart counts remain zero. No original volume/private-state/image cleanup or real Azure request. |

Initial sandbox socket/POSIX-ACL failures were rerun with the required host access;
those failed attempts remain recorded rather than counted as product regressions.
No full runtime campaign was repeated because changes are deployment validation,
test-fixture and formatting corrections; processing/artifact semantics are unchanged.

### CI and cold-build limits

Actual configurations inspected: both `.gitlab-ci.yml` files and Paperless's upstream
lint/static-analysis workflows. Paperless uses `uv run --frozen prek run --all-files`
and its three-file backend smoke selection; OCR builds/tests the solution, runs the
contract/API and offline Azure jobs, then builds the `multiformat` Docker target.
Native relevant checks pass locally. The full Git-aware hook orchestrator cannot run
under the workspace Git prohibition; it was not disabled. GitHub remote security jobs,
actual GitLab runner execution and registry Docker build remain remote CI checks.
No full remote-CI or production acceptance claim is made.

A completely uncached build was **not executed**. Preflight showed approximately
92 GiB available disk, 15 GiB total RAM, 2 GiB free RAM / 4.7 GiB available including
reclaimable cache, and only 10 MiB free swap. During checks free RAM reached about
0.75 GiB and free swap 108 KiB. An uncached frontend/engine rebuild has no established
peak-memory bound on this shared host; adding that pressure risks the protected OCR
stack. Disk alone is not the constraint. No shared cache/image/volume was deleted and
no existing environment was stopped to create capacity. Prior image evidence remains
mixed cached/fresh layers. Use a dedicated adequately provisioned builder for a later
fully uncached campaign.

Normal staging eligibility and continued exclusion of general `specs/` remain
**user-verification items**: no Git/ignore inspection is authorized to the agent.
The publication commands use ordinary `git add`, never force-add, and name only
reviewed public paths. The user should check ignore/staging results and run the full
hook orchestrator before publication. There is no demonstrated relocation-induced
functional regression or failing final scoped check. Remote-clone verification remains
post-publication and user-owned.

Private gate evidence: `/tmp/sd6-publication-gate-3lxn9tmo/` (source snapshots, exact
baseline/candidate errors, red/green logs, TRX/JUnit/coverage output, lint results,
contract hashes, packaging and container-preservation/resource evidence). Do not
publish these operational artifacts or generated private input trees.

## Publication and resume

Git is exclusively user-owned, including read-only status/diff. Actual roots,
branches, tracking inclusion and pre-existing modifications must be reviewed by
the user. Expected branch: `feature/us-50-refactor-services-layers-and-integration`.
The change inventory and staging commands below cover this task only; they do not
claim unrelated user changes are committed or clean. Do not publish `status.md`,
private configuration, runtime evidence or general specifications.

Publish **Paperless first**, making its public catalog available, then OCR Service.
Update both checkouts before retrying integration.

After publishing both repository corrections, the user can update the failed
installation without deleting state or changing credentials:

```bash
cd ~/Documents/SD6-final-project/ocr-service
git pull --ff-only origin feature/us-50-refactor-services-layers-and-integration
./scripts/docker/status.sh
cd ../paperless-ngx
git pull --ff-only origin feature/us-50-refactor-services-layers-and-integration
./scripts/docker/setup.sh &&
ocr_state=$(../ocr-service/scripts/docker/paths.sh) &&
./scripts/docker/integrate.sh --ocr-state "$ocr_state" &&
./scripts/docker/config.sh &&
./scripts/docker/build.sh &&
./scripts/docker/up-integrated.sh &&
./scripts/docker/status.sh
```

These commands are for the user to execute after confirming the expected branch
and preserving any local modifications. The OCR service need not be rebuilt or
restarted for this path-only correction. If independently stopped, resume it with
its existing `up.sh` and `status.sh` before starting integrated Paperless. Real
Azure requests, production acceptance, CI and publication are separate checks.

## Exact implementation file inventory

These are filesystem comparisons against saved pre-edit ordinary files, not Git
status or diff output. Earlier user modifications were preserved. Whole-file staging
can include those earlier modifications; review each file before staging.

| Repository/path                                                                                       | Cumulative ordinary-file line delta |
| ----------------------------------------------------------------------------------------------------- | ----------------------------------- |
| `paperless-ngx/docker/compose/compose.integration.yaml`                                               | +1 / -1                             |
| `paperless-ngx/PaperlessAcl/Dockerfile`                                                               | +1 / -1                             |
| `paperless-ngx/PaperlessAcl/Dockerfile.dockerignore`                                                  | +3 / -4                             |
| `paperless-ngx/PaperlessAcl/tests/PaperlessAcl.Tests/PaperlessAcl.Tests.csproj`                       | +1 / -1                             |
| `paperless-ngx/src/documents/ocr_general.py`                                                          | +1 / -1                             |
| `paperless-ngx/src/documents/ocr_intake.py`                                                           | +1 / -1                             |
| `paperless-ngx/src/documents/ocr_reprocess_connector.py`                                              | +1 / -1                             |
| `paperless-ngx/src/documents/tests/test_ocr_delivery.py`                                              | +1 / -1                             |
| `paperless-ngx/src/paperless/tests/ocr_contracts/test_ocr_contract_parity.py`                         | +4 / -4                             |
| `ocr-service/docker/prepare-build-contexts.py`                                                        | +10 / -4                            |
| `ocr-service/docker/compose/compose.integration.yaml`                                                 | +3 / -12                            |
| `ocr-service/docker/multiformat/control.py`                                                           | +695 / -239                         |
| `paperless-ngx/scripts/docker/deployment.py`                                                          | +7 / -2                             |
| `ocr-service/tools/testing/test_dev_onboarding.py`                                                    | +698 / -261                         |
| `ocr-service/contracts/README.md`                                                                     | +16 / -15                           |
| `paperless-ngx/docker/README.md`                                                                      | +16 / -0                            |
| `ocr-service/docker/README.md`                                                                        | +50 / -40                           |
| `ocr-service/tests/OcrService.Engine.Integration.Tests/Fixtures/test_local_multiformat_deployment.py` | +395 / -113                         |
| `ocr-service/README.md`                                                                               | +40 / -42                           |

New Paperless source resources (explicit publication candidates):

- `paperless-ngx/contracts/ocr/README.md`
- `paperless-ngx/src/paperless/tests/test_contract_deployment.py`
- `paperless-ngx/docker/contract-deployment-verification.md`
- `paperless-ngx/contracts/ocr/definitions.v1.schema.json`
- `paperless-ngx/contracts/ocr/document-received.v1.schema.json`
- `paperless-ngx/contracts/ocr/event-common.v1.schema.json`
- `paperless-ngx/contracts/ocr/g4.v1.schema.json`
- `paperless-ngx/contracts/ocr/g5.v2.schema.json`
- `paperless-ngx/contracts/ocr/g5.v3.schema.json`
- `paperless-ngx/contracts/ocr/g5.v4.schema.json`
- `paperless-ngx/contracts/ocr/g5.v5.schema.json`
- `paperless-ngx/contracts/ocr/g5.v6.schema.json`
- `paperless-ngx/contracts/ocr/ocr-completed.v1.schema.json`
- `paperless-ngx/contracts/ocr/ocr-failed.v1.schema.json`
- `paperless-ngx/contracts/ocr/profiles/general-document.v1.json`
- `paperless-ngx/contracts/ocr/profiles/general-document.v2.json`
- `paperless-ngx/contracts/ocr/profiles/general-document.v3.json`
- `paperless-ngx/contracts/ocr/profiles/general-pdf.v1.json`
- `paperless-ngx/contracts/ocr/profiles/raster-pdf-force-eng-ingest.v1.json`
- `paperless-ngx/contracts/ocr/profiles/raster-pdf-force-eng.v1.json`
- `paperless-ngx/contracts/ocr/vectors/events.v1.json`
- `paperless-ngx/contracts/ocr/vectors/g5.v2.json`
- `paperless-ngx/contracts/ocr/vectors/g5.v3.json`
- `paperless-ngx/contracts/ocr/vectors/g5.v4.json`
- `paperless-ngx/contracts/ocr/vectors/g5.v5.json`
- `paperless-ngx/contracts/ocr/vectors/g5.v6.json`
- `paperless-ngx/contracts/ocr/vectors/identity.v1.json`
- `paperless-ngx/contracts/ocr/vectors/jcs.v1.json`

Workspace-only coordination edits: the catalog navigation pointer in `AGENTS.md`,
`status.md`, both repository `status.md` files and `specs/contracts/ocr/README.md`. These are not publication candidates. No
specifications, private state, contracts in the OCR distribution, dependency locks
or application security/event behavior were changed.

## Repository status boundary

| Repository      | Git status/diff/branch                       | Verified ordinary-file changes from this task                                                                         |
| --------------- | -------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `paperless-ngx` | NOT INSPECTED: prohibited by workspace rules | 11 existing files edited, 28 new files (25 JSON assets, catalog README, regression test, report), no source deletions |
| `ocr-service`   | NOT INSPECTED: prohibited by workspace rules | 8 existing files edited, no new source files or source deletions                                                      |

The repository locations and expected branch are user-provided. No claim is made
about actual roots, indexes, pre-existing modifications, remotes or current branch.
The user must inspect these before using the staging/pull commands. No Git commands or direct ignore-rule inspection were performed. The formatter
lookup limitation is disclosed in the quality gate; no commit/push/merge/cleanup
was executed.

## Exact manual staging commands

Run only after reviewing each repository’s own status/diff and confirming the
expected branch. These commands were not executed by the agent.

```bash
cd ~/Documents/SD6-System/paperless-ngx
git add -- \
  docker/compose/compose.integration.yaml \
  PaperlessAcl/Dockerfile \
  PaperlessAcl/Dockerfile.dockerignore \
  PaperlessAcl/tests/PaperlessAcl.Tests/PaperlessAcl.Tests.csproj \
  src/documents/ocr_general.py \
  src/documents/ocr_intake.py \
  src/documents/ocr_reprocess_connector.py \
  src/documents/tests/test_ocr_delivery.py \
  src/paperless/tests/ocr_contracts/test_ocr_contract_parity.py \
  scripts/docker/deployment.py \
  docker/README.md \
  contracts/ocr \
  src/paperless/tests/test_contract_deployment.py \
  docker/contract-deployment-verification.md

cd ../ocr-service
git add -- \
  docker/prepare-build-contexts.py \
  docker/compose/compose.integration.yaml \
  docker/multiformat/control.py \
  tools/testing/test_dev_onboarding.py \
  contracts/README.md \
  docker/README.md \
  tests/OcrService.Engine.Integration.Tests/Fixtures/test_local_multiformat_deployment.py \
  README.md
```

Recommended Conventional Commit messages:

- Paperless: `fix(docker): ship canonical OCR contracts outside private specs`
- OCR: `fix(docker): validate portable OCR deployment with public contracts`

Actual Git inclusion remains NOT VERIFIED until the user stages/reviews these
paths. Do not force-add `specs/`. The exact intended files above, schema closure,
byte parity and candidate image/runtime checks provide source-delivery evidence;
no unpublished revision is claimed to have been remotely cloned.
