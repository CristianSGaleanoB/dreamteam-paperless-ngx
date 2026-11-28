import hashlib
import io
import json
from datetime import timedelta
from unittest.mock import Mock
from urllib.error import HTTPError
from uuid import uuid4

import pytest
from django.db import transaction
from django.utils import timezone

from documents.ocr_delivery import DeliveryConflict
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_event_connector import OcrConnectorHttpClient
from documents.ocr_event_connector import OcrDeliveryCoordinator
from documents.ocr_event_connector import OcrReceiptStore
from documents.ocr_event_connector import configured_connector
from documents.ocr_event_connector import raise_for_failed_outcome
from documents.tests.test_ocr_delivery import CATALOG

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def lane():
    intent = {
        "context": {
            "event_id": str(uuid4()),
            "request_id": str(uuid4()),
            "correlation_id": str(uuid4()),
            "document_id": "1",
            "attempt_generation": 1,
            "purpose": "compare",
        },
        "snapshot": "{}",
        "input": {},
        "deadline_seconds": 120,
        "admission_expires_at": (timezone.now() + timedelta(seconds=120)).isoformat(),
    }
    store = OcrReceiptStore(CATALOG)
    attempt = store.register_intent(intent, route_revision="g5-connector-v1")
    client = Mock()
    connector = OcrDeliveryCoordinator(store, client, enabled=True)
    return store, attempt, client, connector


def candidate():
    raw = '{"synthetic":"receipt candidate already validated by C#"}'
    return {
        "status": "candidate",
        "body": raw,
        "body_digest": hashlib.sha256(raw.encode()).hexdigest(),
        "event_id": str(uuid4()),
        "disposition": "received",
        "safe_code": None,
        "stream": "g5.outcomes",
        "group": "acl",
        "entry_id": "1-0",
        "confirmation_handle": "opaque",
    }


def test_default_off_has_no_http_or_database_effect(lane, monkeypatch):
    store, attempt, client, _ = lane
    monkeypatch.delenv("PAPERLESS_OCR_G5_CONNECTOR_ENABLED", raising=False)
    assert configured_connector(store) is None
    with pytest.raises(ValueError, match="CONNECTOR_DISABLED"):
        OcrDeliveryCoordinator(store, client).dispatch(attempt.pk)
    client.call.assert_not_called()
    assert store.get(attempt.pk).send_count == 0


def test_dispatch_supplies_committed_reservation_and_preserves_identity(lane):
    store, attempt, client, connector = lane

    def sent(payload):
        saved = store.get(attempt.pk)
        assert saved.send_count == payload["reservation"]["send_count"] == 1
        assert str(saved.publisher_token) == payload["reservation"]["publisher_token"]
        assert saved.publication_state == "unknown"
        return {"status": "confirmed"}

    client.call.side_effect = sent
    assert connector.dispatch(attempt.pk) == "confirmed"
    assert connector.dispatch(attempt.pk) == "confirmed"
    assert client.call.call_count == 1
    assert store.get(attempt.pk).request_body == attempt.request_body


def test_unknown_publication_retains_intent_and_finite_send_budget(lane):
    store, attempt, client, connector = lane
    client.call.side_effect = TimeoutError
    for _ in range(3):
        assert connector.dispatch(attempt.pk) == "unknown"
    assert connector.dispatch(attempt.pk) == "held"
    saved = store.get(attempt.pk)
    assert saved.send_count == 3
    assert saved.publication_state == "held"
    assert saved.hold_reason == "PUBLICATION_EXHAUSTED"
    assert saved.ever_unknown
    assert saved.request_body == attempt.request_body


def test_rejection_is_durable_and_does_not_consume_another_send(lane):
    store, attempt, client, connector = lane
    client.call.return_value = {"status": "rejected", "safe_code": "INPUT_CONTENT"}
    assert connector.dispatch(attempt.pk) == "rejected"
    saved = store.get(attempt.pk)
    evidence = saved.recovery_metadata["g5_publication"]
    assert evidence["safe_code"] == "INPUT_CONTENT"
    assert evidence["no_publication"] is True
    restarted = OcrDeliveryCoordinator(OcrReceiptStore(CATALOG), client, enabled=True)
    assert restarted.dispatch(attempt.pk) == "rejected"
    assert client.call.call_count == 1
    assert restarted.store.get(attempt.pk).send_count == 1


@pytest.mark.parametrize("first", ["timeout", "abandoned_reservation"])
def test_rejection_after_uncertainty_never_proves_nonpublication(lane, first):
    store, attempt, client, connector = lane
    if first == "timeout":
        client.call.side_effect = TimeoutError("private diagnostic")
        assert connector.dispatch(attempt.pk) == "unknown"
    else:
        store.reserve_publication(
            attempt.pk,
            revision=attempt.revision,
            publisher_token=uuid4(),
            lease_until=timezone.now() - timedelta(seconds=1),
        )
    client.call.side_effect = None
    client.call.return_value = {"status": "rejected", "safe_code": "INPUT_CONTENT"}
    assert connector.dispatch(attempt.pk) == "unknown"
    assert (
        store.get(attempt.pk).recovery_metadata["g5_publication"]["no_publication"]
        is False
    )
    assert store.definitive_rejection(store.get(attempt.pk)) is None


