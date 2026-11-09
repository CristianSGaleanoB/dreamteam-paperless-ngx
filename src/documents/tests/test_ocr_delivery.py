import json
import os
import subprocess
import sys
import threading
import time
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import pytest
from django.db import IntegrityError
from django.db import OperationalError
from django.db import connection
from django.db import connections
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from documents.ocr_delivery import ContractError
from documents.ocr_delivery import DeliveryConflict
from documents.ocr_delivery import DeliveryStore
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt

CATALOG = Path(__file__).resolve().parents[3] / "specs/ocr-migration-design/contracts"
EVENTS = json.loads((CATALOG / "vectors/events.v1.json").read_text())
REQUEST = EVENTS[0]["instance"]
COMPLETED = next(
    case["instance"] for case in EVENTS if case["id"] == "ocr-completed-valid"
)
TOKEN = UUID("60000000-0000-4000-8000-000000000001")
IDENTITIES = json.loads((CATALOG / "vectors/identity.v1.json").read_text())["cases"]


@pytest.fixture
def store():
    return DeliveryStore(CATALOG)


@pytest.fixture
def request_body():
    return json.dumps(REQUEST)


@pytest.fixture
def outcome_body():
    return json.dumps(COMPLETED)


def receive(store, raw, entry="1-0"):
    return store.record_receipt(
        raw,
        stream="synthetic.outcomes",
        group="acl",
        entry_id=entry,
    )


@pytest.mark.django_db
def test_registration_retains_exact_identity_and_pending_intent(store, request_body):
    attempt = store.register(request_body, route_revision="synthetic-1")
    assert str(attempt.request_id) == REQUEST["request_id"]
    assert str(attempt.request_event_id) == REQUEST["event_id"]
    assert attempt.request_body == request_body
    assert attempt.publication_state == "pending"
    assert attempt.send_count == 0


@pytest.mark.django_db
def test_conflicting_registration_does_not_overwrite_intent(store, request_body):
    original = store.register(request_body, route_revision="synthetic-1")
    changed = json.loads(request_body)
    changed["correlation_id"] = "30000000-0000-4000-8000-000000000002"
    with pytest.raises(DeliveryConflict, match="REQUEST_CONFLICT"):
        store.register(json.dumps(changed), route_revision="synthetic-1")
    original.refresh_from_db()
    assert original.request_body == request_body


@pytest.mark.parametrize("case", EVENTS, ids=lambda case: case["id"])
def test_canonical_event_vectors(store, case):
    raw = json.dumps(case["instance"])
    if case["valid"]:
        store.catalog.read_event(raw)
    else:
        with pytest.raises(ContractError):
            store.catalog.read_event(raw)


@pytest.mark.django_db
def test_duplicate_registration_and_reopened_store_reuse_one_record(
    store,
    request_body,
):
    first = store.register(request_body, route_revision="synthetic-1")
    second = DeliveryStore(CATALOG).register(request_body, route_revision="synthetic-1")
    assert first.pk == second.pk
    assert OcrDeliveryAttempt.objects.count() == 1
    with pytest.raises(DeliveryConflict):
        store.register(request_body, route_revision="other-route")


@pytest.mark.django_db
def test_event_identity_cannot_bind_another_request(store, request_body):
    store.register(request_body, route_revision="synthetic-1")
    changed = json.loads(request_body)
    changed["request_id"] = "20000000-0000-4000-8000-000000000002"
    with pytest.raises(DeliveryConflict):
        store.register(json.dumps(changed), route_revision="synthetic-1")
    assert OcrDeliveryAttempt.objects.count() == 1


@pytest.mark.django_db
def test_model_save_cannot_rewrite_immutable_intent(store, request_body):
    attempt = store.register(request_body, route_revision="synthetic-1")
    attempt.request_body = "{}"
    with pytest.raises(ValueError, match="IMMUTABLE_REQUEST"):
        attempt.save()
    assert store.get(attempt.pk).request_body == request_body


@pytest.mark.django_db
@pytest.mark.parametrize("purpose", ["authoritative", "compare"])
def test_non_synthetic_purpose_cannot_register(store, request_body, purpose):
    body = json.loads(request_body)
    body["purpose"] = purpose
    with pytest.raises(ContractError, match="UNSUPPORTED_PROFILE"):
        store.register(json.dumps(body), route_revision="synthetic-1")
    assert not OcrDeliveryAttempt.objects.exists()


@pytest.mark.django_db
def test_invalid_options_digest_and_outcome_cannot_register(
    store,
    request_body,
    outcome_body,
):
    body = json.loads(request_body)
    body["options_digest"] = "0" * 64
    for raw in (json.dumps(body), outcome_body):
        with pytest.raises(ContractError, match="UNSUPPORTED_PROFILE"):
            store.register(raw, route_revision="synthetic-1")


