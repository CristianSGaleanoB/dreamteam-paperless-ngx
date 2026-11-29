import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC
from datetime import date
from datetime import datetime
from threading import Event
from uuid import UUID
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from django.db import IntegrityError
from django.db import connection
from django.db import connections
from django.db import transaction

from documents.models import Correspondent
from documents.models import CustomField
from documents.models import CustomFieldInstance
from documents.models import Document
from documents.models import DocumentType
from documents.models import Note
from documents.models import StoragePath
from documents.models import Tag
from documents.search_projection.contracts import MAX_REVISION
from documents.search_projection.contracts import build_envelope
from documents.search_projection.contracts import utc_instant
from documents.search_projection.projection import build_projection
from documents.search_projection.recording import record_changes
from documents.search_projection.recording import stored_envelope
from documents.search_projection_models import SearchProjectionEvent
from documents.search_projection_models import SearchProjectionRoot

pytestmark = pytest.mark.django_db
NOW = datetime(2026, 3, 8, 1, 2, 3, 123456, UTC)


def test_complete_root_projection(regular_user):
    root = Document.objects.create(
        title="Cafe\u0301 原本",
        content="",
        checksum="abc",
        created=date(2020, 2, 29),
        added=NOW,
        original_filename="",
        archive_serial_number=0,
        page_count=0,
        correspondent=Correspondent.objects.create(name=""),
        document_type=DocumentType.objects.create(name="Letter"),
        storage_path=StoragePath.objects.create(name="Archive"),
        owner=regular_user,
    )
    Document.objects.filter(pk=root.pk).update(modified=NOW)
    first = Tag.objects.create(name="Z")
    second = Tag.objects.create(name="A")
    root.tags.add(second, first)
    Note.objects.create(document=root, created=NOW, note="第二")
    Note.objects.create(document=root, created=NOW, note="", user=regular_user)
    for kind, value in [
        ("string", ""),
        ("integer", 0),
        ("boolean", False),
        ("select", "s1"),
        ("longtext", None),
    ]:
        field = CustomField.objects.create(
            name=kind,
            data_type=kind,
            extra_data={"select_options": [{"id": "s1", "label": "Azúl"}]},
        )
        CustomFieldInstance.objects.create(
            document=root,
            field=field,
            **{CustomFieldInstance.get_value_field_name(kind): value},
        )
    expected = {
        "rootDocumentId": root.pk,
        "revision": 2,
        "ownerId": regular_user.pk,
        "viewerUserIds": [],
        "viewerGroupIds": [],
        "title": "Cafe\u0301 原本",
        "effectiveContent": "",
        "effectiveContentVersionId": None,
        "effectiveContentVersionIndex": None,
        "checksum": "abc",
        "originalFilename": "",
        "correspondent": "",
        "documentType": "Letter",
        "storagePath": "Archive",
        "tags": ["Z", "A"],
        "notes": [{"text": "第二", "user": None}, {"text": "", "user": "regular"}],
        "numNotes": 2,
        "customFields": [
            {"name": "string", "value": ""},
            {"name": "integer", "value": "0"},
            {"name": "boolean", "value": "False"},
            {"name": "select", "value": "Azúl"},
        ],
        "archiveSerialNumber": 0,
        "pageCount": 0,
        "created": "2020-02-29",
        "modified": "2026-03-08T01:02:03.123456Z",
        "added": "2026-03-08T01:02:03.123456Z",
    }
    assert build_projection(root.pk, 2) == expected
    assert not SearchProjectionRoot.objects.exists()


