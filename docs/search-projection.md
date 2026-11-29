# Paperless Search projection, capture and publication (US-047)

Paperless maintains canonical Search projections through an immutable revision ledger, transactional lifecycle capture and reliable asynchronous event publication.

Authoritative document mutations and their corresponding Search events are committed atomically in PostgreSQL. A durable delivery store coordinates asynchronous publication to Valkey Streams, allowing interrupted deliveries to be recovered without changing the original event identity, revision or envelope.

Automatic capture and publication are independently configurable and disabled by default. Legacy Tantivy indexing remains operational.

Pre-existing documents are synchronized by reconciliation. An index reconstruction uses a signed snapshot of the ledger taken behind a publication barrier.

## Projection and contracts

`build_projection(root_id, revision, using=...)` requires positive Int64 identifiers and a live document with no parent. A missing, trashed or historical root raises `Document.DoesNotExist`. The builder reads the authoritative alias afresh, with the ORM read cache bypassed. Callers requiring a coherent snapshot across its multiple queries must coordinate all affected writers.

| Canonical fields                                                          | Authoritative source and representation                                                                                                                                                                                                                               |
| ------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| rootDocumentId, revision                                                  | Root PK and the supplied Search revision.                                                                                                                                                                                                                             |
| effectiveContent, effectiveContentVersionId, effectiveContentVersionIndex | The latest live historical row according to `versions_newest_first()`. One query reads its content, PK and index. Numbered versions sort first by descending index (including zero), then ties by descending PK. An unnumbered version retains its PK and null index. |
| title, originalFilename, checksum, archiveSerialNumber, pageCount         | Corresponding root fields. Empty strings, zeroes and nullable columns retain their values.                                                                                                                                                                            |
| correspondent, documentType, storagePath                                  | Related names from the root, null for absent relationships.                                                                                                                                                                                                           |
| tags                                                                      | Names ordered by tag PK.                                                                                                                                                                                                                                              |
| notes, numNotes                                                           | Live root notes ordered by creation time and PK. Each has its original text and the author username or null. Count is the emitted array length.                                                                                                                       |
| customFields                                                              | Live root instances ordered by field PK and instance PK. Each has its field name and `value_for_search`, including resolved SELECT labels, empty strings, zero and false representations. Only a `None` result omits the entry.                                       |
| created, modified, added                                                  | Root civil date, and UTC RFC 3339 instants with up to six fractional digits. Naive datetimes and invalid local instants fail validation.                                                                                                                              |
| ownerId                                                                   | PK of the Django user who owns the document, or null if unowned. Reflects the root `owner` FK at projection time.                                                                                                                                                     |
| viewerUserIds                                                             | Sorted, distinct user PKs holding a direct Guardian `view_document` permission on the root.                                                                                                                                                                           |
| viewerGroupIds                                                            | Sorted, distinct group PKs holding a direct Guardian `view_document` permission on the root. Group membership is not expanded into user IDs.                                                                                                                          |

An empty version string supplies effective content. Absent versions and a hypothetical SQL NULL version content fall back to the root, clearing both provenance fields. The current content column is non-null. This choice follows the legacy SQL `Coalesce` and uncached scalar lookup. Some legacy prefetch paths would return a prefetched NULL directly. Root metadata and original Unicode are preserved independently of content provenance. The schema limits the projection to its declared fields. Paperless owns authorization.

Projected ownership and direct view grants support candidate selection and permission-aware suggestions. They are not an independent authorization authority. Django remains responsible for revalidating current user permissions, group membership, document eligibility and access before exposing results. Search projections are eventually consistent with the authoritative database.

The three files in `src/documents/search_projection/schemas/` are generated byte copies from Search Service revision `188cc0ed16feafdcc42b47038de333550c6c0256`. Search Service owns them. Reproduce the distribution from Paperless with:

```bash
pin=188cc0ed16feafdcc42b47038de333550c6c0256
for kind in document upsert delete; do
    name="search-$kind.v1.schema.json"
    git -C ../search-service show "$pin:docs/interfaces/search/$name" > "src/documents/search_projection/schemas/$name"
done
```

On an approved contract update, advance the pin here and in the interoperability test. Runtime validation uses a local Draft 2020-12 resource registry, format checks, strict JSON integers and explicit cross-field checks. Envelopes use sorted keys, UTF-8, UUID identities and schema version 1.0. A DELETE has no payload. The interoperability test compares packaged bytes with the pinned Git objects and the consumer checkout, then invokes the real .NET validator on both persisted operations.

## Automatic lifecycle capture