@pytest.mark.django_db
@pytest.mark.parametrize("outcome", ["confirmed", "unknown", "rejected"])
def test_publication_reservation_then_classification(store, request_body, outcome):
    attempt = store.register(request_body, route_revision="synthetic-1")
    reserved = store.reserve_publication(attempt.pk, revision=0, publisher_token=TOKEN)
    assert reserved.publication_state == "unknown"
    assert reserved.send_count == 1
    settled = store.record_publication(
        attempt.pk,
        revision=reserved.revision,
        publisher_token=TOKEN,
        outcome=outcome,
    )
    assert settled.publication_state == outcome
    assert settled.ever_unknown == (outcome == "unknown")
    assert settled.ever_confirmed == (outcome == "confirmed")
    assert settled.publisher_token is None


@pytest.mark.django_db
@pytest.mark.parametrize("record_unknown", [True, False])
def test_unknown_or_abandoned_send_survives_later_rejection(
    store,
    request_body,
    record_unknown,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    reserved = store.reserve_publication(attempt.pk, revision=0, publisher_token=TOKEN)
    if record_unknown:
        reserved = store.record_publication(
            attempt.pk,
            revision=reserved.revision,
            publisher_token=TOKEN,
            outcome="unknown",
        )
    restarted = DeliveryStore(CATALOG)
    retried = restarted.reserve_publication(
        attempt.pk,
        revision=reserved.revision,
        publisher_token=TOKEN,
    )
    rejected = restarted.record_publication(
        attempt.pk,
        revision=retried.revision,
        publisher_token=TOKEN,
        outcome="rejected",
    )
    assert rejected.publication_state == "unknown"
    assert rejected.ever_unknown
    assert rejected.send_count == 2
    assert rejected.request_body == request_body


@pytest.mark.django_db
def test_stale_revision_and_wrong_owner_cannot_change_publication(store, request_body):
    attempt = store.register(request_body, route_revision="synthetic-1")
    reserved = store.reserve_publication(attempt.pk, revision=0, publisher_token=TOKEN)
    with pytest.raises(DeliveryConflict):
        store.reserve_publication(attempt.pk, revision=0, publisher_token=TOKEN)
    with pytest.raises(DeliveryConflict):
        store.record_publication(
            attempt.pk,
            revision=reserved.revision,
            publisher_token=UUID(int=2),
            outcome="rejected",
        )
    assert store.get(attempt.pk).revision == reserved.revision


@pytest.mark.django_db
def test_hold_does_not_clear_uncertainty_or_resume_automatically(store, request_body):
    attempt = store.register(request_body, route_revision="synthetic-1")
    attempt = store.reserve_publication(attempt.pk, revision=0, publisher_token=TOKEN)
    attempt = store.record_publication(
        attempt.pk,
        revision=attempt.revision,
        publisher_token=TOKEN,
        outcome="unknown",
    )
    held = store.hold(attempt.pk, revision=attempt.revision, reason="RECOVERY_REQUIRED")
    assert held.ever_unknown
    assert not store.pending_publications(limit=10)
    with pytest.raises(DeliveryConflict):
        store.reserve_publication(
            attempt.pk,
            revision=held.revision,
            publisher_token=TOKEN,
        )


@pytest.mark.django_db
def test_publication_confirmation_is_not_a_recipient_receipt(store, request_body):
    attempt = store.register(request_body, route_revision="synthetic-1")
    attempt = store.reserve_publication(attempt.pk, revision=0, publisher_token=TOKEN)
    confirmed = store.record_publication(
        attempt.pk,
        revision=attempt.revision,
        publisher_token=TOKEN,
        outcome="confirmed",
    )
    assert not OcrDeliveryReceipt.objects.exists()
    with pytest.raises(DeliveryConflict):
        store.reserve_publication(
            attempt.pk,
            revision=confirmed.revision,
            publisher_token=TOKEN,
        )


@pytest.mark.django_db
def test_receipt_is_durable_and_deduplicates_new_transport_entries(
    store,
    request_body,
    outcome_body,
):
    store.register(request_body, route_revision="synthetic-1")
    receipt = receive(store, outcome_body)
    duplicate = receive(DeliveryStore(CATALOG), outcome_body, "2-0")
    assert receipt.pk == duplicate.pk
    assert receipt.body == outcome_body
    assert receipt.disposition == "received"
    assert OcrDeliveryReceipt.objects.count() == 1
    with pytest.raises(ValueError, match="IMMUTABLE_RECEIPT"):
        receipt.save()
    with pytest.raises(ProtectedError):
        OcrDeliveryAttempt.objects.get().delete()


@pytest.mark.django_db
def test_conflicting_event_and_terminal_do_not_replace_original(
    store,
    request_body,
    outcome_body,
):
    store.register(request_body, route_revision="synthetic-1")
    receipt = receive(store, outcome_body)
    body = json.loads(outcome_body)
    body["payload"]["text"]["value"] = "different synthetic result"
    conflict = receive(store, json.dumps(body), "2-0")
    assert conflict.reason == "EVENT_CONFLICT"
    body["event_id"] = "50000000-0000-4000-8000-000000000002"
    terminal = receive(store, json.dumps(body), "3-0")
    assert terminal.reason == "TERMINAL_CONFLICT"
    receipt.refresh_from_db()
    assert receipt.body == outcome_body
    for quarantined in (conflict, terminal):
        assert quarantined.body is None
        assert quarantined.event_id is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    "field",
    [
        "correlation_id",
        "causation_id",
        "options_digest",
        "checksum",
        "target",
        "profile",
        "purpose",
        "attempt_generation",
    ],
)
def test_outcome_binding_is_required(store, request_body, outcome_body, field):
    store.register(request_body, route_revision="synthetic-1")
    body = json.loads(outcome_body)
    replacements = {
        "correlation_id": "30000000-0000-4000-8000-000000000002",
        "causation_id": "10000000-0000-4000-8000-000000000002",
        "options_digest": "0" * 64,
        "checksum": {**body["checksum"], "digest": "0" * 64},
        "target": {"document_id": "18", "document_version": "row:18:index:root"},
        "profile": {**body["profile"], "revision": 2},
        "purpose": "compare",
        "attempt_generation": 2,
    }
    body[field] = replacements[field]
    receipt = receive(store, json.dumps(body))
    assert receipt.disposition == "quarantined"
    assert receipt.reason == "RESULT_BINDING"
    assert receipt.body is None


