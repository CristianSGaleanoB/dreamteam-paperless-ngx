from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.test import override_settings
from django.utils import timezone

from documents.ocr_coordination_models import OcrMutation
from documents.ocr_intake_recovery import observe_failed_intake
from documents.ocr_intake_recovery import observe_interrupted_intakes
from documents.tests.test_ocr_intake import upload

__all__ = ["upload"]
pytestmark = pytest.mark.django_db(transaction=True)


def owned(upload, state="applying", *, old=False):
    from documents.ocr_intake import allocate

    doc, metadata, _ = upload
    intake = allocate("task-one", doc, metadata)
    token = uuid4()
    mutation = OcrMutation.objects.create(
        token=token,
        roots=[],
        generations={},
        kind="legacy-intake",
        evidence={"process": {}},
    )
    if old:
        mutation.started_at = timezone.now() - timedelta(seconds=31)
        mutation.save(update_fields=["started_at"])
    intake.state = state
    intake.mutation = mutation
    intake.save(update_fields=["state", "mutation"])
    return intake


def test_expired_worker_has_durable_failure_without_ownership_release(upload):
    intake = owned(upload, old=True)
    with override_settings(CELERY_TASK_TIME_LIMIT=30):
        assert observe_interrupted_intakes() == 1
    intake.refresh_from_db()
    assert intake.state == "recovery_required"
    assert intake.mutation_id is not None
    assert intake.generation == 1 and intake.canonical_pk is None
    assert intake.mutation.state == "owned"
    assert intake.evidence["interruption"]["reason"] == "worker_budget_elapsed"
    assert observe_interrupted_intakes() == 0


def test_live_worker_is_not_interrupted(upload, monkeypatch):
    intake = owned(upload)
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.proven_stopped",
        lambda process: False,
    )
    assert observe_interrupted_intakes() == 0
    intake.refresh_from_db()
    assert intake.state == "applying"


def test_stopped_worker_is_held_without_canonical_replay(upload, monkeypatch):
    intake = owned(upload)
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.proven_stopped",
        lambda process: True,
    )
    assert observe_interrupted_intakes() == 1
    intake.refresh_from_db()
    assert intake.state == "recovery_required"
    assert intake.evidence["interruption"]["reason"] == "owner_stopped"


def test_failure_signal_never_overwrites_applied_or_releases_owner(upload):
    intake = owned(upload)
    observe_failed_intake(
        sender=SimpleNamespace(name="documents.tasks.consume_file"),
        task_id="task-one",
    )
    intake.refresh_from_db()
    assert intake.state == "recovery_required"
    token = intake.mutation_id
    intake.state = "applied"
    intake.save(update_fields=["state"])
    observe_failed_intake(
        sender=SimpleNamespace(name="documents.tasks.consume_file"),
        task_id="task-one",
    )
    intake.refresh_from_db()
    assert intake.state == "applied" and intake.mutation_id == token


def test_foreign_environment_and_unrelated_task_are_ignored(upload):
    intake = owned(upload, old=True)
    observe_failed_intake(
        sender=SimpleNamespace(name="unrelated.task"),
        task_id="task-one",
    )
    with override_settings(
        OCR_I8_ENVIRONMENT="another-environment",
        CELERY_TASK_TIME_LIMIT=30,
    ):
        assert observe_interrupted_intakes() == 0
    intake.refresh_from_db()
    assert intake.state == "applying"


def test_interrupted_waiter_keeps_same_durable_request_for_resumption(upload):
    from documents.ocr_intake import allocate
    from documents.ocr_intake import register

    doc, metadata, _ = upload
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
    )
    request_id = intake.request_id
    intake.created_at = timezone.now() - timedelta(seconds=31)
    intake.save(update_fields=["created_at"])
    with override_settings(CELERY_TASK_TIME_LIMIT=30):
        assert observe_interrupted_intakes() == 1
    intake.refresh_from_db()
    assert intake.state == "outcome_unknown"
    assert intake.attempt_id == request_id
    assert intake.mutation_id is None and intake.canonical_pk is None
