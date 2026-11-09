import hashlib
from datetime import timedelta
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import transaction
from django.utils import timezone

from documents.ocr_delivery import DeliveryConflict
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_g5_connector import G5DjangoConnector
from documents.ocr_g5_connector import G5ReceiptStore
from documents.ocr_g5_connector import configured_connector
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
    store = G5ReceiptStore(CATALOG)
    attempt = store.register_intent(intent, route_revision="g5-connector-v1")
    client = Mock()
    connector = G5DjangoConnector(store, client, enabled=True)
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
        G5DjangoConnector(store, client).dispatch(attempt.pk)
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
    connector = G5DjangoConnector(G5ReceiptStore(CATALOG), client, enabled=True)
    with pytest.raises(DeliveryConflict, match="INTENT_CORRUPT"):
        connector.dispatch(attempt.pk)
    client.call.assert_not_called()