@pytest.mark.parametrize("code", [None, "token=private", {"secret": "private"}])
def test_untrusted_rejection_diagnostic_is_replaced_by_stable_code(lane, code):
    store, attempt, client, connector = lane
    client.call.return_value = {"status": "rejected", "safe_code": code}
    assert connector.dispatch(attempt.pk) == "rejected"
    assert (
        store.get(attempt.pk).recovery_metadata["g5_publication"]["safe_code"]
        == "PUBLICATION_REJECTED"
    )


def test_exhaustion_without_rejection_evidence_is_not_proof(lane):
    store, attempt, _, connector = lane
    OcrDeliveryAttempt.objects.filter(pk=attempt.pk).update(
        send_count=1,
        publication_state="held",
        hold_reason="PUBLICATION_EXHAUSTED",
    )
    connector.maximum_sends = 1
    assert connector.dispatch(attempt.pk) == "held"
    assert store.definitive_rejection(store.get(attempt.pk)) is None


def test_new_reservation_invalidates_previous_rejection_proof(lane):
    store, attempt, client, connector = lane
    client.call.return_value = {"status": "rejected", "safe_code": "INPUT_CONTENT"}
    connector.dispatch(attempt.pk)
    saved = store.get(attempt.pk)
    reserved = store.reserve_publication(
        attempt.pk,
        revision=saved.revision,
        publisher_token=uuid4(),
        lease_until=timezone.now() + timedelta(seconds=2),
    )
    assert store.definitive_rejection(reserved) is None


def test_receipt_winning_publication_race_preserves_confirmation(lane):
    store, attempt, client, connector = lane

    def called(payload):
        store.commit_candidate(store.get(attempt.pk), candidate())
        return {"status": "rejected", "safe_code": "INPUT_CONTENT"}

    client.call.side_effect = called
    assert connector.dispatch(attempt.pk) == "confirmed"
    saved = store.get(attempt.pk)
    assert saved.ever_confirmed
    assert store.definitive_rejection(saved) is None
    assert connector.dispatch(attempt.pk) == "confirmed"
    assert OcrDeliveryReceipt.objects.filter(attempt=saved).count() == 1
    assert client.call.call_count == 1


def test_unknown_diagnostic_survives_restart_and_recovery_authorization(lane):
    store, attempt, client, connector = lane
    client.call.side_effect = TimeoutError("private token must never persist")
    connector.maximum_sends = 1
    assert connector.dispatch(attempt.pk) == "unknown"
    saved = store.get(attempt.pk)
    proof = saved.recovery_metadata["g5_publication"]
    assert proof["safe_code"] == "CONNECTOR_CALL_FAILED"
    assert "private" not in json.dumps(proof)
    assert store.resumable_publications(limit=10)[0].pk == attempt.pk
    assert connector.dispatch(attempt.pk) == "held"
    saved = store.get(attempt.pk)
    recovered = store.authorize_recovery(
        attempt.pk,
        revision=saved.revision,
        operation_id=uuid4(),
        additional_sends=1,
        expires_at=timezone.now() + timedelta(seconds=30),
        send_timeout_seconds=2,
        retry_jitter_caps_seconds=(),
    )
    assert recovered.recovery_metadata["g5_publication"] == proof
    assert store.resumable_publications(limit=10) == []
    assert store.definitive_rejection(recovered) is None


def test_later_timeout_preserves_last_acl_rejection_diagnostic(lane):
    store, attempt, client, connector = lane
    client.call.side_effect = [
        TimeoutError(),
        {"status": "rejected", "safe_code": "INPUT_CONTENT"},
        TimeoutError(),
    ]
    assert connector.dispatch(attempt.pk) == "unknown"
    assert connector.dispatch(attempt.pk) == "unknown"
    assert connector.dispatch(attempt.pk) == "unknown"
    proof = store.get(attempt.pk).recovery_metadata["g5_publication"]
    assert proof["safe_code"] == "CONNECTOR_CALL_FAILED"
    assert proof["last_rejection"]["safe_code"] == "INPUT_CONTENT"
    assert proof["last_rejection"]["send_count"] == 2
    assert proof["last_rejection"]["request_fingerprint"] == attempt.request_fingerprint
    assert proof["no_publication"] is False
    assert store.definitive_rejection(store.get(attempt.pk)) is None