@pytest.mark.django_db
def test_stale_generation_and_unknown_request_are_quarantined(
    store,
    request_body,
    outcome_body,
):
    request = json.loads(request_body)
    request["attempt_generation"] = 2
    store.register(json.dumps(request), route_revision="synthetic-1")
    assert receive(store, outcome_body).reason == "STALE_GENERATION"
    outcome = json.loads(outcome_body)
    outcome["request_id"] = "20000000-0000-4000-8000-000000000002"
    assert receive(store, json.dumps(outcome), "2-0").reason == "UNKNOWN_REQUEST"


@pytest.mark.django_db
def test_malformed_quarantine_is_payload_free_and_idempotent(store):
    raw = '{"untrusted": "synthetic-private-marker"'
    receipt = receive(store, raw)
    assert receive(store, raw).pk == receipt.pk
    assert receipt.body is None
    assert receipt.event_id is None
    assert receipt.attempt_id is None
    assert receipt.reason == "MALFORMED_JSON"
    assert "synthetic-private-marker" not in str(receipt.__dict__)


@pytest.mark.django_db
def test_receipt_commit_failure_keeps_attempt_unchanged(
    store,
    request_body,
    outcome_body,
    monkeypatch,
):
    attempt = store.register(request_body, route_revision="synthetic-1")

    def fail(*args, **kwargs):
        raise RuntimeError("injected persistence failure")

    monkeypatch.setattr(OcrDeliveryReceipt, "save", fail)
    with pytest.raises(RuntimeError):
        receive(store, outcome_body)
    assert not OcrDeliveryReceipt.objects.exists()
    assert store.get(attempt.pk).revision == 0


@pytest.mark.django_db
def test_receipt_fences_late_publication_confirmation(
    store,
    request_body,
    outcome_body,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    reserved = store.reserve_publication(attempt.pk, revision=0, publisher_token=TOKEN)
    receive(store, outcome_body)
    with pytest.raises(DeliveryConflict):
        store.record_publication(
            attempt.pk,
            revision=reserved.revision,
            publisher_token=TOKEN,
            outcome="rejected",
        )
    assert store.get(attempt.pk).publication_state == "confirmed"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "changes",
    [
        {"generation": 0},
        {"generation": 9007199254740992},
        {"publication_state": "applied"},
        {"ever_confirmed": True},
        {"send_count": -1},
        {"revision": -1},
    ],
)
def test_attempt_database_constraints(store, request_body, changes):
    attempt = store.register(request_body, route_revision="synthetic-1")
    with pytest.raises(IntegrityError), transaction.atomic():
        OcrDeliveryAttempt.objects.filter(pk=attempt.pk).update(**changes)


