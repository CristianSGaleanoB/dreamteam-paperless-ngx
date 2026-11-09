"""I4 ↔ I3 coupling: artifact cleanup is authorized only by the receipt journal (G2 1, 2, 7)."""

import json
import threading
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.db import DatabaseError

from documents.ocr_artifact_journal import JournalGuard
from documents.ocr_artifacts import ArtifactVolume
from documents.tests.test_ocr_delivery import COMPLETED
from documents.tests.test_ocr_delivery import REQUEST
from documents.tests.test_ocr_delivery import receive

PDF = b"%PDF-1.7\nsynthetic I4 journal fixture\n%%EOF\n"
NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
GRACE = timedelta(days=7)
RID = REQUEST["request_id"]


@pytest.fixture
def volume(tmp_path):
    root = tmp_path / "artifacts"
    root.mkdir()
    return ArtifactVolume(root)


@pytest.fixture
def store():
    from documents.ocr_delivery import DeliveryStore
    from documents.tests.test_ocr_delivery import CATALOG

    return DeliveryStore(CATALOG)


def finished_namespace(volume):
    """Staged, released and terminally disposed on the artifact side."""
    volume.stage_input(RID, PDF, holder_id="acl-obligation")
    volume.release_hold(RID, "acl-obligation")
    volume.record_disposition(RID, "FailedNoApplication", now=NOW - GRACE * 2)


def sweep(volume):
    [result] = volume.sweep(now=NOW, grace=GRACE, guard=JournalGuard())
    return result.outcome, result.reason


@pytest.mark.django_db
def test_unregistered_attempt_is_a_retained_orphan(volume):
    finished_namespace(volume)
    assert sweep(volume) == ("retained", "JOURNAL_MISSING")
    assert (volume.root / "ocr" / RID).exists()


@pytest.mark.django_db
def test_in_flight_attempt_retains_despite_terminal_control(volume, store, caplog):
    store.register(json.dumps(REQUEST), route_revision="synthetic-1")
    finished_namespace(volume)
    assert sweep(volume) == ("retained", "JOURNAL_NOT_TERMINAL")
    assert "retained" in caplog.text


@pytest.mark.django_db
def test_terminal_receipt_authorizes_cleanup(volume, store):
    store.register(json.dumps(REQUEST), route_revision="synthetic-1")
    receive(store, json.dumps(COMPLETED))
    finished_namespace(volume)
    assert sweep(volume) == ("deleted", None)
    assert not (volume.root / "ocr" / RID).exists()


@pytest.mark.django_db
def test_duplicate_delivery_keeps_single_terminal_authority(volume, store):
    store.register(json.dumps(REQUEST), route_revision="synthetic-1")
    receive(store, json.dumps(COMPLETED), "1-0")
    receive(store, json.dumps(COMPLETED), "2-0")
    finished_namespace(volume)
    assert sweep(volume) == ("deleted", None)


@pytest.mark.django_db
def test_stale_or_conflicting_outcomes_never_authorize_cleanup(volume, store):
    request = {**REQUEST, "attempt_generation": 2}
    store.register(json.dumps(request), route_revision="synthetic-1")
    assert receive(store, json.dumps(COMPLETED)).reason == "STALE_GENERATION"
    finished_namespace(volume)
    assert sweep(volume) == ("retained", "JOURNAL_NOT_TERMINAL")


@pytest.mark.django_db
def test_tampered_journal_intent_retains(volume, store):
    from documents.ocr_delivery_models import OcrDeliveryAttempt

    store.register(json.dumps(REQUEST), route_revision="synthetic-1")
    receive(store, json.dumps(COMPLETED))
    OcrDeliveryAttempt.objects.filter(pk=RID).update(request_fingerprint="0" * 64)
    finished_namespace(volume)
    assert sweep(volume) == ("retained", "JOURNAL_CORRUPT")


@pytest.mark.django_db
def test_journal_unavailable_fails_closed(volume, monkeypatch):
    finished_namespace(volume)

    def unavailable(*args, **kwargs):
        raise DatabaseError("simulated outage")

    monkeypatch.setattr(JournalGuard, "_attempt", unavailable)
    assert sweep(volume) == ("retained", "JOURNAL_UNAVAILABLE")


@pytest.mark.django_db
def test_guard_runs_before_any_close(volume):
    finished_namespace(volume)
    sweep(volume)
    assert not (volume.root / "ocr-control" / RID / "closed").exists()


@pytest.mark.django_db
def test_journal_state_is_inspectable(volume, store):
    guard = JournalGuard()
    assert guard.state(RID) == "missing"
    store.register(json.dumps(REQUEST), route_revision="synthetic-1")
    assert guard.state(RID) == "in_flight"
    receive(store, json.dumps(COMPLETED))
    assert guard.state(RID) == "terminal"


@pytest.mark.django_db
def test_reconcile_uses_journal_for_inspect_and_sweep(volume, store):
    store.register(json.dumps(REQUEST), route_revision="synthetic-1")
    finished_namespace(volume)
    root = str(volume.root)
    out = StringIO()
    call_command("ocr_reconcile", "inspect", RID, "--root", root, stdout=out)
    assert json.loads(out.getvalue())["journal"] == "in_flight"
    out = StringIO()
    call_command(
        "ocr_reconcile",
        "sweep",
        "--root",
        root,
        "--grace-seconds",
        "0",
        stdout=out,
    )
    assert json.loads(out.getvalue()) == [
        {"request_id": RID, "outcome": "retained", "reason": "JOURNAL_NOT_TERMINAL"},
    ]


@pytest.mark.django_db
def test_reconcile_sweep_deletes_after_terminal_receipt(volume, store):
    store.register(json.dumps(REQUEST), route_revision="synthetic-1")
    receive(store, json.dumps(COMPLETED))
    finished_namespace(volume)
    out = StringIO()
    call_command(
        "ocr_reconcile",
        "sweep",
        "--root",
        str(volume.root),
        "--grace-seconds",
        "0",
        stdout=out,
    )
    assert json.loads(out.getvalue()) == [
        {"request_id": RID, "outcome": "deleted", "reason": None},
    ]


def test_concurrent_sweeps_are_serialized(volume):
    volume.stage_input(RID, PDF, holder_id="o")
    volume.release_hold(RID, "o")
    volume.record_disposition(RID, "Superseded", now=NOW - GRACE * 2)
    results, errors = [], []

    def run():
        try:
            results.extend(volume.sweep(now=NOW, grace=GRACE, guard=lambda rid: None))
        except Exception as error:
            errors.append(error)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert [(r.outcome, r.reason) for r in results] == [("deleted", None)]


@pytest.mark.django_db
def test_reconcile_inspect_reports_unavailable_journal(volume, monkeypatch):
    finished_namespace(volume)

    def unavailable(*args, **kwargs):
        raise DatabaseError("simulated outage")

    monkeypatch.setattr(JournalGuard, "_attempt", unavailable)
    out = StringIO()
    call_command(
        "ocr_reconcile",
        "inspect",
        RID,
        "--root",
        str(volume.root),
        stdout=out,
    )
    assert json.loads(out.getvalue())["journal"] == "unavailable"
