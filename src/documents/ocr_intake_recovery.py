"""Observe interrupted intake and schedule only evidence-backed existing continuations.

Recovery deliveries carry a durable ticket. Missing or conflicting proof, live
owners, remote failures and uncertain effects remain held rather than creating
a second canonical document.
"""

import base64
import hashlib
from datetime import timedelta
from uuid import uuid4

from celery import shared_task
from celery.signals import task_failure
from django.conf import settings
from django.db import DatabaseError
from django.db import transaction
from django.utils import timezone

from documents import ocr_general
from documents.ocr_application_recovery import _reference
from documents.ocr_application_waiters import proven_stopped
from documents.ocr_coordination import MAXIMUM_GENERATION
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination_models import OcrIntake
from documents.ocr_coordination_models import OcrMutation
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_intake import COMPLETION_PROTOCOL
from documents.ocr_intake import connector
from documents.ocr_intake import require_default_database
from documents.ocr_intake_continuation import COMPLETE_PROTOCOL
from documents.ocr_intake_continuation import PROTOCOL
from documents.ocr_intake_continuation import binding
from documents.ocr_intake_continuation import owner_inactive
from documents.ocr_intake_continuation import recovery_disposition
from documents.ocr_intake_continuation import run_continuation


@shared_task(name="documents.ocr_intake_recovery.observe_interrupted_intakes")
def observe_interrupted_intakes():
    """Observe stopped/over-budget intake work and schedule only eligible retained recovery tickets."""
    changed = _observe_intakes()
    schedule_recoveries()
    return changed


def _held(row, reason):
    """Persist and log a changed automatic-recovery hold reason without changing canonical content.

    Args:
        row: Locked intake row being observed or retained.
        reason: Bounded safe hold/rejection classification.
    """
    from documents.ocr_backend import event

    if row.evidence.get("automatic_recovery_hold") == reason:
        return
    row.evidence = {**row.evidence, "automatic_recovery_hold": reason}
    row.save(update_fields=["evidence"])
    event(
        "ocr.intake.recovery.held",
        backend="remote",
        cohort="i8-g4-upload",
        attempt=row.attempt,
        intake_id=str(row.pk),
        reason=reason,
    )


def schedule_recoveries():
    """Reserve finite recovery tickets under intake locks before publishing original continuation tasks."""
    environment = getattr(settings, "OCR_I8_ENVIRONMENT", "")
    if not settings.OCR_G1_ENABLED or not environment:
        return 0
    require_default_database()
    budget = settings.CELERY_TASK_TIME_LIMIT
    if type(budget) is not int or budget <= 0:
        raise CoordinationConflict("I8_WORKER_BUDGET_REQUIRED")
    rows = OcrIntake.objects.filter(
        ingress_key__startswith=f"consume:{environment}:",
        state__in=["outcome_unknown", "ready", "recovery_required"],
    )
    scheduled = 0
    for intake_id in rows.values_list("pk", flat=True).iterator():
        with transaction.atomic():
            row = OcrIntake.objects.select_for_update().get(pk=intake_id)
            if row.state not in {"outcome_unknown", "ready", "recovery_required"}:
                continue
            from documents import ocr_intake_pending

            pending = row.mutation_id is None
            if pending and (
                type(settings.OCR_I7_WAIT_SECONDS) is not int
                or settings.OCR_I7_WAIT_SECONDS <= 0
            ):
                _held(row, "wait_budget_required")
                continue
            disposition = (
                ocr_intake_pending.recovery_disposition(row)
                if pending
                else recovery_disposition(row)
            )
            if disposition not in {"pre_effects", "complete", "awaiting_outcome"}:
                _held(row, disposition)
                continue
            delivery = row.evidence.get("recovery_delivery", {})
            now = timezone.now()
            last_send = delivery.get("last_send")
            retry_interval = (
                min(budget, settings.OCR_I7_WAIT_SECONDS) if pending else budget
            )
            if last_send is not None and now < timezone.datetime.fromisoformat(
                last_send,
            ) + timedelta(seconds=retry_interval):
                continue
            ticket = delivery.get("ticket") if not delivery.get("claimed") else None
            ticket = ticket or str(uuid4())
            row.evidence = {
                **row.evidence,
                "recovery_delivery": {
                    "ticket": ticket,
                    "last_send": now.isoformat(),
                    "claimed": False,
                },
            }
            row.evidence.pop("automatic_recovery_hold", None)
            row.save(update_fields=["evidence"])
        try:
            recover_intake.apply_async(
                args=[str(intake_id), ticket],
                task_id=f"i8-recovery-{ticket}",
                retry=False,
                time_limit=budget,
            )
        except Exception:
            with transaction.atomic():
                row = OcrIntake.objects.select_for_update().get(pk=intake_id)
                if row.evidence.get("recovery_delivery", {}).get("ticket") == ticket:
                    _held(row, "publication_unknown")
        scheduled += 1
    return scheduled