@pytest.mark.django_db
def test_database_rejects_second_terminal_and_malformed_receipt(
    store,
    request_body,
    outcome_body,
):
    store.register(request_body, route_revision="synthetic-1")
    receipt = receive(store, outcome_body)
    fields = {
        field.name: getattr(receipt, field.name)
        for field in receipt._meta.fields
        if field.name not in {"id", "event_id", "entry_id"}
    }
    with pytest.raises(IntegrityError), transaction.atomic():
        OcrDeliveryReceipt.objects.create(
            **fields,
            event_id=UUID(int=2),
            entry_id="2-0",
        )
    with pytest.raises(IntegrityError), transaction.atomic():
        OcrDeliveryReceipt.objects.filter(pk=receipt.pk).update(body=None)


@pytest.mark.parametrize("limit", [0, -1, True, None])
def test_pending_batch_requires_a_small_positive_integer(store, limit):
    with pytest.raises(ValueError, match="BATCH_LIMIT"):
        store.pending_publications(limit=limit)


def test_fresh_process_recovery_uses_durable_original_identity(
    tmp_path,
    request_body,
    outcome_body,
):
    fixture = tmp_path / "events.json"
    fixture.write_text(json.dumps([request_body, outcome_body]))
    script = """
import json, os, sys
from pathlib import Path
from uuid import UUID
from django.conf import settings
settings.configure(INSTALLED_APPS=[], DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": sys.argv[1]}}, USE_TZ=True, DEFAULT_AUTO_FIELD="django.db.models.AutoField")
import django
django.setup()
from django.db import connection
from documents.ocr_delivery import DeliveryStore
from documents.ocr_delivery_models import OcrDeliveryAttempt, OcrDeliveryReceipt
request, outcome = json.loads(Path(sys.argv[3]).read_text())
store = DeliveryStore(Path(sys.argv[2]))
key = json.loads(request)["request_id"]
token = UUID("60000000-0000-4000-8000-000000000001")
if sys.argv[4] == "seed":
    with connection.schema_editor() as editor:
        editor.create_model(OcrDeliveryAttempt)
        editor.create_model(OcrDeliveryReceipt)
    store.register(request, route_revision="synthetic-1")
    store.reserve_publication(key, revision=0, publisher_token=token)
    os._exit(0)
else:
    attempt = store.get(key)
    assert attempt.request_body == request
    assert attempt.send_count == 1
    receipt = store.record_receipt(outcome, stream="synthetic.outcomes", group="acl", entry_id="1-0")
    duplicate = store.record_receipt(outcome, stream="synthetic.outcomes", group="acl", entry_id="2-0")
    assert receipt.pk == duplicate.pk
    assert OcrDeliveryReceipt.objects.count() == 1
    assert store.get(key).publication_state == "confirmed"
connection.close()
"""
    for stage in ("seed", "recover", "restart"):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                script,
                str(tmp_path / "delivery.sqlite3"),
                str(CATALOG),
                str(fixture),
                stage,
            ],
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("case", IDENTITIES, ids=lambda case: case["id"])
def test_canonical_identity_vectors(store, case):
    value = json.loads(
        json.dumps(case["instance"]),
        parse_int=Decimal,
        parse_float=Decimal,
    )
    schema = "urn:sd6:ocr:definitions:v1#/$defs/" + case["definition"]
    if case["valid"]:
        store.catalog.validate_schema(schema, value)
    else:
        with pytest.raises(ContractError):
            store.catalog.validate_schema(schema, value)


def test_missing_catalog_fails_closed(tmp_path):
    with pytest.raises(ContractError, match="CATALOG_INCOMPLETE"):
        DeliveryStore(tmp_path)


@pytest.mark.parametrize("depth", [65, 400])
def test_deep_json_is_a_safe_contract_error(store, depth):
    with pytest.raises(ContractError, match="MALFORMED_JSON"):
        store.catalog.read_event("[" * depth + "0" + "]" * depth)


def test_oversized_event_is_rejected_before_parsing(store):
    with pytest.raises(ContractError, match="EVENT_TOO_LARGE"):
        store.catalog.read_event(" " * 65537)