def test_confirmation_observes_committed_receipt(lane):
    _, attempt, client, connector = lane
    delivery = candidate()

    def called(payload):
        if payload["operation"] == "receive":
            return delivery
        assert not transaction.get_connection().in_atomic_block
        receipt = OcrDeliveryReceipt.objects.get(pk=payload["receipt"]["receipt_id"])
        assert receipt.body == delivery["body"]
        return {"status": "acknowledged"}

    client.call.side_effect = called
    assert connector.receive(attempt.pk) == "acknowledged"


def test_lost_confirmation_and_reclaimed_handle_reuse_durable_receipt(lane):
    _, attempt, client, connector = lane
    delivery = candidate()
    client.call.side_effect = [
        delivery,
        TimeoutError(),
        delivery,
        {"status": "acknowledged"},
    ]
    with pytest.raises(TimeoutError):
        connector.receive(attempt.pk)
    assert OcrDeliveryReceipt.objects.count() == 1
    assert connector.receive(attempt.pk) == "acknowledged"
    assert OcrDeliveryReceipt.objects.count() == 1


def test_conflicting_terminal_is_retained_without_confirmation(lane):
    _, attempt, client, connector = lane
    delivery = candidate()
    client.call.side_effect = [delivery, {"status": "acknowledged"}, candidate()]
    assert connector.receive(attempt.pk) == "acknowledged"
    with pytest.raises(DeliveryConflict, match="RECEIPT_CONFLICT"):
        connector.receive(attempt.pk)
    assert client.call.call_count == 3
    assert OcrDeliveryReceipt.objects.count() == 1


def test_quarantine_commits_metadata_without_untrusted_body(lane):
    _, attempt, client, connector = lane
    delivery = candidate() | {
        "body": None,
        "event_id": None,
        "disposition": "quarantined",
        "safe_code": "TRUST_SIGNATURE",
    }
    client.call.side_effect = [delivery, {"status": "acknowledged"}]
    assert connector.receive(attempt.pk) == "acknowledged"
    receipt = OcrDeliveryReceipt.objects.get()
    assert receipt.body is None
    assert receipt.producer is None
    assert receipt.reason == "TRUST_SIGNATURE"


def test_receipt_digest_failure_never_confirms(lane):
    _, attempt, client, connector = lane
    client.call.return_value = candidate() | {"body_digest": "0" * 64}
    with pytest.raises(DeliveryConflict, match="RECEIPT_DIGEST"):
        connector.receive(attempt.pk)
    assert not OcrDeliveryReceipt.objects.exists()
    assert client.call.call_count == 1


def test_outer_transaction_cannot_publish_or_confirm_uncommitted_records(lane):
    _, attempt, client, connector = lane
    with transaction.atomic():
        with pytest.raises(DeliveryConflict, match="COMMITTED_TRANSACTIONS"):
            connector.dispatch(attempt.pk)
        with pytest.raises(DeliveryConflict, match="COMMITTED_TRANSACTIONS"):
            connector.receive(attempt.pk)
    client.call.assert_not_called()


def test_reopened_store_preserves_intent_and_detects_corruption(lane):
    _, attempt, client, _ = lane
    OcrDeliveryAttempt.objects.filter(pk=attempt.pk).update(request_body="{}")
    connector = OcrDeliveryCoordinator(OcrReceiptStore(CATALOG), client, enabled=True)
    with pytest.raises(DeliveryConflict, match="INTENT_CORRUPT"):
        connector.dispatch(attempt.pk)
    client.call.assert_not_called()


