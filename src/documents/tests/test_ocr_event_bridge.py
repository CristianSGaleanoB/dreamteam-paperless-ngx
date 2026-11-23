import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from django.db import OperationalError
from django.db import transaction

from documents.ocr_bridge_settings import BridgeSettings
from documents.ocr_delivery import DeliveryStore
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_event_bridge import OutcomeConsumer
from documents.ocr_publication import OcrPublisher
from documents.ocr_publication import PublicationOutcome
from documents.ocr_publication import PublicationPolicy
from documents.ocr_transport import OutcomeDelivery
from documents.tests.test_ocr_delivery import CATALOG
from documents.tests.test_ocr_delivery import COMPLETED
from documents.tests.test_ocr_delivery import REQUEST


@pytest.fixture
def options(tmp_path):
    password = tmp_path / "password"
    password.write_text("synthetic-test-only")
    ca = tmp_path / "ca.crt"
    ca.touch()
    return BridgeSettings(
        host="127.0.0.1",
        port=6379,
        username="acl",
        password_file=password,
        ca_file=ca,
        request_stream="test.requests",
        outcome_stream="test.outcomes",
        dead_letter_stream="test.dead",
        group="acl",
        consumer="test-1",
        operation_timeout=1.0,
        reclaim_after_ms=1000,
        batch_size=2,
        maximum_deliveries=3,
        maximum_stream_entries=100,
        poll_seconds=0.01,
        catalog=CATALOG,
    )


def test_bridge_is_off_without_configuration(monkeypatch):
    monkeypatch.delenv("PAPERLESS_OCR_BRIDGE_ENABLED", raising=False)
    assert BridgeSettings.from_environment() is None


@pytest.mark.parametrize(
    "field,value",
    [
        ("port", 0),
        ("batch_size", 0),
        ("operation_timeout", float("nan")),
        ("reclaim_after_ms", 0),
        ("maximum_deliveries", 0),
        ("maximum_stream_entries", 0),
        ("request_stream", "test.outcomes"),
        ("poll_seconds", -1),
        ("username", ""),
        ("consumer", ""),
        ("password_file", Path("/missing-synthetic-password")),
    ],
)
def test_enabled_bridge_requires_valid_explicit_policy(options, field, value):
    with pytest.raises(ValueError, match="BRIDGE_CONFIGURATION"):
        replace(options, **{field: value}).validate()


@pytest.mark.django_db(transaction=True)
def test_receipt_commits_before_ack(options):
    store = DeliveryStore(CATALOG)
    store.register(json.dumps(REQUEST), route_revision="i5-test")
    streams = Mock()
    streams.read.return_value = [OutcomeDelivery("1-0", json.dumps(COMPLETED), 1)]

    def acknowledge(entry):
        assert entry == "1-0"
        assert not transaction.get_connection().in_atomic_block
        assert OcrDeliveryReceipt.objects.filter(disposition="received").count() == 1

    streams.ack.side_effect = acknowledge
    assert OutcomeConsumer(store, streams, options).run_once() == 1
    streams.ack.assert_called_once_with("1-0")
    streams.quarantine.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_failed_commit_never_acknowledges(options):
    store = Mock()
    store.using = "default"
    store.record_receipt.side_effect = OperationalError("synthetic failure")
    streams = Mock()
    streams.read.return_value = [OutcomeDelivery("1-0", json.dumps(COMPLETED), 1)]
    with pytest.raises(OperationalError):
        OutcomeConsumer(store, streams, options).run_once()
    streams.ack.assert_not_called()
    streams.quarantine.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_ack_failure_replay_reuses_durable_receipt(options):
    store = DeliveryStore(CATALOG)
    store.register(json.dumps(REQUEST), route_revision="i5-test")
    streams = Mock()
    streams.read.return_value = [OutcomeDelivery("1-0", json.dumps(COMPLETED), 1)]
    streams.ack.side_effect = [TimeoutError(), None]
    consumer = OutcomeConsumer(store, streams, options)
    with pytest.raises(TimeoutError):
        consumer.run_once()
    assert consumer.run_once() == 1
    assert OcrDeliveryReceipt.objects.filter(disposition="received").count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "kind,reason",
    [
        ("malformed", "MALFORMED_JSON"),
        ("unknown", "UNKNOWN_REQUEST"),
        ("binding", "RESULT_BINDING"),
        ("stale", "STALE_GENERATION"),
        ("exhausted", "DELIVERY_EXHAUSTED"),
    ],
)
def test_invalid_outcomes_commit_payload_free_quarantine_before_dlq_and_ack(
    options,
    kind,
    reason,
):
    store = DeliveryStore(CATALOG)
    store.register(json.dumps(REQUEST), route_revision="i5-test")
    outcome = json.loads(json.dumps(COMPLETED))
    count = 1
    if kind == "unknown":
        outcome["request_id"] = "10000000-0000-4000-8000-000000000099"
    if kind == "binding":
        outcome["correlation_id"] = "10000000-0000-4000-8000-000000000099"
    if kind == "stale":
        request = json.loads(json.dumps(REQUEST))
        request["request_id"] = "10000000-0000-4000-8000-000000000099"
        request["event_id"] = "20000000-0000-4000-8000-000000000099"
        request["attempt_generation"] = 2
        store.register(json.dumps(request), route_revision="i5-test")
        outcome["request_id"] = request["request_id"]
    if kind == "exhausted":
        count = options.maximum_deliveries + 1
    body = "{" if kind == "malformed" else json.dumps(outcome)
    streams = Mock()
    streams.read.return_value = [OutcomeDelivery("1-0", body, count)]
    order = []

    def quarantine(delivery, actual_reason):
        receipt = OcrDeliveryReceipt.objects.get(disposition="quarantined")
        assert receipt.body is None
        assert receipt.reason == reason == actual_reason
        order.append("quarantine")

    streams.quarantine.side_effect = quarantine
    streams.ack.side_effect = lambda _: order.append("ack")
    assert OutcomeConsumer(store, streams, options).run_once() == 1
    assert order == ["quarantine", "ack"]


