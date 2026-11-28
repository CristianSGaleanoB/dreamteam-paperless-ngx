import json

import pytest
from django.conf import settings
from django.db import connection
from django.db import connections
from django.db import transaction

from documents.models import Document
from documents.search_projection.recording import stored_envelope
from documents.search_projection_models import SearchProjectionEvent
from documents.search_projection_models import SearchProjectionRoot
from documents.tests.test_ocr_remote_reprocess import (
    continuation as continuation,  # noqa: PLC0414 -- re-export pytest fixture
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def capture(monkeypatch, settings):
    if settings.SEARCH_PROJECTION_ENABLED:
        return
    if connection.vendor != "sqlite":
        pytest.skip("Enable PostgreSQL capture for lifecycle tests")
    # Single-connection tests exercise commit/savepoint and compiler capture.
    # Real PostgreSQL tests separately verify READ COMMITTED and concurrency.
    from documents.search_projection.postgresql.transactions import CaptureTransactions
    from documents.search_projection.postgresql.writes import CaptureWrite

    db = connections["default"]
    monkeypatch.setattr(
        db,
        "__class__",
        type("TestCaptureConnection", (CaptureTransactions, type(db)), {}),
    )
    monkeypatch.setattr(db, "capture_frames", {None: {}}, raising=False)
    base_compiler = db.ops.compiler

    def compiler(name):
        base = base_compiler(name)
        if name in ("SQLDeleteCompiler", "SQLUpdateCompiler", "SQLInsertCompiler"):
            return type(name, (CaptureWrite, base), {})
        return base

    monkeypatch.setattr(db.ops, "compiler", compiler)
    monkeypatch.setattr(
        "documents.search_projection.lifecycle.coordinate",
        lambda *args: None,
    )
    settings.SEARCH_PROJECTION_ENABLED = True


def test_disabled_document_has_no_coordination():
    if settings.SEARCH_PROJECTION_ENABLED:
        pytest.skip("Checks disabled configuration")
    queries = []

    def trace(execute, sql, params, many, context):
        queries.append(sql.lower())
        return execute(sql, params, many, context)

    with connection.execute_wrapper(trace):
        doc = Document.objects.create(title="before")
        Document.objects.filter(pk=doc.pk).update(title="after")
    assert not any("searchprojection" in sql or "advisory" in sql for sql in queries)
    assert not SearchProjectionRoot.objects.exists()


def test_document_transactions_versions_and_purge(capture):
    with transaction.atomic():
        root = Document.objects.create(title="created")
        version = Document.objects.create(
            root_document=root,
            version_index=1,
            content="OCR",
        )
        Document.objects.filter(pk=root.pk).update(title="final")
        assert not SearchProjectionEvent.objects.exists()

    assert not SearchProjectionRoot.objects.filter(
        pk=version.pk,
    ).exists()
    original = stored_envelope(root.pk, 1)
    assert json.loads(original)["payload"]["effectiveContentVersionId"] == version.pk
    assert json.loads(original)["payload"]["title"] == "final"
    with transaction.atomic():
        with pytest.raises(RuntimeError), transaction.atomic():
            version.delete()
            raise RuntimeError
        root.title = "saved"
        root.save()
    assert (
        json.loads(stored_envelope(root.pk, 2))["payload"]["effectiveContent"] == "OCR"
    )
    version.delete()
    assert (
        json.loads(stored_envelope(root.pk, 3))["payload"]["effectiveContentVersionId"]
        is None
    )
    pk = root.pk
    root.delete()
    root.restore(strict=False)
    root.hard_delete()
    assert [json.loads(stored_envelope(pk, i))["eventType"] for i in (4, 5, 6)] == [
        "search.document-delete.v1",
        "search.document-upsert.v1",
        "search.document-delete.v1",
    ]
    assert stored_envelope(pk, 1) == original
    assert not SearchProjectionEvent.objects.filter(root_id=version.pk).exists()


def test_failed_creation_and_bulk_commit(capture, monkeypatch):
    with pytest.raises(RuntimeError), transaction.atomic():
        Document.objects.create()
        raise RuntimeError
    assert not SearchProjectionEvent.objects.exists()
    docs = Document.objects.bulk_create([Document(), Document()])
    from documents.search_projection import lifecycle

    append = lifecycle.append_event

    def fail_second(pk, **kwargs):
        if pk == docs[1].pk:
            raise ValueError("test failure")
        return append(pk, **kwargs)

    monkeypatch.setattr(lifecycle, "append_event", fail_second)
    for doc in docs:
        doc.title = "rollback"
    with pytest.raises(ValueError, match="test failure"):
        Document.objects.bulk_update(docs, ["title"])
    assert list(Document.objects.values_list("title", flat=True)) == ["", ""]
    assert SearchProjectionEvent.objects.count() == 2


def latest(pk):
    event = SearchProjectionEvent.objects.filter(root_id=pk).latest("revision")
    return json.loads(stored_envelope(pk, event.revision))


def test_owner_and_direct_view_grants_reproject(capture, django_user_model):
    from django.contrib.auth.models import Group
    from guardian.shortcuts import assign_perm
    from guardian.shortcuts import remove_perm

    owner = django_user_model.objects.create_user(username="projection-owner")
    viewer = django_user_model.objects.create_user(username="projection-viewer")
    group = Group.objects.create(name="projection-viewers")
    doc = Document.objects.create(owner=owner)
    assign_perm("view_document", viewer, doc)
    assign_perm("view_document", group, doc)
    payload = latest(doc.pk)["payload"]
    assert payload["ownerId"] == owner.pk
    assert payload["viewerUserIds"] == [viewer.pk]
    assert payload["viewerGroupIds"] == [group.pk]
    with transaction.atomic():
        remove_perm("view_document", viewer, doc)
        Document.objects.filter(pk=doc.pk).update(owner=None)
    payload = latest(doc.pk)["payload"]
    assert payload["ownerId"] is None
    assert payload["viewerUserIds"] == []
    assert payload["viewerGroupIds"] == [group.pk]


def test_shared_metadata_memberships_and_merge(capture, monkeypatch, _search_index):
    from documents import bulk_edit
    from documents.models import Correspondent
    from documents.models import Tag

    monkeypatch.setattr(
        bulk_edit.bulk_update_documents,
        "apply_async",
        lambda **kwargs: None,
    )
    roots = Document.objects.bulk_create(
        [Document(content="first"), Document(content="second")],
    )
    ids = [row.pk for row in roots]
    tag = Tag.objects.create(name="old")
    entity = Correspondent.objects.create(name="Sender")
    bulk_edit.set_correspondent(ids, entity.pk)
    bulk_edit.add_tag(ids, tag.pk)
    with transaction.atomic():
        Tag.objects.filter(pk=tag.pk).update(name="new")
        entity.delete()
    for pk in ids:
        payload = latest(pk)["payload"]
        assert payload["tags"] == ["new"]
        assert payload["correspondent"] is None
    roots[0].tags.clear()
    assert latest(ids[0])["payload"]["tags"] == []
    bulk_edit.merge_as_versions(ids[::-1], root_document_id=ids[0])
    survivor, removed = map(latest, ids)
    assert survivor["payload"]["effectiveContent"] == "second"
    assert survivor["payload"]["effectiveContentVersionId"] == ids[1]
    assert removed["eventType"] == "search.document-delete.v1"
    assert survivor["correlationId"] == removed["correlationId"]


def test_notes_authors_and_field_labels(capture, django_user_model):
    from documents.models import CustomField
    from documents.models import CustomFieldInstance
    from documents.models import Note

    doc = Document.objects.create()
    user = django_user_model.objects.create(username="original")
    note = Note.objects.create(document=doc, user=user, note="note")
    django_user_model.objects.filter(pk=user.pk).update(username="changed")
    assert latest(doc.pk)["payload"]["notes"] == [{"text": "note", "user": "changed"}]
    user.delete()
    assert latest(doc.pk)["payload"]["notes"][0]["user"] is None
    note.refresh_from_db()
    note.delete()
    assert latest(doc.pk)["payload"]["numNotes"] == 0
    note.restore(strict=False)
    assert latest(doc.pk)["payload"]["numNotes"] == 1
    field = CustomField.objects.create(
        name="Choice",
        data_type="select",
        extra_data={"select_options": [{"id": "x", "label": "old"}]},
    )
    instance = CustomFieldInstance.objects.create(
        document=doc,
        field=field,
        value_select="x",
    )
    CustomField.objects.filter(pk=field.pk).update(
        extra_data={"select_options": [{"id": "x", "label": "new"}]},
    )
    assert latest(doc.pk)["payload"]["customFields"] == [
        {"name": "Choice", "value": "new"},
    ]
    instance.delete()
    assert latest(doc.pk)["payload"]["customFields"] == []
    instance.restore(strict=False)
    assert latest(doc.pk)["payload"]["customFields"][0]["value"] == "new"


def test_reprocess_captures_applied_text_and_keeps_legacy_index(capture, continuation):
    from documents import tasks

    doc, _, _, _, backend, _, _ = continuation
    tasks.update_document_content_maybe_archive_file(doc.pk)
    assert latest(doc.pk)["payload"]["effectiveContent"] == "new content"
    backend.add_or_update.assert_called_once()


def test_ocr_direct_creation(capture):
    from django.test import override_settings

    from documents.ocr_coordination_models import OcrMutationTarget

    with override_settings(OCR_G1_ENABLED=True):
        root = Document.objects.create(content="created")
    assert OcrMutationTarget.objects.get(pk=root.pk).phase == "idle"
    assert latest(root.pk)["payload"]["effectiveContent"] == "created"


@pytest.mark.parametrize(
    "scenario",
    [
        "same_root",
        "reverse_bulk",
        "rename_membership",
        "version_update",
        "ocr_owner",
        "permission",
    ],
)
def test_postgres_overlapping_mutations(scenario, django_user_model):
    """Both overlapping transactions must commit without replay."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from django.db.models import F

    from documents.models import Correspondent
    from documents.ocr_coordination import CoordinationStore
    from documents.search_projection.projection import build_projection

    if connection.vendor != "postgresql" or not settings.SEARCH_PROJECTION_ENABLED:
        pytest.skip("Requires enabled PostgreSQL capture")
    viewer = django_user_model.objects.create(username="concurrent-viewer")
    entity = Correspondent.objects.create(name="old")
    first = Document.objects.create(correspondent=entity, page_count=0)
    second = Document.objects.create(page_count=0)
    started, snapshot = Event(), Event()

    def mutate(side):
        if scenario == "reverse_bulk":
            order = [first.pk, second.pk] if side == 0 else [second.pk, first.pk]
            for pk in order:
                Document.objects.filter(pk=pk).update(page_count=F("page_count") + 1)
        elif scenario == "permission" and side == 1:
            from guardian.shortcuts import assign_perm

            assign_perm("view_document", viewer, first)
        elif scenario == "rename_membership":
            if side == 0:
                Correspondent.objects.filter(pk=entity.pk).update(name="new")
            else:
                Document.objects.filter(pk=second.pk).update(correspondent_id=entity.pk)
        elif scenario == "version_update":
            if side == 0:
                Document.objects.filter(pk=second.pk).update(root_document_id=first.pk)
            else:
                Document.objects.filter(pk=second.pk).update(content="version text")
        else:
            if scenario == "ocr_owner" and side == 1:
                CoordinationStore()._targets([first.pk])
            Document.objects.filter(pk=first.pk).update(page_count=F("page_count") + 1)

    def run(side):
        try:
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SHOW transaction_isolation")
                        assert cursor.fetchone() == ("read committed",)
                        cursor.execute("SET LOCAL lock_timeout='5s'")
                    if side == 0:
                        mutate(side)
                        started.set()
                        assert snapshot.wait(10)
                    else:
                        assert started.wait(10)
                        Document.objects.get(pk=first.pk)
                        snapshot.set()
                        mutate(side)
            finally:
                connections.close_all()
        finally:
            started.set()
            snapshot.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(run, i) for i in (0, 1)]
        for job in jobs:
            job.result(timeout=20)
    if scenario == "permission":
        assert latest(first.pk)["payload"]["viewerUserIds"] == [viewer.pk]
    for doc in (first, second):
        doc.refresh_from_db()
        envelope = latest(doc.pk)
        if doc.root_document_id:
            assert envelope["eventType"] == "search.document-delete.v1"
        else:
            assert envelope["payload"] == build_projection(doc.pk, envelope["revision"])
    if scenario in {"same_root", "reverse_bulk", "ocr_owner"}:
        assert first.page_count == 2
    if scenario == "rename_membership":
        assert latest(second.pk)["payload"]["correspondent"] == "new"


def test_capture_rejects_explicit_recording_before_mutation(capture):
    from documents.search_projection.recording import record_changes

    with (
        pytest.raises(RuntimeError, match="automatic capture"),
        record_changes(upserts=[1]),
    ):
        pytest.fail("The explicit mutation must never run")


def test_grant_lifecycle_and_irrelevant_permissions(capture, django_user_model):
    from django.contrib.auth.models import Group
    from guardian.shortcuts import assign_perm
    from guardian.shortcuts import remove_perm

    from documents.models import Tag

    owner = django_user_model.objects.create(username="owner")
    viewer = django_user_model.objects.create(username="viewer")
    group = Group.objects.create(name="readers")
    doc = Document.objects.create(owner=owner)
    assign_perm("view_document", viewer, doc)
    assign_perm("view_document", group, doc)
    head = latest(doc.pk)
    group.user_set.add(viewer)
    group.user_set.remove(viewer)
    assign_perm("change_document", viewer, doc)
    assign_perm("view_tag", viewer, Tag.objects.create(name="other"))
    assert latest(doc.pk) == head
    with pytest.raises(RuntimeError), transaction.atomic():
        remove_perm("view_document", group, doc)
        raise RuntimeError
    assert latest(doc.pk) == head
    remove_perm("view_document", group, doc)
    assert latest(doc.pk)["payload"]["viewerGroupIds"] == []
    assign_perm("view_document", group, doc)
    group.delete()
    assert latest(doc.pk)["payload"]["viewerGroupIds"] == []
    viewer.delete()
    assert latest(doc.pk)["payload"]["viewerUserIds"] == []
    owner.delete()
    assert latest(doc.pk)["payload"]["ownerId"] is None


@pytest.mark.parametrize("first", ["rename", "attach"])
def test_postgres_membership_commit_order(first):
    """Verify both lock acquisition orders using real PostgreSQL contention."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from time import monotonic
    from time import sleep

    from documents.models import Correspondent
    from documents.search_projection.projection import build_projection

    if connection.vendor != "postgresql" or not settings.SEARCH_PROJECTION_ENABLED:
        pytest.skip("Requires enabled PostgreSQL capture")

    sender = Correspondent.objects.create(name="old")
    root = Document.objects.create()

    holder_ready = Event()
    contender_ready = Event()
    release_holder = Event()

    pids = {}
    second = "attach" if first == "rename" else "rename"

    def write(operation, *, holder):
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout='10s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    pids[operation] = cursor.fetchone()[0]

                if not holder:
                    contender_ready.set()

                if operation == "rename":
                    Correspondent.objects.filter(
                        pk=sender.pk,
                    ).update(name="new")
                else:
                    Document.objects.filter(
                        pk=root.pk,
                    ).update(correspondent_id=sender.pk)

                if holder:
                    # Ensure pending FK checks have acquired their locks.
                    with connection.cursor() as cursor:
                        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

                    holder_ready.set()
                    assert release_holder.wait(timeout=20)

        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_job = pool.submit(write, first, holder=True)

        try:
            assert holder_ready.wait(timeout=10)

            second_job = pool.submit(write, second, holder=False)
            assert contender_ready.wait(timeout=10)

            deadline = monotonic() + 5
            blocked = False

            while monotonic() < deadline:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_blocking_pids(%s)",
                        [pids[second]],
                    )
                    blockers = cursor.fetchone()[0]

                if pids[first] in blockers:
                    blocked = True
                    break

                sleep(0.05)

            assert blocked, "Expected real PostgreSQL lock contention"

        finally:
            release_holder.set()

        first_job.result(timeout=20)
        second_job.result(timeout=20)

    root.refresh_from_db()

    assert root.correspondent_id == sender.pk
    assert Correspondent.objects.get(pk=sender.pk).name == "new"

    envelope = latest(root.pk)

    assert envelope["payload"]["correspondent"] == "new"
    assert envelope["payload"] == build_projection(
        root.pk,
        envelope["revision"],
    )

    revisions = list(
        SearchProjectionEvent.objects.filter(root_id=root.pk)
        .order_by("revision")
        .values_list("revision", flat=True),
    )

    if first == "attach":
        assert revisions == [1, 2, 3]
        assert (
            json.loads(
                stored_envelope(root.pk, 2),
            )["payload"]["correspondent"]
            == "old"
        )
    else:
        assert revisions == [1, 2]


