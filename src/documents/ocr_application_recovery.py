"""Explicit proof-gated recovery for interrupted canonical reprocessing.

Recovery freezes admission and revalidates ownership, current permissions,
source/receipt integrity and continuation phase. Only proven complete work can
be confirmed or proven pre-effect work abandoned; partial uncertain effects stay
held. Recovery here does not rerun OCR or approve production activation.
"""

import hashlib
import re
from contextlib import contextmanager
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

from documents import ocr_general
from documents.ocr_application_waiters import proven_stopped
from documents.ocr_coordination import APPLICATION_PROTOCOL
from documents.ocr_coordination import MAXIMUM_GENERATION
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination import coordination_enabled
from documents.ocr_coordination import process_identity
from documents.ocr_coordination import source_digest
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_coordination_models import OcrMutation
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt


def _reference(reference):
    """Require a bounded operator recovery reference and enabled canonical coordination.

    Args:
        reference: Operator audit reference or held legacy comparison reference, according to this operation.
    """
    if not isinstance(reference, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}",
        reference,
    ):
        raise CoordinationConflict("G1_RECOVERY_REFERENCE_REQUIRED")
    if not coordination_enabled():
        raise CoordinationConflict("G1_RECOVERY_GATE_REQUIRED")


@contextmanager
def _locked(store, request_id, owner_token):
    """Lock target, request, application and mutation in order and verify the exact retained recovery owner.

    Args:
        store: Django-owned durable intent/receipt or canonical coordination store.
        request_id: Stable request identity retained across publication, receipt and recovery.
        owner_token: Exact retained mutation or continuation owner expected by recovery.
    """
    application = OcrApplication.objects.using(store.using).get(pk=request_id)
    with transaction.atomic(using=store.using):
        target = store._targets([application.target_id])[0]
        attempt = (
            OcrDeliveryAttempt.objects.using(store.using)
            .select_for_update()
            .get(pk=request_id)
        )
        application = (
            OcrApplication.objects.using(store.using)
            .select_for_update()
            .get(pk=request_id)
        )
        mutation = (
            OcrMutation.objects.using(store.using)
            .select_for_update()
            .get(pk=owner_token)
        )
        if (
            application.state not in {"applying", "recovery_required"}
            or application.mutation_id != owner_token
            or target.owner_token != owner_token
            or application.selected_pk != target.pk
            or application.version_string != f"row:{target.pk}:index:root"
            or mutation.state not in {"owned", "recovery_required"}
            or mutation.kind != "remote-reprocess"
            or mutation.roots != [target.pk]
            or mutation.generations != {str(target.pk): target.generation}
            or attempt.generation != application.generation
            or application.generation != target.generation
            or target.generation >= MAXIMUM_GENERATION
            or application.evidence.get("receipt_incident")
            or hashlib.sha256(attempt.request_body.encode()).hexdigest()
            != attempt.request_fingerprint
        ):
            raise CoordinationConflict("G1_RECOVERY_OWNER_MISMATCH")
        yield target, application, mutation


def _phase(mutation, disposition):
    """Require a supported proven recovery phase and stopped prior process before reconciliation.

    Args:
        mutation: Retained original-writer ownership and continuation evidence.
        disposition: Explicit supported recovery disposition backed by phase evidence.
    """
    if mutation.evidence.get("application_protocol") != APPLICATION_PROTOCOL:
        raise CoordinationConflict("G1_RECOVERY_UNPROVEN_PROTOCOL")
    expected = {
        "confirm_complete": "continuation_complete",
        "abandon_before_effects": "claimed",
    }
    if (
        disposition not in expected
        or mutation.evidence.get("application_phase") != expected[disposition]
    ):
        raise CoordinationConflict("G1_RECOVERY_PARTIAL_EFFECTS_REMAIN_HELD")
    if not proven_stopped(mutation.evidence["process"]):
        raise CoordinationConflict("G1_RECOVERY_STOPPED_OWNER_REQUIRED")


def _verify_complete(store, application, mutation):
    """Recheck current permission, receipt, source and final canonical artifact digests against complete-continuation evidence.

    Args:
        store: Django-owned durable intent/receipt or canonical coordination store.
        mutation: Retained original-writer ownership and continuation evidence.
        application: Retained existing-document application and its immutable request/evidence.
    """
    evidence = mutation.evidence.get("continuation_evidence", {})
    document = store._eligible(
        application.selected_pk,
        application.initiator_pk,
        media_types=ocr_general.media_types_for_attempt(application.attempt),
    )
    receipt = (
        OcrDeliveryReceipt.objects.using(store.using)
        .filter(
            pk=application.receipt_id,
            attempt_id=application.pk,
            disposition="received",
        )
        .first()
    )
    if (
        evidence.get("continuation_finished") is not True
        or evidence.get("parser_cleanup_finished") is not True
        or evidence.get("process") != mutation.evidence["process"]
        or receipt is None
        or receipt.body is None
        or hashlib.sha256(receipt.body.encode()).hexdigest() != receipt.body_digest
        or receipt.body_digest != application.evidence.get("receipt_digest")
        or source_digest(document.source_path) != application.source_sha256
        or hashlib.sha256(document.content.encode()).hexdigest()
        != evidence.get("content_digest")
        or evidence.get("content_digest") != application.evidence.get("text_digest")
        or document.archive_filename != evidence.get("archive_filename")
        or (
            application.evidence.get("archive_present", True)
            and (
                document.archive_path.stat().st_size
                != application.evidence.get("archive_bytes")
                or document.archive_checksum != evidence.get("archive_digest")
                or evidence.get("archive_digest")
                != application.evidence.get("archive_digest")
                or source_digest(document.archive_path)
                != evidence.get("archive_digest")
            )
        )
        or not ocr_general.verify_canonical_archive(document, application.evidence)
        or (
            ocr_general.is_general(application.attempt)
            and ocr_general.archive_state(document) != evidence.get("archive_state")
        )
        or source_digest(document.thumbnail_path) != evidence.get("thumbnail_digest")
    ):
        raise CoordinationConflict("G1_RECOVERY_COMPLETION_MISMATCH")
    return evidence