def test_version_selection_and_ineligible_roots():
    root = Document.objects.create(title="root", content="root content")
    numbered = Document.objects.create(root_document=root, version_index=3, content="")
    zero = Document.objects.create(root_document=root, version_index=0, content="zero")
    older = Document.objects.create(root_document=root, content="unnumbered older")
    newer = Document.objects.create(root_document=root, content="unnumbered newer")
    for version in (numbered, zero, newer, older, root):
        payload = build_projection(root.pk, 1)
        assert payload["effectiveContent"] == version.content
        assert payload["effectiveContentVersionId"] == (
            None if version == root else version.pk
        )
        assert payload["effectiveContentVersionIndex"] == version.version_index
        assert payload["title"] == "root"
        assert payload["originalFilename"] is None
        if version != root:
            with pytest.raises(Document.DoesNotExist):
                build_projection(version.pk, 1)
        version.delete()
    with pytest.raises(Document.DoesNotExist):
        build_projection(root.pk, 1)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("rootDocumentId", 8),
        ("revision", 2),
        ("effectiveContentVersionId", 7),
        ("effectiveContentVersionIndex", 0),
        ("numNotes", 1),
        ("pageCount", 1.0),
        ("pageCount", True),
        ("archiveSerialNumber", 2**32),
        ("modified", "2026-02-30T00:00:00Z"),
        ("added", "2026-01-01T00:00:00.1234567Z"),
        ("created", "2026-04-31"),
        ("checksum", "x" * 65),
        ("owner", "secret"),
    ],
)
def test_invalid_payload(field, value):
    root = Document.objects.create(pk=7)
    payload = build_projection(root.pk, 1)
    payload[field] = value
    with pytest.raises(ValueError, match="Search"):
        build_envelope(
            root.pk,
            1,
            payload=payload,
            correlation_id=uuid4(),
            occurred_at=NOW,
        )


def test_event_construction():
    root = Document.objects.create()
    payload = build_projection(root.pk, 1)
    event_id, correlation = uuid4(), uuid4()
    kwargs = {"event_id": event_id, "correlation_id": correlation, "occurred_at": NOW}
    for kind, body in [("upsert", payload), ("delete", None)]:
        raw = build_envelope(root.pk, 1, payload=body, **kwargs)
        assert raw == build_envelope(root.pk, 1, payload=body, **kwargs)
        event = json.loads(raw)
        assert event == {
            "eventId": str(event_id),
            "correlationId": str(correlation),
            "eventType": f"search.document-{kind}.v1",
            "occurredAt": "2026-03-08T01:02:03.123456Z",
            "schemaVersion": "1.0",
            "rootDocumentId": root.pk,
            "revision": 1,
            **({"payload": body} if body is not None else {}),
        }
    del payload["title"]
    with pytest.raises(ValueError):
        build_envelope(root.pk, 1, payload=payload, **kwargs)
    for key, value in [
        ("occurred_at", NOW.replace(tzinfo=None)),
        ("correlation_id", "bad"),
        ("event_id", False),
    ]:
        with pytest.raises(ValueError):
            build_envelope(root.pk, 1, payload=None, **(kwargs | {key: value}))
    for invalid in [0, -1, False, 2**63, 1.0, "1"]:
        with pytest.raises(ValueError):
            build_projection(invalid, 1)
        with pytest.raises(ValueError):
            build_envelope(1, invalid, payload=None, **kwargs)


def test_atomic_recording_and_retrieval():
    pk = 42
    correlation = uuid4()
    with record_changes(upserts=[pk], correlation_id=correlation):
        Document.objects.create(pk=pk, title="before")
    original = stored_envelope(pk, 1)
    assert json.loads(original)["correlationId"] == str(correlation)
    with pytest.raises(RuntimeError), transaction.atomic():
        with record_changes(upserts=[pk]):
            Document.objects.filter(pk=pk).update(title="rolled back")
        assert json.loads(stored_envelope(pk, 2))["payload"]["title"] == "rolled back"
        raise RuntimeError
    assert Document.objects.get(pk=pk).title == "before"
    assert not SearchProjectionEvent.objects.filter(revision=2).exists()
    with record_changes(upserts=[pk]):
        Document.objects.filter(pk=pk).update(title="after")
    assert stored_envelope(pk, 1) == original
    assert json.loads(stored_envelope(pk, 2))["payload"]["title"] == "after"
    with pytest.raises(Document.DoesNotExist), record_changes(upserts=[pk, pk + 1]):
        Document.objects.filter(pk=pk).update(title="roll back both")
    assert not SearchProjectionRoot.objects.filter(pk=pk + 1).exists()
    assert Document.objects.get(pk=pk).title == "after"
    assert SearchProjectionEvent.objects.count() == 2