@pytest.mark.django_db
def test_late_receipt_does_not_release_an_explicit_hold(
    store,
    request_body,
    outcome_body,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    store.hold(attempt.pk, revision=0, reason="RECOVERY_REQUIRED")
    receive(store, outcome_body)
    recovered = store.get(attempt.pk)
    assert recovered.publication_state == "held"
    assert recovered.hold_reason == "RECOVERY_REQUIRED"
    assert recovered.ever_confirmed


@pytest.mark.django_db
def test_intent_corruption_never_accepts_a_receipt(store, request_body, outcome_body):
    attempt = store.register(request_body, route_revision="synthetic-1")
    OcrDeliveryAttempt.objects.filter(pk=attempt.pk).update(
        request_fingerprint="0" * 64,
    )
    with pytest.raises(DeliveryConflict, match="INTENT_CORRUPT"):
        receive(store, outcome_body)
    assert not OcrDeliveryReceipt.objects.exists()


@pytest.mark.django_db
def test_failed_outcome_is_a_receipt_without_document_effects(store, request_body):
    store.register(request_body, route_revision="synthetic-1")
    body = next(case["instance"] for case in EVENTS if case["id"] == "ocr-failed-valid")
    receipt = receive(store, json.dumps(body))
    assert receipt.disposition == "received"
    from documents.models import Document

    assert not Document.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "raw",
    [
        "{",
        '{"event_type": "OcrFailed", "event_type": "OcrCompleted"}',
        "[]",
        "1",
        "NaN",
        '"\\ud800"',
    ],
)
def test_invalid_json_never_creates_an_intent(store, raw):
    with pytest.raises(ContractError):
        store.register(raw, route_revision="synthetic-1")
    assert not OcrDeliveryAttempt.objects.exists()


@pytest.mark.django_db
def test_integral_numeric_generation_is_supported(store, request_body):
    raw = request_body.replace('"attempt_generation": 1', '"attempt_generation": 1.0')
    assert store.register(raw, route_revision="synthetic-1").generation == 1


@pytest.mark.django_db
def test_storage_failures_are_not_relabelled_as_receipts(
    store,
    request_body,
    outcome_body,
    monkeypatch,
):
    store.register(request_body, route_revision="synthetic-1")

    def unavailable(*args, **kwargs):
        raise OperationalError("injected database unavailable")

    monkeypatch.setattr(
        OcrDeliveryReceipt.objects.__class__,
        "get_queryset",
        unavailable,
    )
    with pytest.raises(OperationalError):
        receive(store, outcome_body)


@pytest.mark.django_db
def test_integration_models_create_no_document_permissions():
    from django.contrib.auth.models import Permission
    from django.contrib.contenttypes.models import ContentType

    for model in (OcrDeliveryAttempt, OcrDeliveryReceipt):
        content_type = ContentType.objects.get_for_model(model)
        assert not Permission.objects.filter(content_type=content_type).exists()


@pytest.mark.django_db
def test_synthetic_receipt_rejects_real_processor_and_wrong_outputs(
    store,
    request_body,
    outcome_body,
):
    store.register(request_body, route_revision="synthetic-1")
    body = json.loads(outcome_body)
    body["payload"]["processor_kind"] = "ocr"
    assert receive(store, json.dumps(body)).reason == "PROCESSOR_KIND"
    body["payload"]["processor_kind"] = "synthetic"
    body["payload"]["archive"] = {
        "present": True,
        "artifact": {
            "artifact_id": "40000000-0000-4000-8000-000000000002",
            "role": "working_archive",
            "media_type": "application/pdf",
            "byte_length": 1,
            "digest": "a" * 64,
        },
    }
    assert receive(store, json.dumps(body), "2-0").reason == "OUTPUT_INTENT"


@pytest.mark.django_db
def test_pending_reads_are_bounded_and_exclude_uncertain_intents(store, request_body):
    first = store.register(request_body, route_revision="synthetic-1")
    body = json.loads(request_body)
    body["request_id"] = "20000000-0000-4000-8000-000000000002"
    body["event_id"] = "10000000-0000-4000-8000-000000000002"
    second = store.register(json.dumps(body), route_revision="synthetic-1")
    assert len(store.pending_publications(limit=1)) == 1
    store.reserve_publication(first.pk, revision=0, publisher_token=TOKEN)
    assert [attempt.pk for attempt in store.pending_publications(limit=5)] == [
        second.pk,
    ]


postgres_only = pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="requires PostgreSQL row locks and concurrent connections",
)


def _wait_for_lock_wait(thread, outcome):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and thread.is_alive():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'",
            )
            if cursor.fetchone()[0] >= 1:
                return
        time.sleep(0.05)
    pytest.fail(f"contender never waited on a database lock: {outcome!r}")


def _race(holder, contender):
    outcome = {}

    def run():
        try:
            outcome["value"] = contender()
        except Exception as error:
            outcome["error"] = error
        finally:
            connections.close_all()

    thread = threading.Thread(target=run)
    with transaction.atomic():
        held = holder()
        thread.start()
        _wait_for_lock_wait(thread, outcome)
    thread.join(timeout=20)
    assert not thread.is_alive()
    return held, outcome