@pytest.mark.django_db(transaction=True)
def test_failed_dlq_retains_pending_delivery(options):
    store = DeliveryStore(CATALOG)
    streams = Mock()
    streams.read.return_value = [OutcomeDelivery("1-0", "{", 1)]
    streams.quarantine.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        OutcomeConsumer(store, streams, options).run_once()
    assert OcrDeliveryReceipt.objects.filter(disposition="quarantined").count() == 1
    streams.ack.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_duplicate_then_conflicting_terminal_outcome(options):
    store = DeliveryStore(CATALOG)
    store.register(json.dumps(REQUEST), route_revision="i5-test")
    changed = json.loads(json.dumps(COMPLETED))
    changed["payload"]["text"]["value"] = "conflicting synthetic text"
    streams = Mock()
    streams.read.return_value = [
        OutcomeDelivery("1-0", json.dumps(COMPLETED), 1),
        OutcomeDelivery("2-0", json.dumps(COMPLETED), 1),
        OutcomeDelivery("3-0", json.dumps(changed), 1),
    ]
    assert OutcomeConsumer(store, streams, options).run_once() == 3
    assert OcrDeliveryReceipt.objects.filter(disposition="received").count() == 1
    streams.quarantine.assert_called_once()
    assert streams.quarantine.call_args.args[1] == "EVENT_CONFLICT"


@pytest.mark.django_db(transaction=True)
def test_late_outcome_preserves_hold_and_never_runs_legacy(options):
    store = DeliveryStore(CATALOG)
    attempt = store.register(json.dumps(REQUEST), route_revision="i5-test")
    store.hold(attempt.pk, revision=attempt.revision, reason="OPERATOR_HOLD")
    streams = Mock()
    streams.read.return_value = [OutcomeDelivery("1-0", json.dumps(COMPLETED), 1)]
    OutcomeConsumer(store, streams, options).run_once()
    assert store.get(attempt.pk).publication_state == "held"
    assert OcrDeliveryReceipt.objects.filter(disposition="received").count() == 1


@pytest.mark.django_db
def test_consumer_refuses_outer_transaction_before_read(options):
    streams = Mock()
    with pytest.raises(ValueError, match="BRIDGE_TRANSACTION"):
        OutcomeConsumer(DeliveryStore(CATALOG), streams, options).run_once()
    streams.read.assert_not_called()


@pytest.mark.django_db(transaction=True)
def test_unknown_send_uses_existing_immutable_publication_policy():
    store = DeliveryStore(CATALOG)
    streams = Mock()
    streams.send.side_effect = TimeoutError()
    policy = PublicationPolicy(2, 0.5, 5, (0,), 2, 1)
    publisher = OcrPublisher(store, streams, policy)
    raw = json.dumps(REQUEST)
    attempt = publisher.admit(raw, route_revision="i5-test")
    assert publisher.publish(attempt.pk) == PublicationOutcome.EXHAUSTED
    assert [call.args[0] for call in streams.send.call_args_list] == [raw, raw]
    assert store.get(attempt.pk).ever_unknown