def test_delete_restore_hard_delete_and_merge():
    root = Document.objects.create()
    pk = root.pk
    with record_changes(deletes=[pk]):
        root.delete()
    with record_changes(upserts=[pk]):
        root.restore(strict=False)
    assert json.loads(stored_envelope(pk, 2))["payload"]["rootDocumentId"] == pk
    with record_changes(deletes=[pk]):
        root.hard_delete()
    assert not Document.global_objects.filter(pk=pk).exists()
    assert SearchProjectionRoot.objects.filter(pk=pk).exists()
    assert list(
        SearchProjectionEvent.objects.filter(root_id=pk)
        .order_by("revision")
        .values_list("deleted", flat=True),
    ) == [True, False, True]
    other = Document.objects.create()
    merged = Document.objects.create(content="merged")
    with record_changes(upserts=[other.pk], deletes=[merged.pk]):
        Document.objects.filter(pk=merged.pk).update(root_document=other)
    assert (
        json.loads(stored_envelope(other.pk, 1))["payload"]["effectiveContentVersionId"]
        == merged.pk
    )
    assert "payload" not in json.loads(stored_envelope(merged.pk, 1))
    with (
        pytest.raises(ValueError, match="eligible"),
        record_changes(deletes=[other.pk]),
    ):
        pass
    with (
        pytest.raises(ValueError, match="Unknown"),
        record_changes(deletes=[other.pk + 200]),
    ):
        pass


def test_constraints_and_overflow():
    root = Document.objects.create()
    with record_changes(upserts=[root.pk]):
        pass
    event = SearchProjectionEvent.objects.get()
    fields = {
        "root_id": root.pk,
        "revision": 1,
        "event_id": event.event_id,
        "envelope": event.envelope,
        "deleted": False,
    }
    for change in [
        {"event_id": uuid4()},
        {"revision": 2},
        {"revision": 0, "event_id": uuid4()},
    ]:
        with pytest.raises(IntegrityError), transaction.atomic():
            SearchProjectionEvent.objects.create(**(fields | change))
    with pytest.raises(IntegrityError), transaction.atomic():
        SearchProjectionRoot.objects.create(root_id=0)
    with pytest.raises(TypeError):
        event.save()
    with pytest.raises(TypeError):
        SearchProjectionEvent.objects.all().delete()
    # Seed an extreme head directly to exercise allocation at the Int64 boundary.
    last_id = uuid4()
    last = build_envelope(
        root.pk,
        MAX_REVISION,
        payload=build_projection(root.pk, MAX_REVISION),
        event_id=last_id,
        correlation_id=uuid4(),
        occurred_at=NOW,
    )
    SearchProjectionEvent.objects.create(
        **(fields | {"revision": MAX_REVISION, "event_id": last_id, "envelope": last}),
    )
    with pytest.raises(ValueError, match="Int64"), record_changes(upserts=[root.pk]):
        Document.objects.filter(pk=root.pk).update(title="overflow")
    assert Document.objects.get(pk=root.pk).title == ""


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("existing", [False, True])
def test_postgresql_concurrent_writers(existing):
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks and independent connections")
    roots = [Document.objects.create().pk for _ in range(2)]
    if existing:
        with record_changes(upserts=roots):
            pass
    acquired = Event()
    contender = Event()

    def mark_contention(execute, sql, params, many, context):
        # Signal at the statement that must contend with the first writer:
        # PK insertion for a new ledger, SELECT FOR UPDATE for an existing one.
        statement = "SELECT" if existing else "INSERT"
        if sql.startswith(statement) and SearchProjectionRoot._meta.db_table in sql:
            contender.set()
        return execute(sql, params, many, context)

    def writer(order, suffix):
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '10s'")
                with record_changes(upserts=order):
                    if suffix == "a":
                        acquired.set()
                        assert contender.wait(timeout=10)
                    for pk in order:
                        doc = Document.objects.get(pk=pk)
                        doc.title += suffix
                        doc.save()
        finally:
            connections.close_all()

    def second_writer():
        assert acquired.wait(timeout=10)
        with connection.execute_wrapper(mark_contention):
            writer(roots[::-1], "b")

    with ThreadPoolExecutor(max_workers=2) as executor:
        jobs = [executor.submit(writer, roots, "a"), executor.submit(second_writer)]
        for job in jobs:
            job.result(timeout=30)
    for pk in roots:
        first = int(existing) + 1
        one = json.loads(stored_envelope(pk, first))
        two = json.loads(stored_envelope(pk, first + 1))
        assert two["payload"]["title"] == "ab"
        assert two["payload"]["title"].startswith(one["payload"]["title"])
        assert len(one["payload"]["title"]) == 1
        assert UUID(one["eventId"]) != UUID(two["eventId"])