def _recovery(store, attempt, *, operation_id=TOKEN, expires_at=None):
    return store.authorize_recovery(
        attempt.pk,
        revision=attempt.revision,
        operation_id=operation_id,
        additional_sends=2,
        expires_at=expires_at or timezone.now() + timedelta(minutes=1),
        send_timeout_seconds=1.0,
        retry_jitter_caps_seconds=(0.0,),
    )


@postgres_only
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("identical", [True, False])
def test_postgres_recovery_authorization_has_one_durable_allowance(
    store,
    request_body,
    identical,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    attempt = store.hold(attempt.pk, revision=0, reason="PUBLICATION_DEADLINE")
    expiry = timezone.now() + timedelta(minutes=1)
    winner, contender = _race(
        lambda: _recovery(store, attempt, expires_at=expiry),
        lambda: _recovery(
            store,
            attempt,
            expires_at=expiry,
            operation_id=TOKEN if identical else UUID(int=9),
        ),
    )
    if identical:
        assert contender.get("error") is None
        assert contender["value"].recovery_metadata == winner.recovery_metadata
    else:
        assert str(contender.get("error")) == "RECOVERY_CONFLICT"
    assert store.get(attempt.pk).revision == winner.revision


@postgres_only
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("local_first", [True, False])
def test_postgres_local_selection_and_publication_are_exclusive(
    store,
    request_body,
    local_first,
):
    attempt = store.register(request_body, route_revision="synthetic-1")

    def local():
        return store.select_local(attempt.pk, revision=0, operation_id=TOKEN)

    def remote():
        return store.reserve_publication(attempt.pk, revision=0, publisher_token=TOKEN)

    _, contender = _race(
        local if local_first else remote,
        remote if local_first else local,
    )
    assert isinstance(contender.get("error"), DeliveryConflict)
    stored = store.get(attempt.pk)
    assert stored.send_count == (0 if local_first else 1)
    assert bool(stored.recovery_metadata) is local_first


@postgres_only
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("local_first", [True, False])
def test_postgres_local_selection_and_recovery_are_exclusive(
    store,
    request_body,
    local_first,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    attempt = store.hold(attempt.pk, revision=0, reason="PUBLICATION_DEADLINE")

    def local():
        return store.select_local(
            attempt.pk,
            revision=attempt.revision,
            operation_id=TOKEN,
        )

    def remote():
        return _recovery(store, attempt)

    _, contender = _race(
        local if local_first else remote,
        remote if local_first else local,
    )
    assert isinstance(contender.get("error"), DeliveryConflict)
    stored = store.get(attempt.pk)
    assert stored.send_count == 0
    assert ("local_selection" in stored.recovery_metadata) is local_first


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_postgres_recovery_reservations_cannot_double_consume(store, request_body):
    attempt = store.register(request_body, route_revision="synthetic-1")
    attempt = store.hold(attempt.pk, revision=0, reason="PUBLICATION_DEADLINE")
    authorized = _recovery(store, attempt)

    def reserve(token):
        return store.reserve_publication(
            attempt.pk,
            revision=authorized.revision,
            publisher_token=token,
            lease_until=timezone.now() + timedelta(seconds=0.5),
            recovery_operation_id=TOKEN,
        )

    _, contender = _race(lambda: reserve(TOKEN), lambda: reserve(UUID(int=9)))
    assert isinstance(contender.get("error"), DeliveryConflict)
    assert store.get(attempt.pk).send_count == 1


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_postgres_receipt_wins_against_recovery_authorization(
    store,
    request_body,
    outcome_body,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    attempt = store.hold(attempt.pk, revision=0, reason="PUBLICATION_DEADLINE")
    _, contender = _race(
        lambda: receive(store, outcome_body),
        lambda: _recovery(store, attempt),
    )
    assert isinstance(contender.get("error"), DeliveryConflict)
    assert store.get(attempt.pk).recovery_metadata == {}


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_postgres_fresh_processes_preserve_recovery_allowance(request_body):
    script = """
import json, os, sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID
import django
django.setup()
from documents.ocr_delivery import DeliveryStore
from documents.ocr_publication import OcrPublisher, PublicationPolicy
store=DeliveryStore(Path(sys.argv[1]))
body=sys.argv[2]
key=json.loads(body)["request_id"]
operation=UUID("70000000-0000-4000-8000-000000000001")
seed_time=datetime(2026,1,1,tzinfo=UTC)
if sys.argv[3]=="seed":
    attempt=store.register(body,route_revision="synthetic-1")
    attempt=store.hold(key,revision=0,reason="PUBLICATION_DEADLINE")
    attempt=store.authorize_recovery(key,revision=attempt.revision,operation_id=operation,
        additional_sends=2,expires_at=seed_time+timedelta(seconds=60),
        send_timeout_seconds=1.0,retry_jitter_caps_seconds=(0.0,),now=seed_time)
    store.reserve_publication(key,revision=attempt.revision,publisher_token=operation,
        lease_until=seed_time+timedelta(seconds=1),recovery_operation_id=operation,now=seed_time)
    os._exit(0)
attempt=store.get(key)
metadata=attempt.recovery_metadata
class Transport:
    def send(self,body,*,timeout):
        assert body==attempt.request_body
policy=PublicationPolicy(maximum_sends=1,send_timeout_seconds=1.0,deadline_seconds=2.0,
    retry_jitter_caps_seconds=(),circuit_failure_threshold=1,circuit_cooldown_seconds=1.0)
publisher=OcrPublisher(store,Transport(),policy,clock=lambda: seed_time+timedelta(seconds=2))
assert publisher.resume(limit=10)=={}
assert publisher.recover(UUID(key),operation_id=operation).value=="confirmed"
stored=store.get(key)
assert stored.send_count==2 and stored.ever_unknown
assert stored.recovery_metadata==metadata
print(json.dumps(metadata,sort_keys=True))
"""
    environment = {**os.environ, "PAPERLESS_DBNAME": connection.settings_dict["NAME"]}
    outputs = []
    for stage in ("seed", "recover", "restart"):
        result = subprocess.run(
            [sys.executable, "-B", "-c", script, str(CATALOG), request_body, stage],
            cwd=Path(__file__).resolve().parents[2],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        outputs.append(result.stdout)
    assert outputs[1] == outputs[2]
    assert OcrDeliveryAttempt.objects.get().send_count == 2


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_reservation_has_one_winner(store, request_body):
    key = store.register(request_body, route_revision="synthetic-1").pk
    other = UUID("60000000-0000-4000-8000-000000000002")
    _, contender = _race(
        lambda: store.reserve_publication(key, revision=0, publisher_token=TOKEN),
        lambda: store.reserve_publication(key, revision=0, publisher_token=other),
    )
    assert isinstance(contender.get("error"), DeliveryConflict)
    assert str(contender["error"]) == "PUBLICATION_CONFLICT"
    attempt = store.get(key)
    assert (attempt.send_count, attempt.revision) == (1, 1)
    assert attempt.publisher_token == TOKEN


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_registration_is_idempotent_or_conflicts(
    store,
    request_body,
):
    held, contender = _race(
        lambda: store.register(request_body, route_revision="synthetic-1"),
        lambda: store.register(request_body, route_revision="synthetic-1"),
    )
    assert contender.get("error") is None
    assert contender["value"].pk == held.pk
    OcrDeliveryAttempt.objects.all().delete()

    changed = json.loads(request_body)
    changed["request_id"] = "20000000-0000-4000-8000-000000000002"
    _, contender = _race(
        lambda: store.register(request_body, route_revision="synthetic-1"),
        lambda: store.register(json.dumps(changed), route_revision="synthetic-1"),
    )
    assert isinstance(contender.get("error"), DeliveryConflict)
    assert OcrDeliveryAttempt.objects.count() == 1


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_postgres_concurrent_redelivery_keeps_one_receipt(
    store,
    request_body,
    outcome_body,
):
    store.register(request_body, route_revision="synthetic-1")
    held, duplicate = _race(
        lambda: receive(store, outcome_body, "1-0"),
        lambda: receive(store, outcome_body, "2-0"),
    )
    assert duplicate["value"].pk == held.pk
    changed = json.loads(outcome_body)
    changed["payload"]["text"]["value"] = "different synthetic result"
    _, conflict = _race(
        lambda: OcrDeliveryAttempt.objects.select_for_update().get(),
        lambda: receive(store, json.dumps(changed), "3-0"),
    )
    assert conflict["value"].reason == "EVENT_CONFLICT"
    assert OcrDeliveryReceipt.objects.filter(disposition="received").count() == 1
    assert store.get(REQUEST["request_id"]).publication_state == "confirmed"


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_postgres_fresh_processes_recover_original_intent(request_body, outcome_body):
    script = """
import json, os, sys
from pathlib import Path
from uuid import UUID
import django
django.setup()
from documents.ocr_delivery import DeliveryStore
request, outcome = sys.argv[2], sys.argv[3]
store = DeliveryStore(Path(sys.argv[1]))
key = json.loads(request)["request_id"]
if sys.argv[4] == "seed":
    store.register(request, route_revision="synthetic-1")
    store.reserve_publication(
        key, revision=0, publisher_token=UUID("60000000-0000-4000-8000-000000000001"),
    )
    os._exit(0)
attempt = store.get(key)
assert attempt.request_body == request and attempt.send_count == 1
receipt = store.record_receipt(
    outcome, stream="synthetic.outcomes", group="acl", entry_id=sys.argv[4],
)
print(receipt.pk)
"""
    environment = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "paperless.settings",
        "PAPERLESS_DBNAME": connection.settings_dict["NAME"],
    }
    printed = []
    for stage in ("seed", "1-0", "2-0"):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                script,
                str(CATALOG),
                request_body,
                outcome_body,
                stage,
            ],
            cwd=Path(__file__).resolve().parents[2],
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        printed.append(result.stdout.strip())
    assert printed[1] == printed[2]
    assert OcrDeliveryReceipt.objects.count() == 1
    assert OcrDeliveryAttempt.objects.get().publication_state == "confirmed"


@pytest.mark.django_db
@pytest.mark.parametrize("route_revision", ["", "r" * 129, None, 1])
def test_registration_requires_a_bounded_route_revision(
    store,
    request_body,
    route_revision,
):
    with pytest.raises(ValueError, match="ROUTE_REVISION"):
        store.register(request_body, route_revision=route_revision)
    assert not OcrDeliveryAttempt.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "source",
    [
        {"stream": "", "group": "acl", "entry_id": "1-0"},
        {"stream": "s" * 257, "group": "acl", "entry_id": "1-0"},
        {"stream": "synthetic.outcomes", "group": "", "entry_id": "1-0"},
        {"stream": "synthetic.outcomes", "group": "acl", "entry_id": "e" * 129},
        {"stream": "synthetic.outcomes", "group": "acl", "entry_id": None},
    ],
)
def test_receipt_requires_a_bounded_delivery_source(
    store,
    request_body,
    outcome_body,
    source,
):
    store.register(request_body, route_revision="synthetic-1")
    with pytest.raises(ValueError, match="DELIVERY_SOURCE"):
        store.record_receipt(outcome_body, **source)
    assert not OcrDeliveryReceipt.objects.exists()


@pytest.mark.django_db
def test_request_event_on_the_outcome_stream_is_quarantined(store, request_body):
    store.register(request_body, route_revision="synthetic-1")
    quarantined = receive(store, request_body)
    assert (quarantined.disposition, quarantined.reason) == (
        "quarantined",
        "EVENT_TYPE",
    )
    assert store.get(REQUEST["request_id"]).publication_state == "pending"


@pytest.mark.django_db
@pytest.mark.parametrize("outcome", ["pending", "held", "confirmed-later"])
def test_publication_outcome_must_be_a_send_result(store, request_body, outcome):
    attempt = store.register(request_body, route_revision="synthetic-1")
    store.reserve_publication(attempt.pk, revision=0, publisher_token=TOKEN)
    with pytest.raises(ValueError, match="PUBLICATION_OUTCOME"):
        store.record_publication(
            attempt.pk,
            revision=1,
            publisher_token=TOKEN,
            outcome=outcome,
        )
    assert store.get(attempt.pk).publication_state == "unknown"


@pytest.mark.django_db
@pytest.mark.parametrize("reason", ["", "lower_case", "WITH SPACE", "X" * 81, None])
def test_hold_reason_must_be_a_safe_code(store, request_body, reason):
    attempt = store.register(request_body, route_revision="synthetic-1")
    with pytest.raises(ValueError, match="SAFE_REASON"):
        store.hold(attempt.pk, revision=0, reason=reason)
    assert store.get(attempt.pk).publication_state == "pending"


@postgres_only
@pytest.mark.django_db(transaction=True)
def test_postgres_event_id_reused_by_another_request_is_quarantined(
    store,
    request_body,
    outcome_body,
):
    store.register(request_body, route_revision="synthetic-1")
    other_request = json.loads(request_body)
    other_request["request_id"] = "20000000-0000-4000-8000-000000000002"
    other_request["event_id"] = "10000000-0000-4000-8000-000000000002"
    store.register(json.dumps(other_request), route_revision="synthetic-1")
    reused = json.loads(outcome_body)
    reused["request_id"] = other_request["request_id"]
    reused["causation_id"] = other_request["event_id"]
    held, contender = _race(
        lambda: receive(store, outcome_body, "1-0"),
        lambda: receive(store, json.dumps(reused), "2-0"),
    )
    assert held.disposition == "received"
    assert contender["value"].reason == "EVENT_CONFLICT"
    assert OcrDeliveryReceipt.objects.filter(disposition="received").count() == 1
    assert store.get(other_request["request_id"]).publication_state == "pending"
