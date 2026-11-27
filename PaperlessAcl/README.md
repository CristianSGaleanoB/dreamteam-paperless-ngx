# PaperlessAcl

Anti-Corruption Layer between the Paperless-ngx Django monolith and the
future OCR microservice. Django requests work in its own language, the ACL
translates it into versioned events, and returns the result ready to
persist. The microservice never learns the Django models.

## Structure

```text
PaperlessAcl/
├── PaperlessAcl.slnx
├── src/
│   ├── PaperlessAcl.Abstractions/  # Event envelope, AclResult, IJobStore
│   ├── PaperlessAcl.Ocr/           # Models, mappings, adapter, infrastructure
│   ├── PaperlessAcl.Search/        # Phase 2 stub
│   ├── PaperlessAcl.Service/       # HTTP API that Django calls
│   └── PaperlessAcl.EchoWorker/    # Temporary harness (not the microservice)
├── tests/PaperlessAcl.Tests/       # xUnit suite (unit + integration)
├── contracts/                      # v1 JSON Schemas + examples
└── baseline/corpus.json            # Fixed corpus for shadow runs
```

Architecture decisions live in `docs/adr/` at the workspace root.

## Requirements

- .NET 10 SDK (`dotnet --version` >= 10.0.100).

## Build and test

```bash
cd paperless-ngx/PaperlessAcl
dotnet build
dotnet test
```

Integration tests need real infrastructure and skip with a clear
message without it:

```bash
PAPERLESS_ACL_TEST_S3_BUCKET=my-bucket \
PAPERLESS_ACL_TEST_REDIS="localhost:6379,abortConnect=false" \
dotnet test
```

## Run the service

```bash
dotnet run --project src/PaperlessAcl.Service
```

Defaults to Mock/Memory/Memory, no infrastructure needed.
For real infrastructure:

```bash
Acl__Transport=Streams Acl__JobStore=Redis Acl__ClaimCheck=S3 \
Acl__Redis__ConnectionString="localhost:6379,abortConnect=false" \
Acl__S3__Bucket=my-bucket \
dotnet run --project src/PaperlessAcl.Service
```

It listens on `http://localhost:8080` (or whatever the output says).
Endpoints:

- `POST /api/ocr/process`: multipart with `file` (bytes),
  `document` (legacy JSON) and `config` (legacy JSON, optional).
  Always answers 200 with the typed `AclResult`.
- `GET /api/ocr/jobs/{jobId}`: status of a job, 404 when missing.
- `GET /health/live` and `GET /health/ready`.

## Wiring with Django

Delegation on the backend lives behind a flag that is off by
default:

- `PAPERLESS_OCR_ACL_ENABLED=1` enables the `AclOcrParser`, which
  wins selection over Tesseract for PDFs and images.
- `PAPERLESS_OCR_ACL_ENDPOINT` points at the service
  (default `http://localhost:8080`).
- `PAPERLESS_OCR_ACL_TIMEOUT` bounds each attempt in seconds
  (default 120).

With the flag off, the system uses the legacy path unchanged.
Re-OCR delegates down the same road.

## Historical AWS prototype and full bring-up

This retained prototype is separate from the supported G5 deployment. Use
[`../scripts/docker/`](../scripts/docker/) through the [Docker runbook](../docker/README.md)
for current integration. The prototype Compose files moved into `docker/compose/`;
its AWS credential and transport requirements remain historical, not onboarding defaults.

1. Copy `acl.aws.env.sample` to `acl.aws.env` (git-ignored) with
   bucket, region, and credentials. Never commit real values.
2. Bring everything up combined (the first run builds the local
   Paperless image, which takes several minutes):

```bash
docker compose -f docker/compose/docker-compose.postgres-tika.yml \
  -f docker/compose/compose.acl-adapter-prototype.yaml \
  -f docker/compose/compose.acl-prototype.yaml config --quiet
```

The override enables the flag and points Django at `http://acl:8080`
without touching upstream compose. Valkey comes from Paperless;
S3 is the configured bucket. Full team guide:
[docs/setup.md](../docs/setup.md#acl_setup).

## Contracts

- `contracts/document-received.v1.schema.json` and
  `contracts/ocr-completed.v1.schema.json` define the events.
- `contracts/examples/` ships one valid example of each,
  covered by `ContractTests`.
- Wire format: camelCase. `jobId` is the idempotency key. Files
  travel by Claim Check under `jobs/{jobId}/input` and
  `jobs/{jobId}/output`, never inside the event.

## Short runbook

- Turn delegation off: unset `PAPERLESS_OCR_ACL_ENABLED` or set it
  to `0` and restart the worker. Local Tesseract is back.
- Diagnose a job: find the `jobId` in the service logs and query
  `GET /api/ocr/jobs/{jobId}`.
- `TIMEOUT` or `SERVICE_UNAVAILABLE` result: the ACL retried and
  failed in a typed way. Check the microservice or the broker,
  not the Django worker.
- `DUPLICATE_EVENT` result: broker redelivery, already applied.
  No action needed.
- `ARCHIVE_MISSING` result: the service announced an archive PDF
  that is not in the Claim Check. Check the microservice side.
- Dead-letter: `docker compose exec broker valkey-cli XLEN
ocr.dead-letter.v1` shows how many invalid messages landed.
- S3 orphans: `aws s3api list-objects-v2 --bucket BUCKET
--prefix jobs/` must come back empty after each job.

## Status

Slice on real infrastructure: Streams and state on Valkey, Claim
Check on S3, temporary test worker. Pending: the real OCR
microservice (replaces EchoWorker) and JWT with Keycloak.