Enable `PAPERLESS_SEARCH_PROJECTION_ENABLED` consistently on every ORM writer after migration. The default is off. Automatic recording uses PostgreSQL READ COMMITTED. Explicit `record_changes()` raises before entering its mutation when automatic capture is enabled. Quiesce writers while switching modes.

The compiler locks matching source rows in PK order and restricts the mutation to the selected identities. Former roots survive deletion and reparenting. Savepoint frames accumulate affected roots, edited metadata identities and membership destinations. Immediately before commit the backend finishes deferred constraint checks, takes transaction advisory locks in physical key order, and discovers the current roots of edited metadata again. Attaching transactions share the lock for the referenced tag, correspondent, type, storage path, note author or field definition. Editing that identity takes the exclusive lock. Thus an attachment committed first participates in rediscovery, and an attachment committing second reads the committed metadata. Writers take ledger locks in ascending root order before checking eligibility and building final payloads. The same commit persists source rows and events. PostgreSQL's ordinary source-row locking still applies to multi-statement transactions. There is no automatic replay of OCR or filesystem work.

Root owner and direct Guardian view grants are included in every new snapshot. Group membership is evaluated by the reader. This boundary covers tracked Django ORM writes. Raw SQL, offline imports bypassing Django, migrations and mixed deployments require separate synchronization before enabling consumers.

### Concurrency guarantees and limitations

The capture protocol preserves PostgreSQL READ COMMITTED isolation. Source-row locks, foreign-key constraint checks, transaction-scoped advisory locks and ordered ledger locks serve different coordination purposes. Foreign-key checks may serialize concurrent operations before advisory locks are acquired. In particular, renaming a referenced entity can conflict with a concurrent attachment to that entity. The PostgreSQL tests verify both achievable lock acquisition orders using `pg_blocking_pids()` to observe actual contention.

A separate metadata test verifies that a newly committed custom-field attachment is rediscovered by a concurrent metadata editor before its final projection is recorded. These tests establish correctness for the covered scenarios, not a universal deadlock-free guarantee. Arbitrary multi-statement transactions remain subject to PostgreSQL locking and transaction failure semantics. The capture backend does not automatically retry source mutations, OCR processing or filesystem effects.

Events represent committed projection changes. Intermediate states within a transaction are not published, and unchanged final projections do not create unnecessary revisions.

## Explicit transaction contract (capture disabled)

```python
from documents.models import Document
from documents.search_projection.recording import record_changes, stored_envelope

with record_changes(upserts=[root_id], using=alias, correlation_id=correlation):
    Document.objects.using(alias).filter(pk=root_id).update(title=new_title)

original_bytes = stored_envelope(root_id, revision, using=alias)
```

Determine the complete affected root set and final operations before entry. Coordinate discovery of shared-entity memberships with concurrent changes to those memberships. Enter once for all roots, ahead of any mutation, and perform every authoritative write on the same alias inside the block. For new documents the controlled caller can reserve the identity first. Automatic lifecycle capture handles auto-assigned identities for covered ORM operations. The explicit recording API remains a separate mode and must not be combined with automatic capture.

For a merge, include the surviving root in `upserts` and former eligible roots in `deletes`. Supply the identity of a known root for trash and hard deletion. Restoration uses an UPSERT. A DELETE verifies final ineligibility. Related names, notes/authors, field definitions, tag membership and version changes can affect many roots. Changes to owner or direct view grants change the projected visibility.

The recorder opens an atomic block, acquires or creates one permanent scalar lock row per root in ascending ID order and reads the final state before leaving that transaction. Under PostgreSQL READ COMMITTED the unique root PK serializes first inserts. Django retries a conflicting insert by acquiring the existing row with SELECT FOR UPDATE. Locks last until the outermost commit. This protocol depends on **all** relevant writers acquiring the same locks first. SQLite runs the sequential transactional tests and does not implement PostgreSQL row locks.

The indexed maximum event revision per root is its ledger head. That immutable row contains the latest eligibility state, event ID and serialized envelope. This representation needs no separate mutable latest-revision counter or pointer. The first revision is 1. Under the lock the next revision is the head plus one, checked for Int64 overflow. The UUID primary key and unique root/revision pair protect event identity and revision assignment. The protected ledger FK references a scalar identity independent of Document. Validation, insert or outer transaction failure rolls back the authoritative writes and recording together.

Treat recording as a new operation. For delivery retries or interrupted dispatch, retrieve the assigned revision with `stored_envelope` and reuse its original bytes. The default event manager and instance API provide append-only access. Privileged database access can bypass ORM safeguards. Restrict table and backup access, including payload-bearing SQL diagnostics. Events contain historical document text, notes and personal metadata and require retention management. Preserve the latest event and deletion tombstone needed for reconciliation with US-037. This increment installs no cleanup job.

