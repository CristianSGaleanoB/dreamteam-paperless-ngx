"""Signed point-in-time export of the ledger for an index reconstruction.

Search Service owns the format: search-service docs/reconstruction/README.md.
"""

import hashlib
import hmac
import json
import os
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from uuid import UUID

from django.db import connection
from django.db import transaction

from documents.search_projection import barrier
from documents.search_projection.delivery import require_autocommit
from documents.search_projection.projection import authoritative_reads
from documents.search_projection.reconciliation import eligible_roots
from documents.search_projection.reconciliation import reconcile
from documents.search_projection_models import SearchProjectionEvent

MINIMUM_KEY_BYTES = 32
# Limits of the Search reconstruction reader.
MAXIMUM_ROOTS = 100_000
MAXIMUM_RECORD_BYTES = 16 * 1024 * 1024
MAXIMUM_FILE_BYTES = 256 * 1024 * 1024


class SnapshotError(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    boundary: UUID
    roots: int
    digest: str
    signature: str


@dataclass(frozen=True)
class Head:
    event_id: UUID
    root_id: int
    revision: int
    deleted: bool


def read_key(path: Path) -> bytes:
    try:
        key = path.read_bytes().rstrip(b"\r\n")
    except OSError:
        raise SnapshotError("The signing key file cannot be read") from None
    if len(key) < MINIMUM_KEY_BYTES:
        raise SnapshotError(f"The signing key needs at least {MINIMUM_KEY_BYTES} bytes")
    return key


def heads() -> list[Head]:
    rows = SearchProjectionEvent.objects.order_by("root_id", "-revision").values_list(
        "event_id",
        "root_id",
        "revision",
        "deleted",
    )
    latest = []
    for row in rows.iterator(chunk_size=2000):
        if not latest or latest[-1].root_id != row[1]:
            latest.append(Head(*row))
    return latest


def compact(value: dict) -> bytes:
    return json.dumps(value, separators=(",", ":")).encode("ascii")


def records(boundary: UUID, latest: list[Head]):
    yield compact(
        {
            "boundary": str(boundary),
            "manifest": [
                {"Id": head.root_id, "Revision": head.revision, "Deleted": head.deleted}
                for head in latest
            ],
        },
    )
    for chunk in batched(latest, 500):
        envelopes = dict(
            SearchProjectionEvent.objects.filter(
                pk__in=[head.event_id for head in chunk],
            ).values_list("pk", "envelope"),
        )
        for head in chunk:
            yield bytes(envelopes[head.event_id])
    yield compact({"completedBoundary": str(boundary)})


def write(destination: Path, key: bytes, lines) -> tuple[str, str]:
    """Create a new private file, or none at all."""
    digest = hashlib.sha256()
    signature = hmac.new(key, digestmod=hashlib.sha256)
    try:
        # The file holds document content: owner access only, never overwritten.
        handle = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SnapshotError("The snapshot file already exists") from None
    except OSError:
        raise SnapshotError("The snapshot file cannot be created") from None
    try:
        with os.fdopen(handle, "wb") as output:
            size = 0
            for line in lines:
                record = line + b"\n"
                size += len(record)
                if (
                    b"\n" in line
                    or len(line) > MAXIMUM_RECORD_BYTES
                    or size > MAXIMUM_FILE_BYTES
                ):
                    raise SnapshotError("The snapshot exceeds a Search reader limit")
                output.write(record)
                digest.update(record)
                signature.update(record)
    except OSError:
        destination.unlink(missing_ok=True)
        raise SnapshotError("The snapshot file cannot be written") from None
    except BaseException:
        destination.unlink(missing_ok=True)
        raise
    return digest.hexdigest(), signature.hexdigest()


def require_barrier():
    engaged = barrier.current()
    if engaged is None:
        raise SnapshotError("Engage the publication barrier before exporting")
    return engaged


@authoritative_reads()
def export(destination: Path, key: bytes) -> Snapshot:
    require_autocommit()
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        boundary = require_barrier().boundary
        latest = heads()
        live = set(eligible_roots().values_list("pk", flat=True))
        if live != {head.root_id for head in latest if not head.deleted}:
            raise SnapshotError("The ledger is incomplete; reconcile it and retry")
        if len(latest) > MAXIMUM_ROOTS:
            raise SnapshotError("The snapshot exceeds the Search manifest limit")
        digest, signature = write(destination, key, records(boundary, latest))
    return Snapshot(boundary, len(latest), digest, signature)


def reconcile_and_export(destination: Path, key: bytes, batch_size: int) -> Snapshot:
    require_barrier()
    result = reconcile(batch_size)
    if result.failed:
        roots = ", ".join(f"{pk} ({kind})" for pk, kind in result.failed.items())
        raise SnapshotError(f"Roots not recorded: {roots}")
    return export(destination, key)