def test_postgres_metadata_membership_rediscovery():
    """An attachment committed during a metadata edit must be rediscovered."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from documents.models import CustomField
    from documents.models import CustomFieldInstance
    from documents.search_projection.projection import build_projection

    if connection.vendor != "postgresql" or not settings.SEARCH_PROJECTION_ENABLED:
        pytest.skip("Requires enabled PostgreSQL capture")

    root = Document.objects.create()

    field = CustomField.objects.create(
        name="Choice",
        data_type="select",
        extra_data={
            "select_options": [{"id": "x", "label": "old"}],
        },
    )

    metadata_written = Event()
    allow_commit = Event()

    def edit_metadata():
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout='10s'")

                CustomField.objects.filter(pk=field.pk).update(
                    extra_data={
                        "select_options": [{"id": "x", "label": "new"}],
                    },
                )

                metadata_written.set()
                assert allow_commit.wait(timeout=20)

        finally:
            connections.close_all()

    def attach_field():
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout='10s'")

                CustomFieldInstance.objects.create(
                    document_id=root.pk,
                    field_id=field.pk,
                    value_select="x",
                )

        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        edit_job = pool.submit(edit_metadata)

        try:
            assert metadata_written.wait(timeout=10)

            attach_job = pool.submit(attach_field)
            attach_job.result(timeout=15)

            assert latest(root.pk)["payload"]["customFields"] == [
                {"name": "Choice", "value": "old"},
            ]

        finally:
            allow_commit.set()

        edit_job.result(timeout=20)

    envelope = latest(root.pk)

    assert envelope["revision"] == 3
    assert envelope["payload"]["customFields"] == [
        {"name": "Choice", "value": "new"},
    ]

    assert envelope["payload"] == build_projection(
        root.pk,
        envelope["revision"],
    )
