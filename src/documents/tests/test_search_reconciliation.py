import json
from io import StringIO

import pytest
from django.conf import settings
from django.core.management import CommandError
from django.core.management import call_command
from django.db import connection
from django.db import connections
from django.db import transaction

from documents.models import Correspondent
from documents.models import Document
from documents.search_projection import reconciliation
from documents.search_projection_models import SearchProjectionDelivery
from documents.search_projection_models import SearchProjectionEvent

pytestmark = pytest.mark.django_db(transaction=True)


CAPTURING = settings.DATABASES["default"]["ENGINE"].startswith(
    "documents.search_projection",
)
# Without the capture backend, new documents stand for pre-existing ones.
uncaptured = pytest.mark.skipif(CAPTURING, reason="Needs capture to be off")


@pytest.fixture(autouse=True)
def automatic_capture(settings):
    settings.SEARCH_PROJECTION_ENABLED = True


historical = Document.objects.create


def events(root_id):
    return list(
        SearchProjectionEvent.objects.filter(root_id=root_id).order_by("revision"),
    )


def payload(event):
    return json.loads(bytes(event.envelope))["payload"]


@uncaptured
def test_backfills_historical_roots_once_in_bounded_batches():
    first = historical(title="first", checksum="a")
    second = historical(title="second", checksum="b")
    third = historical(title="third", checksum="c")
    historical(title="a version", checksum="d", root_document=first, version_index=1)

    result = reconciliation.reconcile(batch_size=2)

    assert (result.recorded, result.deleted, result.failed) == (3, 0, {})
    assert [payload(events(doc.pk)[0])["title"] for doc in (first, second, third)] == [
        "first",
        "second",
        "third",
    ]
    assert SearchProjectionDelivery.objects.filter(state="pending").count() == 3

    again = reconciliation.reconcile(batch_size=2)

    assert (again.recorded, again.deleted, again.unchanged) == (0, 0, 3)
    assert SearchProjectionEvent.objects.count() == 3


@uncaptured
def test_records_missed_changes_and_tombstones_ineligible_roots():
    changed = historical(title="before", checksum="a")
    trashed = historical(title="trashed", checksum="b")
    never_known = historical(title="never", checksum="c")
    never_known.delete()
    reconciliation.reconcile()
    # Changes that bypassed capture.
    Document.objects.filter(pk=changed.pk).update(title="after")
    trashed.delete()

    result = reconciliation.reconcile()

    assert (result.recorded, result.deleted) == (1, 1)
    assert [event.revision for event in events(changed.pk)] == [1, 2]
    assert payload(events(changed.pk)[-1])["title"] == "after"
    assert [event.deleted for event in events(trashed.pk)] == [False, True]
    assert events(never_known.pk) == []
    assert reconciliation.reconcile().deleted == 0


@uncaptured
def test_one_invalid_document_does_not_stop_the_others(monkeypatch):
    broken = historical(title="broken", checksum="a")
    healthy = historical(title="healthy", checksum="b")
    original = reconciliation.append_event

    def append(pk, **options):
        if pk == broken.pk:
            raise ValueError("private document text")
        return original(pk, **options)

    monkeypatch.setattr(reconciliation, "append_event", append)
    output = StringIO()

    with pytest.raises(CommandError) as failure:
        call_command("search_projection_reconcile", stdout=output)

    assert str(broken.pk) in str(failure.value)
    assert "ValueError" in str(failure.value)
    assert "private document text" not in str(failure.value) + output.getvalue()
    assert len(events(healthy.pk)) == 1


@uncaptured
def test_requires_automatic_capture(settings):
    settings.SEARCH_PROJECTION_ENABLED = False
    historical(title="first", checksum="a")

    with pytest.raises(CommandError, match="automatic capture"):
        call_command("search_projection_reconcile")

    assert not SearchProjectionEvent.objects.exists()


@uncaptured
def test_command_reports_counts():
    historical(title="first", checksum="a")
    output = StringIO()

    call_command("search_projection_reconcile", batch_size=1, stdout=output)

    assert output.getvalue().strip() == "recorded=1 deleted=0 unchanged=0 failed=0"


@uncaptured
def test_postgresql_reconciliation_waits_for_a_writer_holding_the_root():
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL row locks")
    from concurrent.futures import ThreadPoolExecutor

    from documents.search_projection_models import SearchProjectionRoot

    doc = historical(
        title="old",
        checksum="a",
        correspondent=Correspondent.objects.create(name="c"),
    )
    reconciliation.reconcile()

    def run():
        try:
            return reconciliation.reconcile()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            SearchProjectionRoot.objects.select_for_update().get(pk=doc.pk)
            Document.objects.filter(pk=doc.pk).update(title="new")
            pending = pool.submit(run)
            with pytest.raises(TimeoutError):
                pending.result(timeout=1)
        result = pending.result(timeout=30)

    # It read the committed state only after the writer released the root.
    assert result.recorded == 1
    assert payload(events(doc.pk)[-1])["title"] == "new"


@pytest.mark.skipif(not CAPTURING, reason="Needs the capture backend")
def test_changes_already_captured_are_not_recorded_again():
    doc = Document.objects.create(title="captured", checksum="a")

    result = reconciliation.reconcile()

    assert (result.recorded, result.unchanged, result.failed) == (0, 1, {})
    assert len(events(doc.pk)) == 1