@shared_task(name="documents.ocr_intake_recovery.recover_intake")
def recover_intake(intake_id, ticket):
    """Revalidate environment, ticket and authority, then resume only proven pending/pre-effect or complete work.

    Args:
        intake_id: Stable intake primary key.
        ticket: Durable recovery-delivery identity that must match before reclaim.
    """
    from documents.ocr_intake import authorize

    environment = getattr(settings, "OCR_I8_ENVIRONMENT", "")
    if not settings.OCR_G1_ENABLED or not environment:
        return "disabled"
    require_default_database()
    row = OcrIntake.objects.get(pk=intake_id)
    if not row.ingress_key.startswith(f"consume:{environment}:"):
        return "foreign_environment"
    if row.state == "applied":
        return "applied"
    if row.evidence.get("recovery_delivery", {}).get("ticket") != ticket:
        return "stale_delivery"
    try:
        authorize(row)
        if row.mutation_id is None:
            from documents.ocr_intake_pending import prepare_continuation

            if not prepare_continuation(row, ticket):
                from documents.ocr_intake_pending import (
                    recovery_disposition as pending_disposition,
                )

                row.refresh_from_db()
                return (
                    "pending"
                    if pending_disposition(row) == "awaiting_outcome"
                    else "held"
                )
            row.refresh_from_db()
        if recovery_disposition(row) == "complete":
            reconcile_intake(
                row.pk,
                row.mutation_id,
                operator_user_id=row.initiator_pk,
                reference=f"automatic:i8-pre-effect-1:{ticket}",
            )
            return "applied"
        return run_continuation(row, ticket)
    except (CoordinationConflict, OSError, ValueError, KeyError, TypeError) as error:
        with transaction.atomic():
            row = OcrIntake.objects.select_for_update().get(pk=intake_id)
            if row.state == "applied":
                return "applied"
            _held(
                row,
                str(error)
                if isinstance(error, CoordinationConflict)
                else "checkpoint_unavailable",
            )
        return "held"


def _observe_intakes(task_id=None, *, failed=False):
    """Record failed, proven stopped or budget-elapsed intake interruption without treating elapsed time as stopped-owner proof.

    Args:
        task_id: Original Celery ingress task identity retained in the intake key.
        failed: Whether the original Celery task failure was positively observed.
    """
    environment = getattr(settings, "OCR_I8_ENVIRONMENT", "")
    if not settings.OCR_G1_ENABLED or not environment:
        return 0
    require_default_database()
    budget = settings.CELERY_TASK_TIME_LIMIT
    if type(budget) is not int or budget <= 0:
        raise CoordinationConflict("I8_WORKER_BUDGET_REQUIRED")
    rows = OcrIntake.objects.filter(
        ingress_key__startswith=f"consume:{environment}:",
        state__in=["waiting", "ready", "applying", "bound"],
    )
    if task_id is not None:
        rows = rows.filter(ingress_key=f"consume:{environment}:{task_id}")
    changed = 0
    for intake_id in rows.values_list("pk", flat=True).iterator():
        with transaction.atomic():
            row = OcrIntake.objects.select_for_update().get(pk=intake_id)
            if row.state not in {"waiting", "ready", "applying", "bound"}:
                continue
            mutation = row.mutation
            if failed and row.evidence.get("continuation", {}).get("epoch", 0) > 0:
                continue
            now = timezone.now()
            started = mutation.started_at if mutation else row.created_at
            stopped = mutation is not None and proven_stopped(
                mutation.evidence.get("process"),
            )
            if not failed and not stopped and started > now - timedelta(seconds=budget):
                continue
            reason = (
                "worker_failure"
                if failed
                else "owner_stopped"
                if stopped
                else "worker_budget_elapsed"
            )
            row.state = (
                "outcome_unknown" if row.state == "waiting" else "recovery_required"
            )
            row.evidence = {
                **row.evidence,
                "interruption": {
                    "reason": reason,
                    "observed_at": now.isoformat(),
                    "owner_token": str(row.mutation_id) if row.mutation_id else None,
                },
            }
            row.save(update_fields=["state", "evidence"])
            changed += 1
    return changed


