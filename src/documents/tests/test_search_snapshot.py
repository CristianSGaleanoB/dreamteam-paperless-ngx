import hashlib
import hmac
import json
import os
from concurrent.futures import ThreadPoolExecutor
from io import StringIO

import pytest
from django.core.management import CommandError
from django.core.management import call_command
from django.db import connection
from django.db import connections

from documents.models import Document
from documents.search_projection import barrier
from documents.search_projection import reconciliation
from documents.search_projection import snapshot
from documents.search_projection.recording import stored_envelope
from documents.tests.test_search_reconciliation import (
    automatic_capture as automatic_capture,  # noqa: PLC0414 -- pytest fixture
)
from documents.tests.test_search_reconciliation import uncaptured

pytestmark = [pytest.mark.django_db(transaction=True), uncaptured]

KEY = b"k" * 32


def seed():
    kept = Document.objects.create(title="line one\nline two 樹", checksum="a")
    removed = Document.objects.create(title="removed", checksum="b")
    reconciliation.reconcile()
    Document.objects.filter(pk=kept.pk).update(title="renamed\nagain")
    removed.delete()
    reconciliation.reconcile()
    return kept.pk, removed.pk


def test_exports_the_latest_stored_event_of_every_known_root(tmp_path):
    kept, removed = seed()
    engaged = barrier.engage()
    destination = tmp_path / "snapshot.ndjson"

    result = snapshot.export(destination, KEY)

    content = destination.read_bytes()
    lines = content.split(b"\n")
    assert json.loads(lines[0]) == {
        "boundary": str(engaged.boundary),
        "manifest": [
            {"Id": kept, "Revision": 2, "Deleted": False},
            {"Id": removed, "Revision": 2, "Deleted": True},
        ],
    }
    assert lines[1:3] == [stored_envelope(kept, 2), stored_envelope(removed, 2)]
    assert json.loads(lines[3]) == {"completedBoundary": str(engaged.boundary)}
    assert lines[4:] == [b""]
    assert (result.boundary, result.roots) == (engaged.boundary, 2)
    assert result.digest == hashlib.sha256(content).hexdigest()
    assert result.signature == hmac.new(KEY, content, hashlib.sha256).hexdigest()
    if os.name == "posix" and not str(tmp_path).startswith("/mnt/"):
        assert destination.stat().st_mode & 0o777 == 0o600


def test_refuses_without_the_barrier(tmp_path):
    seed()
    destination = tmp_path / "snapshot.ndjson"

    with pytest.raises(snapshot.SnapshotError, match="barrier"):
        snapshot.export(destination, KEY)

    assert not destination.exists()


def test_refuses_an_incomplete_ledger(tmp_path):
    seed()
    Document.objects.create(title="never reconciled", checksum="c")
    barrier.engage()
    destination = tmp_path / "snapshot.ndjson"

    with pytest.raises(snapshot.SnapshotError, match="reconcile"):
        snapshot.export(destination, KEY)

    assert not destination.exists()


def test_never_overwrites_and_removes_partial_files(tmp_path, monkeypatch):
    seed()
    barrier.engage()
    existing = tmp_path / "existing.ndjson"
    existing.write_bytes(b"keep")

    with pytest.raises(snapshot.SnapshotError, match="exists"):
        snapshot.export(existing, KEY)
    assert existing.read_bytes() == b"keep"

    monkeypatch.setattr(snapshot, "MAXIMUM_FILE_BYTES", 200)
    partial = tmp_path / "partial.ndjson"
    with pytest.raises(snapshot.SnapshotError, match="limit"):
        snapshot.export(partial, KEY)
    assert not partial.exists()


def test_a_failed_write_is_reported_and_leaves_no_file(tmp_path, monkeypatch):
    seed()
    barrier.engage()
    destination = tmp_path / "snapshot.ndjson"

    def full_disk(*args):
        yield b"{}"  # Fails after the file exists.
        raise OSError("No space left on device")

    monkeypatch.setattr(snapshot, "records", full_disk)

    with pytest.raises(snapshot.SnapshotError, match="written"):
        snapshot.export(destination, KEY)
    assert not destination.exists()


def test_command_reconciles_then_exports(tmp_path):
    doc = Document.objects.create(title="pre-existing", checksum="a")
    key = tmp_path / "key"
    key.write_bytes(KEY + b"\n")
    destination = tmp_path / "snapshot.ndjson"

    def run():
        output = StringIO()
        call_command(
            "search_projection_export",
            output=str(destination),
            key_file=str(key),
            stdout=output,
        )
        return dict(line.split("=", 1) for line in output.getvalue().split())

    with pytest.raises(CommandError, match="barrier"):
        run()
    assert not destination.exists()

    engaged = barrier.engage()
    values = run()

    content = destination.read_bytes()
    assert values == {
        "boundary": str(engaged.boundary),
        "roots": "1",
        "sha256": hashlib.sha256(content).hexdigest(),
        "signature": hmac.new(KEY, content, hashlib.sha256).hexdigest(),
    }
    assert json.loads(content.split(b"\n")[1])["rootDocumentId"] == doc.pk


def test_command_rejects_a_short_key(tmp_path):
    key = tmp_path / "key"
    key.write_bytes(b"short")
    barrier.engage()

    with pytest.raises(CommandError, match="32 bytes"):
        call_command(
            "search_projection_export",
            output=str(tmp_path / "snapshot.ndjson"),
            key_file=str(key),
        )


def test_postgresql_export_reads_one_consistent_point(tmp_path, monkeypatch):
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL repeatable read")
    seed()
    barrier.engage()
    eligible_roots = snapshot.eligible_roots

    def add_concurrently():
        try:
            Document.objects.create(title="committed meanwhile", checksum="z")
        finally:
            connections.close_all()

    def eligible_after_a_concurrent_commit():
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(add_concurrently).result(timeout=30)
        return eligible_roots()

    monkeypatch.setattr(snapshot, "eligible_roots", eligible_after_a_concurrent_commit)

    assert snapshot.export(tmp_path / "snapshot.ndjson", KEY).roots == 2
