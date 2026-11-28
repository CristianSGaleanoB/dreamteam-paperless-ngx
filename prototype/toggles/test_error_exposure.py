"""Engineering-only characterization of an existing diagnostic exposure gap."""

import json
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from rest_framework.test import APIClient

from documents.models import PaperlessTask
from documents.signals.handlers import task_failure_handler


@pytest.mark.django_db
def test_existing_task_api_exposes_synthetic_failure_details(admin_user):
    task = PaperlessTask.objects.create(
        task_id=str(uuid4()),
        owner=admin_user,
        task_type=PaperlessTask.TaskType.CONSUME_FILE,
        trigger_source=PaperlessTask.TriggerSource.API_UPLOAD,
    )
    task_failure_handler(
        sender=SimpleNamespace(name="documents.tasks.consume_file"),
        task_id=task.task_id,
        exception=RuntimeError("SYNTHETIC_INTERNAL_DETAIL"),
        traceback="SYNTHETIC_STACK_DETAIL",
    )
    client = APIClient()
    client.force_authenticate(admin_user)
    response = client.get(
        f"/api/tasks/{task.pk}/",
        HTTP_ACCEPT="application/json; version=10",
    )
    assert response.status_code == 200
    actual = response.data["result_data"]
    assert actual["error_message"] == "SYNTHETIC_INTERNAL_DETAIL"
    assert actual["traceback"] == "SYNTHETIC_STACK_DETAIL"
    task.refresh_from_db()
    assert task.status == PaperlessTask.Status.FAILURE
    target = Path(os.environ["LAB8_TOGGLE_OUTPUT"]) / "exposure.json"
    with target.open("x") as stream:
        json.dump(
            {
                "scope": "actual failure signal and authenticated v10 task API; temporary SQLite",
                "finding": "existing API exposes persisted exception text and stack field",
                "status": response.status_code,
                "synthetic_only": True,
                "desired_generic_error_behavior": "NOT MET for this path",
                "production_modified": False,
            },
            stream,
            indent=2,
        )