## Verification

From the Paperless repository, use disposable directories and an isolated test database:

```bash
export PAPERLESS_DATA_DIR="$(mktemp -d)"
export PAPERLESS_CONSUMPTION_DIR="$PAPERLESS_DATA_DIR/consume"
export PAPERLESS_MEDIA_ROOT="$PAPERLESS_DATA_DIR/media"
export PAPERLESS_SECRET_KEY=local-verification
export PAPERLESS_DBENGINE=sqlite
export PAPERLESS_CACHE_BACKEND=django.core.cache.backends.locmem.LocMemCache
mkdir -p "$PAPERLESS_CONSUMPTION_DIR" "$PAPERLESS_MEDIA_ROOT"
export SEARCH_SERVICE_CHECKOUT=../search-service
.venv/bin/pytest -p no:rerunfailures -o addopts='' -q src/documents/tests/test_search_projection*.py
.venv/bin/pytest -p no:rerunfailures -o addopts='' -q src/documents/tests/{test_document_model,test_models,test_api_document_versions,test_merge_documents_as_versions,test_api_trash,search/test_backend,test_api_search,test_version_conditionals}.py
.venv/bin/python src/manage.py makemigrations --check --dry-run
.venv/bin/python src/manage.py migrate --noinput
.venv/bin/python src/manage.py showmigrations documents
files=(src/documents/models.py src/documents/migrations/0030_search_projection_events.py src/documents/search_projection{,_models.py} src/documents/tests/test_search_projection*.py)
.venv/bin/ruff check "${files[@]}"
.venv/bin/ruff format --check "${files[@]}"
uv lock --check --offline
git diff --check
```

The .NET check needs the SDK for Search Service and its restored NuGet packages. It builds a temporary console project using the actual Application project reference. The checkout is optional for normal Paperless tests and unnecessary at runtime. The pytest commands use one worker and disable the rerun plugin's network socket.

To verify concurrent first registration and existing-head advancement, use the project's `postgres` extra and an authorized PostgreSQL test configuration with permission to create a disposable Django test database. Supply `PAPERLESS_DBHOST`, `PAPERLESS_DBUSER`, `PAPERLESS_DBPASS` and `PAPERLESS_DBNAME` for that environment, then run:

```bash
PAPERLESS_DBENGINE=postgresql .venv/bin/pytest -p no:rerunfailures -o addopts='' -q src/documents/tests/test_search_projection.py -k postgresql
```

For the prepared isolated PostgreSQL environment run each mode in a fresh Django
process. The Foundation suite exercises explicit recording and its existing-head
and first-insert contention tests. Lifecycle exercises automatic recording,
including rejection of an explicit recording block before its body executes.

```bash
US047_CAPTURE=false bash /tmp/us047-test.sh src/documents/tests/test_search_projection.py -v
US047_CAPTURE=true bash /tmp/us047-test.sh src/documents/tests/test_search_lifecycle.py -v
US047_CAPTURE=true bash /tmp/us047-test.sh src/documents/tests/test_search_projection_contract.py -v
US047_CAPTURE=false bash /tmp/us047-test.sh src/documents/tests/test_search_lifecycle.py -k test_disabled_document_has_no_coordination -v
```

## Reconciling existing documents

Capture only records changes committed after it is enabled. Run the reconciliation once after enabling it, and again after any write that bypassed the ORM:

```bash
.venv/bin/python src/manage.py search_projection_reconcile --batch-size 200
```

It requires `PAPERLESS_SEARCH_PROJECTION_ENABLED` and walks every live root document and every ledger root in primary key order. A root without an event, or whose current projection differs from its ledger head, gets a new UPSERT. A known root that is no longer eligible gets a DELETE tombstone. Unchanged roots add nothing, so the command can be repeated and resumed after an interruption. New events enter the same delivery store used by capture.

Each batch is one transaction that locks ledger rows in the same ascending order as capture, so documents stay writable while it runs. A root that cannot be projected is reported by identifier and error category, the command exits with an error, and the remaining roots are still processed.

## Publishing committed events

Stop every old writer before applying migration 0031. The migration creates a
pending delivery for each existing immutable event, including tombstones. Deploy
the new code to the web processes and workers before resuming writes. An old
writer running past the backfill can create an event without a delivery.
`search_publication_status` reports this condition as `missing_deliveries`.
Allow space for one row and indexes per event and for PostgreSQL WAL during the
backfill. New explicit and automatic events insert their delivery on the same
database alias in the authoritative transaction.