def test_related_rename_and_ordered_multi_root_recording():
    correspondent = Correspondent.objects.create(name="before")
    roots = [Document.objects.create(correspondent=correspondent).pk for _ in range(2)]
    lock_reads = []

    def trace(execute, sql, params, many, context):
        if sql.startswith("SELECT") and SearchProjectionRoot._meta.db_table in sql:
            lock_reads.append(params[0])
        return execute(sql, params, many, context)

    with connection.execute_wrapper(trace), record_changes(upserts=roots[::-1]):
        assert lock_reads == roots
        Correspondent.objects.filter(pk=correspondent.pk).update(name="after")
    events = [json.loads(stored_envelope(pk, 1)) for pk in roots]
    assert all(event["payload"]["correspondent"] == "after" for event in events)
    assert events[0]["correlationId"] == events[1]["correlationId"]
    assert events[0]["eventId"] != events[1]["eventId"]


def test_event_insert_failure_rolls_back_source_and_ledger(monkeypatch):
    root = Document.objects.create()
    with record_changes(upserts=[root.pk]):
        pass
    existing = SearchProjectionEvent.objects.get()
    monkeypatch.setattr(
        "documents.search_projection.recording.uuid4",
        lambda: existing.event_id,
    )
    other = Document.objects.create()
    with pytest.raises(IntegrityError), record_changes(upserts=[other.pk]):
        Document.objects.filter(pk=other.pk).update(title="rolled back")
    assert not SearchProjectionRoot.objects.filter(pk=other.pk).exists()
    assert Document.objects.get(pk=other.pk).title == ""
    assert stored_envelope(root.pk, 1) == bytes(existing.envelope)


def test_hard_delete_previously_trashed_root_without_a_ledger():
    root = Document.objects.create()
    root.delete()
    pk = root.pk
    with record_changes(deletes=[pk]):
        root.hard_delete()
    assert (
        json.loads(stored_envelope(pk, 1))["eventType"] == "search.document-delete.v1"
    )


def test_utc_conversion_preserves_explicit_offset_and_rejects_time_gaps():
    local = ZoneInfo("America/New_York")
    repeated = datetime(2026, 11, 1, 1, 15, tzinfo=local)
    assert utc_instant(repeated.replace(fold=0)) == "2026-11-01T05:15:00Z"
    assert utc_instant(repeated.replace(fold=1)) == "2026-11-01T06:15:00Z"
    with pytest.raises(ValueError, match="local instant"):
        utc_instant(datetime(2026, 3, 8, 2, 15, tzinfo=local))