def reconcile_application(
    request_id,
    owner_token,
    *,
    operator_user_id,
    reference,
    disposition,
):
    """Freeze admission and reconcile only proven complete or pre-effect abandoned work under repeated ownership checks.

    Args:
        request_id: Stable request identity retained across publication, receipt and recovery.
        owner_token: Exact retained mutation or continuation owner expected by recovery.
        operator_user_id: Current operator whose canonical document permission is revalidated.
        reference: Operator audit reference or held legacy comparison reference, according to this operation.
        disposition: Explicit supported recovery disposition backed by phase evidence.
    """
    _reference(reference)
    store = CoordinationStore()
    with _locked(store, request_id, owner_token) as (target, application, mutation):
        store._eligible(
            application.selected_pk,
            operator_user_id,
            media_types=ocr_general.media_types_for_attempt(application.attempt),
        )
        target.admission_frozen = True
        target.save(update_fields=["admission_frozen"])
    with _locked(store, request_id, owner_token) as (_, application, mutation):
        _phase(mutation, disposition)
        snapshot = mutation.evidence
    if disposition == "confirm_complete":
        completion = _verify_complete(store, application, mutation)
    else:
        document = store._document(
            application.selected_pk,
            media_types=ocr_general.media_types_for_attempt(application.attempt),
        )
        if source_digest(document.source_path) != application.source_sha256:
            raise CoordinationConflict("G1_RECOVERY_SOURCE_MISMATCH")
        completion = None
    with _locked(store, request_id, owner_token) as (target, application, mutation):
        store._eligible(
            application.selected_pk,
            operator_user_id,
            media_types=ocr_general.media_types_for_attempt(application.attempt),
        )
        if completion is not None:
            store._eligible(
                application.selected_pk,
                application.initiator_pk,
                media_types=ocr_general.media_types_for_attempt(application.attempt),
            )
        _phase(mutation, disposition)
        if mutation.evidence != snapshot or not target.admission_frozen:
            raise CoordinationConflict("G1_RECOVERY_EVIDENCE_CHANGED")
        recovery = {
            "disposition": disposition,
            "reference": reference,
            "operator_user_id": operator_user_id,
            "owner_token": str(owner_token),
            "process": process_identity(),
            "resolved_at": timezone.now().isoformat(),
            "previous_generation": target.generation,
        }
        target.generation += 1
        application.state = "applied" if completion is not None else "superseded"
        application.evidence = {**application.evidence, "recovery": recovery}
        if completion is not None:
            application.evidence["completion"] = completion
        if "waiter" in application.evidence:
            application.evidence["waiter"] = {
                **application.evidence["waiter"],
                "phase": "reconciled",
            }
        application.updated_at = timezone.now()
        application.save(update_fields=["state", "evidence", "updated_at"])
        store._complete([target], mutation, {"recovery": recovery})
        return {
            "request_id": str(application.pk),
            "state": application.state,
            "generation": target.generation,
            "admission_frozen": True,
        }


def resume_admission(root_pk, *, operator_user_id, reference):
    """Reopen a frozen idle target only after unresolved ownership/application state is absent and current operator permission verifies.

    Args:
        root_pk: Canonical root primary key.
        operator_user_id: Current operator whose canonical document permission is revalidated.
        reference: Operator audit reference or held legacy comparison reference, according to this operation.
    """
    _reference(reference)
    store = CoordinationStore()
    with transaction.atomic():
        target = store._targets([root_pk])[0]
        store._eligible(
            root_pk,
            operator_user_id,
            media_types=ocr_general.input_media_types(
                profile=ocr_general.MULTIFORMAT_PROFILE
                if OcrApplication.objects.filter(
                    target_id=root_pk,
                    attempt__route_revision=ocr_general.MULTIFORMAT_REPROCESS_ROUTE,
                ).exists()
                else "general-document",
            ),
        )
        if (
            target.owner_token is not None
            or target.phase != "idle"
            or OcrApplication.objects.filter(
                target_id=root_pk,
                state__in=["applying", "recovery_required"],
            ).exists()
        ):
            raise CoordinationConflict("G1_RECOVERY_UNRESOLVED")
        OcrMutation.objects.create(
            token=uuid4(),
            roots=[root_pk],
            generations={str(root_pk): target.generation},
            kind="admission-resume",
            state="complete",
            ended_at=timezone.now(),
            evidence={
                "operator_user_id": operator_user_id,
                "reference": reference,
                "process": process_identity(),
            },
        )
        target.admission_frozen = False
        target.save(update_fields=["admission_frozen"])