With publication enabled, Celery Beat schedules
`documents.tasks.publish_pending_search_events` every poll interval. A tick
expires after one interval. Workers scan PostgreSQL so a missed tick only delays
delivery. Run Beat and at least one worker serving the normal task queue.
Publishing can drain an existing backlog with capture off. Search ACL, the OCR
connector and the Celery broker have independent configuration and credentials.

| From                                          | Result                                                                                                                 |
| --------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| Pending or due failed                         | Claim the oldest eligible unlocked row. Increment the attempt count, issue a fresh UUID and commit the lease.          |
| In flight, current token and unexpired lease  | A confirmed XADD records its entry ID and acceptance time as published.                                                |
| In flight, transient error or uncertain reply | Release the lease, schedule a persistent exponential delay with jitter, and end this tick.                             |
| Expired in flight                             | Claim again with a new token; the interrupted attempt still counts.                                                    |
| Permanent envelope error or exhausted budget  | Preserve the event and block delivery. A defective individual envelope allows other work to proceed.                   |
| Blocked                                       | Administrative retry moves the row to pending, carrying previous reservations into the cumulative prior-attempt count. |

A worker sends the stored UTF-8 bytes under the single field `envelope` using
`XADD search.indexing.v1 *` after committing the claim. Concurrent workers may
publish revisions out of order. US-037 handles Applied, Duplicate and Stale.
Loss of the XADD response or of the subsequent database confirmation can result
in identical bytes under different stream entry IDs. Bounded attempts can
require operator intervention to achieve delivery. PUBLISHED records a broker
acknowledgement. Consumer application and persistence across broker failure are
separate guarantees. Configure Valkey persistence, backup, replication and
memory policy for the required recovery objective. Monitor disk and memory on
both systems. Events, deliveries and stream entries accumulate without a
publisher retention or trimming policy.

### Pausing publication

```bash
.venv/bin/python src/manage.py search_publication_barrier engage
.venv/bin/python src/manage.py search_publication_barrier status
.venv/bin/python src/manage.py search_publication_barrier release
```

The barrier is one durable row (migration 0032). Restart every web process and Celery worker after applying it: a process running older code ignores the barrier. `engage` refuses an existing barrier, because it belongs to another operation that may be unresolved. While it is engaged no delivery is claimed. Document writes, capture and the delivery store continue normally, so searches are stale rather than unavailable. Engaging waits for claims in progress: an event handed out afterwards cannot be newer than the barrier. `search_publication_status` reports the boundary under `barrier`. Release it after the index activation, or after abandoning a reconstruction.

## Rebuilding the Search index

1. `search_publication_barrier engage` pauses publication.
2. Export the snapshot. The key file holds at least 32 random bytes and is shared only with the Search operator.

   ```bash
   .venv/bin/python src/manage.py search_projection_export --output "$SNAPSHOT" --key-file "$KEY_FILE"
   ```

   The command reconciles first, then reads the ledger in one REPEATABLE READ transaction. It refuses to run without the barrier, refuses an incomplete ledger, never overwrites a file and removes partial files. It prints `boundary`, `roots`, `sha256` and `signature` (HMAC-SHA256 of the file).

3. Reconstruct and activate in Search Service with that file, digest and signature, in authoritative mode. See `docs/reconstruction/README.md` in search-service.
4. `search_publication_barrier release`, once the activation is observed. Events recorded since the barrier reach the new generation. Search reports events delivered again as Duplicate or Stale.

If a step before activation fails, release the barrier: the previous generation keeps receiving every pending event. If the activation fails or its outcome is uncertain, **keep the barrier engaged**, recover it in Search Service, and release only when the recovery has observed the final topology.

The snapshot holds one event per known root, including DELETE tombstones, using the stored envelope bytes. It contains document text and personal metadata. Protect it like a database backup and delete it after the activation. The Search reader accepts at most 100,000 roots and 256 MiB.

### Settings

All names in this table start with `PAPERLESS_SEARCH_PUBLISHER_`.