def observe_failed_intake(sender=None, task_id=None, **kwargs):
    """Observe only original consume-file failures and tolerate unavailable database observation.

    Args:
        sender: Original Django/Celery signal sender.
        task_id: Original Celery ingress task identity retained in the intake key.
        kwargs: Original keyword arguments forwarded unchanged by this wrapper.
    """
    if (
        task_id is None
        or getattr(sender, "name", None) != "documents.tasks.consume_file"
    ):
        return
    try:
        _observe_intakes(str(task_id), failed=True)
    except DatabaseError:
        return


def register_observer():
    """Register the stable Celery failure-signal observer without running recovery immediately."""
    task_failure.connect(
        observe_failed_intake,
        weak=False,
        dispatch_uid="ocr-i8-interruption",
    )


def reconcile_intake(intake_id, owner_token, *, operator_user_id, reference):
    """Confirm only complete canonical continuation evidence under repeated current ownership, permission and artifact checks.

    Args:
        intake_id: Stable intake primary key.
        owner_token: Exact retained mutation or continuation owner expected by recovery.
        operator_user_id: Current operator whose canonical document permission is revalidated.
        reference: Operator audit reference or held legacy comparison reference, according to this operation.
    """
    _reference(reference)
    require_default_database()
    store = CoordinationStore()
    row = OcrIntake.objects.get(pk=intake_id)
    witness = row.mutation.evidence.get("i8_completion", {}) if row.mutation_id else {}
    canonical_pk = row.canonical_pk
    restoring_binding = canonical_pk is None
    if restoring_binding or witness.get("protocol") == COMPLETE_PROTOCOL:
        proof = row.evidence.get("continuation", {})
        completion = witness.get("completion", {})
        if (
            proof.get("protocol") != PROTOCOL
            or proof.get("phase") != "effects_started"
            or witness.get("protocol") != COMPLETE_PROTOCOL
            or witness.get("binding") != binding(row)
            or witness.get("owner_token") != str(owner_token)
            or row.evidence.get("completion", completion) != completion
            or witness.get("checkpoint_digest") != proof.get("checkpoint_digest")
            or witness.get("epoch") != proof.get("epoch")
            or witness.get("canonical_version")
            != f"row:{completion.get('canonical_pk')}:index:root"
            or (
                not restoring_binding and canonical_pk != completion.get("canonical_pk")
            )
        ):
            raise CoordinationConflict("I8_UNBOUND_EFFECTS_REMAIN_HELD")
        canonical_pk = completion["canonical_pk"]
    with transaction.atomic():
        target = store._targets([canonical_pk])[0]
        row = OcrIntake.objects.select_for_update().get(pk=intake_id)
        document = store._eligible(
            canonical_pk,
            operator_user_id,
            media_types=ocr_general.media_types_for_attempt(row.attempt),
        )
        if (
            row.state not in {"bound", "recovery_required"}
            or row.mutation_id != owner_token
            or target.owner_token != owner_token
        ):
            raise CoordinationConflict("I8_RECOVERY_OWNER_MISMATCH")
        target.admission_frozen = True
        target.save(update_fields=["admission_frozen"])
    with transaction.atomic():
        target = store._targets([canonical_pk])[0]
        row = OcrIntake.objects.select_for_update().get(pk=intake_id)
        store._eligible(
            canonical_pk,
            operator_user_id,
            media_types=ocr_general.media_types_for_attempt(row.attempt),
        )
        if (
            row.state not in {"bound", "recovery_required"}
            or row.mutation_id != owner_token
            or target.owner_token != owner_token
        ):
            raise CoordinationConflict("I8_RECOVERY_OWNER_MISMATCH")
        snapshot = row.evidence
        mutation = OcrMutation.objects.get(pk=owner_token)
        completion = snapshot.get("completion", witness.get("completion", {}))
        if (
            snapshot.get("receipt_incident")
            or completion.get("protocol") != COMPLETION_PROTOCOL
            or completion.get("continuation_complete") is not True
            or completion.get("parser_cleanup_finished") is not True
            or not owner_inactive(row)
            or completion.get("process") != mutation.evidence.get("process")
            or mutation.roots != [target.pk]
            or mutation.generations != {str(target.pk): target.generation}
            or mutation.state not in {"owned", "recovery_required"}
            or target.generation >= MAXIMUM_GENERATION
            or completion.get("canonical_pk") != canonical_pk
            or snapshot.get("commit_marker", "Bound" if restoring_binding else None)
            != "Bound"
        ):
            raise CoordinationConflict("I8_RECOVERY_COMPLETION_PROOF_REQUIRED")
    result = connector().materialize(row.request_id)
    general = ocr_general.is_general(row.attempt)
    archive = (
        ocr_general.checked_result(
            row.attempt,
            result,
            input_digest=row.input_sha256,
            generation=row.generation,
            maximum_text_bytes=settings.OCR_I7_MAXIMUM_TEXT_BYTES,
            maximum_pdf_bytes=settings.OCR_I7_MAXIMUM_PDF_BYTES,
        )
        if general
        else base64.b64decode(result["working_archive"], validate=True)
    )
    with transaction.atomic():
        target = store._targets([canonical_pk])[0]
        row = OcrIntake.objects.select_for_update().get(pk=intake_id)
        attempt = OcrDeliveryAttempt.objects.select_for_update().get(pk=row.request_id)
        mutation = OcrMutation.objects.select_for_update().get(pk=owner_token)
        document = store._eligible(
            canonical_pk,
            operator_user_id,
            media_types=ocr_general.media_types_for_attempt(row.attempt),
        )
        receipt = OcrDeliveryReceipt.objects.get(
            attempt=attempt,
            disposition="received",
        )
        from documents.ocr_coordination import source_digest

        if (
            row.evidence != snapshot
            or row.canonical_pk != (None if restoring_binding else canonical_pk)
            or row.mutation_id != owner_token
            or target.owner_token != owner_token
            or mutation.state not in {"owned", "recovery_required"}
            or not owner_inactive(row)
            or (witness and mutation.evidence.get("i8_completion") != witness)
            or mutation.generations != {str(target.pk): target.generation}
            or document.owner_id != row.initiator_pk
            or document.page_count != (completion.get("page_count") if general else 1)
            or (general and "page_count" not in completion)
            or (
                general
                and not ocr_general.canonical_page_count_valid(document, row.attempt)
            )
            or document.content != result["text"]
            or result["request_id"] != str(row.request_id)
            or result["generation"] != row.generation
            or attempt.generation != row.generation
            or result["receipt_id"] != receipt.pk
            or result["receipt_digest"] != receipt.body_digest
            or hashlib.sha256(receipt.body.encode()).hexdigest() != receipt.body_digest
            or result["options_digest"] != snapshot["options_digest"]
            or result["input_digest"] != row.input_sha256
            or hashlib.sha256(document.content.encode()).hexdigest()
            != completion["text_digest"]
            or (hashlib.sha256(archive).hexdigest() if archive is not None else None)
            != completion["archive_digest"]
            or source_digest(document.source_path) != row.input_sha256
            or not ocr_general.verify_canonical_archive(document, row.evidence)
            or (
                source_digest(document.archive_path)
                if document.archive_filename
                else None
            )
            != completion["archive_digest"]
            or source_digest(document.thumbnail_path) != completion["thumbnail_digest"]
        ):
            raise CoordinationConflict("I8_RECOVERY_EVIDENCE_CHANGED")
        prior_generation = target.generation
        target.generation += 1
        target.admission_frozen = True
        recovery = {
            "operator_user_id": operator_user_id,
            "reference": reference,
            "disposition": "confirm_complete",
            "prior_generation": prior_generation,
            "next_generation": target.generation,
            "recorded_at": timezone.now().isoformat(),
        }
        row.state = "applied"
        if restoring_binding:
            row.canonical_pk = canonical_pk
            row.canonical_version = witness["canonical_version"]
        row.evidence = {
            **row.evidence,
            "recovery": recovery,
            "completion": completion,
            "commit_marker": "Bound",
        }
        row.save(
            update_fields=["state", "evidence", "canonical_pk", "canonical_version"],
        )
        store._complete([target], mutation, {"i8_recovery": recovery})
        return {
            "intake_id": str(row.pk),
            "canonical_pk": row.canonical_pk,
            "state": row.state,
            "generation": target.generation,
            "admission_frozen": True,
        }
