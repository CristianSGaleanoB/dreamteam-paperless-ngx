"""Characterize actual Django admission using existing synthetic fixtures."""

import json
import os
from pathlib import Path

import pytest
from django.test import override_settings

from documents.ocr_coordination_models import OcrApplication
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_reprocess_connector import admit_reprocess
from documents.tests.test_ocr_backend import public_selection
from documents.tests.test_ocr_coordination import operation
from documents.tests.test_ocr_reprocess_entry import admission

__all__ = ["admission", "operation", "public_selection"]
pytestmark = pytest.mark.django_db(transaction=True)


def test_routing_rollback_preserves_admitted_request(admission):
    _, document, user = admission
    stages = []
    request_id = None

    def record(stage, enabled, admitted):
        row = (
            OcrApplication.objects.filter(pk=request_id).first() if request_id else None
        )
        stages.append(
            {
                "stage": stage,
                "remote_selected": enabled,
                "new_admission": admitted,
                "attempt_count": OcrDeliveryAttempt.objects.count(),
                "request_id": str(request_id) if request_id else None,
                "existing_state": row.state if row else None,
                "send_count": row.attempt.send_count if row else None,
            },
        )

    with override_settings(OCR_SERVICE_MICROSERVICE=False):
        assert admit_reprocess([document.pk], user) == {}
        record("capture_initial", enabled=False, admitted=False)
        with override_settings(OCR_SERVICE_MICROSERVICE=True):
            request_id = admit_reprocess([document.pk], user)["ocr_application_id"]
            assert OcrDeliveryAttempt.objects.count() == 1
            record("enable_and_verify", enabled=True, admitted=True)
        assert admit_reprocess([document.pk], user) == {}
        record("disable_and_verify", enabled=False, admitted=False)
        assert OcrApplication.objects.get(pk=request_id).state == "waiting"
        assert OcrDeliveryAttempt.objects.count() == 1
        record("restore_initial_and_verify", enabled=False, admitted=False)
    assert stages[1]["request_id"] == stages[2]["request_id"] == stages[3]["request_id"]
    assert all(stage["send_count"] == 0 for stage in stages[1:])
    output = Path(os.environ["LAB8_TOGGLE_OUTPUT"])
    output.mkdir(parents=True, exist_ok=True)
    target = output / "rollback.json"
    with target.open("x") as stream:
        json.dump(
            {
                "scope": "actual Django admission; temporary SQLite; availability boundary stubbed",
                "completed_operations_undone": False,
                "stages": stages,
            },
            stream,
            indent=2,
        )