@pytest.mark.parametrize(
    "body,expected",
    [
        (b'{"error":"APPLICATION_RECEIPT"}', "APPLICATION_RECEIPT"),
        (
            b'{"error":"MATERIALIZATION_RESPONSE_LIMIT"}',
            "MATERIALIZATION_RESPONSE_LIMIT",
        ),
        (b'{"error":"ENGINE_BINDING"}', "ENGINE_BINDING"),
        (b'{"error":"ARTIFACT_SIZE"}', "ARTIFACT_SIZE"),
        (b'{"error":"REPROCESS_REQUEST"}', "REPROCESS_REQUEST"),
        (b'{"error":"SCHEMA_INVALID"}', "SCHEMA_INVALID"),
        (b'{"error":"private-token-do-not-log"}', "CONNECTOR_HTTP_ERROR"),
        (b'{"error":"UNKNOWN_PRIVATE_VALUE"}', "CONNECTOR_HTTP_ERROR"),
        (b'{"error":["private-token-do-not-log"]}', "CONNECTOR_HTTP_ERROR"),
        (b"<html>private-token-do-not-log</html>", "CONNECTOR_HTTP_ERROR"),
        (b"[]", "CONNECTOR_HTTP_ERROR"),
        (
            b'{"error":"ARTIFACT_SIZE","detail":"' + b"x" * 1100 + b'"}',
            "CONNECTOR_HTTP_ERROR",
        ),
    ],
)
def test_acl_http_failure_preserves_only_bounded_known_error_code(
    tmp_path,
    caplog,
    body,
    expected,
):
    client = object.__new__(OcrConnectorHttpClient)
    client.endpoint = "https://acl.invalid/api/ocr/g5/intake"
    client.authority = "https://iam.invalid/realm"
    client.timeout = 2
    client.maximum_response_bytes = 131072
    client.secret_file = tmp_path / "synthetic-secret"
    client.secret_file.write_text("synthetic-secret-do-not-log")
    context = {"request_id": str(uuid4()), "correlation_id": str(uuid4())}
    response = io.BytesIO(body)
    client.opener = Mock()
    client.opener.open.side_effect = [
        io.BytesIO(b'{"access_token":"synthetic-token-do-not-log"}'),
        HTTPError(client.endpoint, 400, "private-reason-do-not-log", {}, response),
    ]
    with pytest.raises(HTTPError, match=expected) as raised:
        client.call({"operation": "materialize", "intent": {"context": context}})
    assert raised.value.code == 400
    assert raised.value.safe_code == expected
    assert response.closed
    assert expected in caplog.text
    assert context["request_id"] in caplog.text
    assert context["correlation_id"] in caplog.text
    assert "materialize" in caplog.text
    assert "do-not-log" not in caplog.text + str(raised.value)
    assert "UNKNOWN_PRIVATE_VALUE" not in caplog.text + str(raised.value)
    assert client.opener.open.call_count == 2


def test_materialization_success_keeps_exact_unicode_text_and_archive(tmp_path):
    client = object.__new__(OcrConnectorHttpClient)
    client.endpoint = "https://acl.invalid/api/ocr/g5/intake"
    client.authority = "https://iam.invalid/realm"
    client.timeout = 2
    client.maximum_response_bytes = 131072
    client.secret_file = tmp_path / "synthetic-secret"
    client.secret_file.write_text("synthetic-secret")
    expected = {
        "status": "materialized",
        "result": {"text": "Invoice café\nTOTAL 123\f", "working_archive": "JVBERi0="},
    }
    client.opener = Mock()
    client.opener.open.side_effect = [
        io.BytesIO(b'{"access_token":"synthetic-token"}'),
        io.BytesIO(json.dumps(expected).encode()),
    ]
    assert (
        client.call(
            {
                "operation": "materialize",
                "intent": {"context": {"correlation_id": str(uuid4())}},
            },
        )
        == expected
    )


@pytest.mark.parametrize(
    "change",
    [
        "request_id",
        "generation",
        "receipt_id",
        "receipt_digest",
        "input_digest",
        "options_digest",
        "category",
        "safe_code",
        "retryable",
        "event_type",
        "event_id",
        "body_digest",
    ],
)
def test_remote_failure_response_cannot_replace_committed_bindings_or_expose_untrusted_codes(
    change,
):
    from types import SimpleNamespace

    from documents.ocr_coordination import CoordinationConflict

    event_id = str(uuid4())
    outcome = {
        "event_id": event_id,
        "event_type": "OcrFailed",
        "options_digest": "a" * 64,
        "payload": {
            "category": "deadline_exceeded",
            "safe_code": "OCR_DEADLINE_EXCEEDED",
            "retryable": False,
        },
    }
    raw = json.dumps(outcome)
    attempt = SimpleNamespace(
        pk=uuid4(),
        generation=1,
        request_body=json.dumps({"input": {"digest": "b" * 64}}),
    )
    receipt = SimpleNamespace(
        pk=7,
        disposition="received",
        event_id=event_id,
        body=raw,
        body_digest=hashlib.sha256(raw.encode()).hexdigest(),
    )
    failure = {
        "request_id": str(attempt.pk),
        "generation": 1,
        "receipt_id": 7,
        "receipt_digest": receipt.body_digest,
        "input_digest": "b" * 64,
        "options_digest": "a" * 64,
        **outcome["payload"],
    }
    if change == "event_type":
        outcome["event_type"] = "OcrCompleted"
        receipt.body = json.dumps(outcome)
        receipt.body_digest = hashlib.sha256(receipt.body.encode()).hexdigest()
        failure["receipt_digest"] = receipt.body_digest
    elif change == "event_id":
        receipt.event_id = str(uuid4())
    elif change == "body_digest":
        receipt.body_digest = "0" * 64
        failure["receipt_digest"] = receipt.body_digest
    else:
        failure[change] = (
            2 if change in {"generation", "receipt_id"} else "private-do-not-log"
        )
    with pytest.raises(CoordinationConflict, match=r"^REMOTE_FAILURE_BINDING$"):
        raise_for_failed_outcome(
            {"status": "failed", "failure": failure},
            attempt,
            receipt,
        )