| Setting                                      | Default                   | Meaning                                                                                                                                                |
| -------------------------------------------- | ------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| ENABLED                                      | false                     | Enable periodic publishing on PostgreSQL.                                                                                                              |
| HOST, PORT                                   | required, 6379            | Dedicated Search Valkey endpoint.                                                                                                                      |
| TLS, USERNAME, PASSWORD_FILE, CA_FILE        | true, required TLS inputs | Verify the certificate chain and server hostname. Mount a nonempty password file readable by the worker and protect it with filesystem permissions.    |
| ALLOW_INSECURE_LOCAL                         | false                     | Explicit credential-free test mode with TLS=false and host localhost, 127.0.0.1 or ::1.                                                                |
| STREAM                                       | search.indexing.v1        | Isolated tests can select search.indexing.v1.test.NAME. Configure the same stream on the consumer.                                                     |
| POLL_SECONDS, TIMEOUT_SECONDS, LEASE_SECONDS | 5, 5, 30                  | Tick interval, connection/socket timeout and claim duration. Allow headroom for connection setup, XADD and DB confirmation. Synchronize worker clocks. |
| BATCH_SIZE, CYCLE_SECONDS                    | 10, 15                    | Maximum reservations and nominal elapsed budget per tick. An in-progress I/O call can finish later.                                                    |
| MAX_ATTEMPTS                                 | 10                        | Maximum reservations before an administrative retry.                                                                                                   |
| INITIAL_BACKOFF_SECONDS, MAX_BACKOFF_SECONDS | 5, 300                    | Exponential retry delay bounds before jitter.                                                                                                          |
| MAX_PAYLOAD_BYTES                            | 1048576                   | UTF-8 byte limit, maximum 16777216. Match the US-037 consumer limit.                                                                                   |

Provision a dedicated ACL user on the TLS endpoint. For example, in a managed
ACL file replace the placeholder below with the SHA-256 digest of the dedicated
secret from the provisioning system. Keep the original secret in PASSWORD_FILE.

```text
user search-publisher reset on #<64-hex-password-digest> ~search.indexing.v1 -@all +xadd
```

The RESP2 client authenticates with AUTH, uses DB 0 and sends XADD. It disables
client identification metadata and implicit transport retries. The account
needs no read, trim, delete, group-management, SELECT or administrative grant.
The consumer has its own identity. Use the matching exact key for an isolated
test stream. For live qualification provide a separate reader with XRANGE on
that stream.

### Operations and independent checks

```bash
.venv/bin/python src/manage.py search_publication_status
.venv/bin/python src/manage.py search_publication_retry --event-id "$EVENT_ID"
```

Investigate the safe error code and oldest outstanding age, fix the cause, then
requeue a blocked UUID. A retry preserves the event and revision. Check consumer
progress separately. Keep payload-bearing SQL and broker protocol tracing
disabled on systems containing real documents.

From the Paperless root using the isolated PostgreSQL test installation:

```bash
runner="$HOME/.local/bin/us047-test.sh"
US047_CAPTURE=false bash "$runner" src/documents/tests/test_search_projection.py src/documents/tests/test_search_publication.py src/documents/tests/test_search_publication_transport.py -v
US047_CAPTURE=true bash "$runner" src/documents/tests/test_search_lifecycle.py src/documents/tests/test_search_projection_contract.py -v
US047_CAPTURE=true bash "$runner" src/documents/tests/test_search_publication.py -k 'test_capture_' -v
```

Against an **already provisioned disposable** Valkey, set HOST, PORT, USERNAME,
PASSWORD_FILE and CA_FILE for its TLS endpoint. Export
`US047_LIVE_READER_USERNAME` and `US047_LIVE_READER_PASSWORD_FILE` for the reader.
Use a test publisher ACL restricted to the exact stream below. This test appends
synthetic UPSERT and DELETE events and retains the entries for inspection.

```bash
export PAPERLESS_SEARCH_PUBLISHER_ENABLED=true
export PAPERLESS_SEARCH_PUBLISHER_STREAM=search.indexing.v1.test.us047
US047_LIVE_STREAM=1 US047_CAPTURE=false bash "$HOME/.local/bin/us047-test.sh" src/documents/tests/test_search_publication_live.py -v
```

For an isolated credential-free loopback broker, use the same command with
HOST=127.0.0.1, PORT=16379, TLS=false and ALLOW_INSECURE_LOCAL=true (all with
the publisher prefix). The TLS run additionally exercises publisher ACL denial.
Use an isolated consumer generation when verifying application to Elasticsearch.
The live test verifies stream acceptance and bytes through XRANGE. PostgreSQL
worker locking, live TLS/ACL and consumer application require independent
verification. Local tests exercise recovery, fencing, rollback, backfill,
transport framing and the canonical .NET validator. The pre-existing version
streaming test limitation remains outside this qualification.

The local combined publication, Foundation, lifecycle and contract run completed
with 66 passed, 0 failed and 14 skipped. Thirteen skips require PostgreSQL
locking or enabled PostgreSQL capture. One requires the opt-in live stream.
The .NET interoperability test ran successfully. Migration drift, Ruff lint,
Ruff format and Git whitespace checks passed.
