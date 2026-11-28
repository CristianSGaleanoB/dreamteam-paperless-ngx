from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import transaction

from documents.ocr_delivery import DeliveryConflict
from documents.ocr_event_connector import OcrDeliveryCoordinator
from documents.tests.test_ocr_event_connector import candidate
from documents.tests.test_ocr_event_connector import lane

__all__ = ["lane"]

pytestmark = pytest.mark.django_db(transaction=True)


def ready(lane):
    store, attempt, client, _ = lane
    receipt = store.commit_candidate(attempt, candidate())
    reference = {"synthetic": "opaque reference interpreted only by C#"}
    report = {
        "version": 1,
        "request_id": str(attempt.pk),
        "receipt_id": receipt.pk,
        "classification": "semantic",
    }
    client.call.return_value = report
    connector = OcrDeliveryCoordinator(
        store,
        client,
        enabled=True,
        comparison_enabled=True,
    )
    return store, attempt, client, connector, reference, report


def test_comparison_is_default_off_even_when_receipt_connector_is_enabled(lane):
    _, attempt, client, connector = lane
    with pytest.raises(ValueError, match="COMPARISON_DISABLED"):
        connector.compare(attempt.pk, {})
    client.call.assert_not_called()


def test_comparison_requires_a_committed_receipt_and_leaves_send_budget_unchanged(lane):
    store, attempt, client, _ = lane
    connector = OcrDeliveryCoordinator(
        store,
        client,
        enabled=True,
        comparison_enabled=True,
    )
    with pytest.raises(DeliveryConflict, match="COMPARISON_RECEIPT_REQUIRED"):
        connector.compare(attempt.pk, {})
    assert store.get(attempt.pk).send_count == 0
    client.call.assert_not_called()


def test_reference_is_committed_before_http_and_report_is_reused_after_restart(lane):
    store, attempt, client, connector, reference, report = ready(lane)

    def called(payload, *, comparison):
        assert comparison is True
        assert not transaction.get_connection().in_atomic_block
        metadata = store.get(attempt.pk).recovery_metadata["i6_comparison"]
        assert metadata["reference"] == reference
        assert metadata["report"] is None
        assert payload["receipt"]["receipt_id"] == report["receipt_id"]
        return report

    client.call.side_effect = called
    assert connector.compare(attempt.pk, reference) == report
    restarted = OcrDeliveryCoordinator(
        store,
        Mock(),
        enabled=True,
        comparison_enabled=True,
    )
    assert restarted.compare(attempt.pk, reference) == report
    restarted.client.call.assert_not_called()
    assert store.get(attempt.pk).send_count == 0


@pytest.mark.parametrize("failure", [TimeoutError, ConnectionError])
def test_uncertain_report_response_retains_reference_and_can_resume_without_ocr_republication(
    lane,
    failure,
):
    store, attempt, client, connector, reference, report = ready(lane)
    client.call.side_effect = failure
    with pytest.raises(failure):
        connector.compare(attempt.pk, reference)
    pending = store.get(attempt.pk)
    assert pending.recovery_metadata["i6_comparison"]["report"] is None
    assert pending.send_count == 0
    client.call.side_effect = None
    client.call.return_value = report
    assert connector.compare(attempt.pk, reference) == report


def test_reference_and_report_identity_cannot_be_replaced(lane):
    _, attempt, client, connector, reference, report = ready(lane)
    client.call.return_value = report | {"request_id": "other"}
    with pytest.raises(DeliveryConflict, match="COMPARISON_REPORT_BINDING"):
        connector.compare(attempt.pk, reference)
    with pytest.raises(DeliveryConflict, match="COMPARISON_REFERENCE_CONFLICT"):
        connector.compare(attempt.pk, {"different": True})


def test_recovery_metadata_and_original_intent_are_preserved(lane):
    store, attempt, _, connector, reference, report = ready(lane)
    attempt.recovery_metadata = {"existing_recovery": {"retained": True}}
    attempt.save(update_fields=["recovery_metadata"])
    connector.compare(attempt.pk, reference)
    saved = store.get(attempt.pk)
    assert saved.request_body == attempt.request_body
    assert saved.recovery_metadata["existing_recovery"] == {"retained": True}
    assert saved.recovery_metadata["i6_comparison"]["report"] == report


def test_comparison_cannot_run_inside_an_uncommitted_transaction(lane):
    _, attempt, _, connector, reference, _ = ready(lane)
    with (
        transaction.atomic(),
        pytest.raises(DeliveryConflict, match="COMMITTED_TRANSACTIONS"),
    ):
        connector.compare(attempt.pk, reference)


def test_conflicting_report_cannot_replace_a_committed_comparison(lane):
    store, attempt, _, connector, reference, report = ready(lane)
    connector.compare(attempt.pk, reference)
    with pytest.raises(DeliveryConflict, match="COMPARISON_REPORT_CONFLICT"):
        store.comparison_evidence(
            attempt.pk,
            reference,
            report | {"classification": "deviation"},
        )
    assert store.get(attempt.pk).recovery_metadata["i6_comparison"]["report"] == report


def test_comparison_evidence_preserves_i3_recovery_and_receipt_fallback_guards(lane):
    store, attempt, _, connector, reference, _ = ready(lane)
    connector.compare(attempt.pk, reference)
    saved = store.get(attempt.pk)
    assert store.publication_context(saved) is None
    with pytest.raises(DeliveryConflict, match="RECOVERY_NOT_AUTHORIZED"):
        store.publication_context(saved, operation_id=uuid4())
    selection = store.select_local(
        attempt.pk,
        revision=saved.revision,
        operation_id=uuid4(),
    )
    assert not selection.selected
    assert selection.reason == "RECEIPT_EXISTS"


@pytest.mark.parametrize("field", ["receipt_id", "reference", "report"])
def test_malformed_comparison_metadata_cannot_hide_recovery_corruption(lane, field):
    store, attempt, _, connector, reference, _ = ready(lane)
    connector.compare(attempt.pk, reference)
    saved = store.get(attempt.pk)
    saved.recovery_metadata["i6_comparison"][field] = "invalid"
    saved.save(update_fields=["recovery_metadata"])
    with pytest.raises(DeliveryConflict, match="RECOVERY_METADATA_INVALID"):
        store.publication_context(store.get(attempt.pk))
