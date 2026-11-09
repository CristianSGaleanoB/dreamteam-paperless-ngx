import base64
import hashlib

from django.conf import settings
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


def reconcile_intake(intake_id, owner_token, *, operator_user_id, reference):
    _reference(reference)
    require_default_database()
    store = CoordinationStore()
    row = OcrIntake.objects.get(pk=intake_id)
    if row.canonical_pk is None:
        raise CoordinationConflict("I8_UNBOUND_EFFECTS_REMAIN_HELD")
    with transaction.atomic():
        target = store._targets([row.canonical_pk])[0]
        row = OcrIntake.objects.select_for_update().get(pk=intake_id)
        document = store._eligible(row.canonical_pk, operator_user_id)
        if (
            row.state not in {"bound", "recovery_required"}
            or row.mutation_id != owner_token
            or target.owner_token != owner_token
        ):
            raise CoordinationConflict("I8_RECOVERY_OWNER_MISMATCH")
        target.admission_frozen = True
        target.save(update_fields=["admission_frozen"])
    with transaction.atomic():
        target = store._targets([row.canonical_pk])[0]
        row = OcrIntake.objects.select_for_update().get(pk=intake_id)
        store._eligible(row.canonical_pk, operator_user_id)
        if (
            row.state not in {"bound", "recovery_required"}
            or row.mutation_id != owner_token
            or target.owner_token != owner_token
        ):
            raise CoordinationConflict("I8_RECOVERY_OWNER_MISMATCH")
        snapshot = row.evidence
        mutation = OcrMutation.objects.get(pk=owner_token)
        completion = snapshot.get("completion", {})
        if (
            snapshot.get("receipt_incident")
            or completion.get("protocol") != COMPLETION_PROTOCOL
            or completion.get("continuation_complete") is not True
            or completion.get("parser_cleanup_finished") is not True
            or not proven_stopped(mutation.evidence.get("process"))
            or completion.get("process") != mutation.evidence.get("process")
            or mutation.roots != [target.pk]
            or mutation.generations != {str(target.pk): target.generation}
            or mutation.state not in {"owned", "recovery_required"}
            or target.generation >= MAXIMUM_GENERATION
            or completion.get("canonical_pk") != row.canonical_pk
            or snapshot.get("commit_marker") != "Bound"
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
        target = store._targets([row.canonical_pk])[0]
        row = OcrIntake.objects.select_for_update().get(pk=intake_id)
        attempt = OcrDeliveryAttempt.objects.select_for_update().get(pk=row.request_id)
        mutation = OcrMutation.objects.select_for_update().get(pk=owner_token)
        document = store._eligible(row.canonical_pk, operator_user_id)
        receipt = OcrDeliveryReceipt.objects.get(
            attempt=attempt,
            disposition="received",
        )
        from documents.ocr_coordination import source_digest

        if (
            row.evidence != snapshot
            or row.mutation_id != owner_token
            or target.owner_token != owner_token
            or mutation.state not in {"owned", "recovery_required"}
            or not proven_stopped(mutation.evidence.get("process"))
            or mutation.generations != {str(target.pk): target.generation}
            or document.owner_id != row.initiator_pk
            or document.page_count != (completion.get("page_count") if general else 1)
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
        row.evidence = {**row.evidence, "recovery": recovery}
        row.save(update_fields=["state", "evidence"])
        store._complete([target], mutation, {"i8_recovery": recovery})
        return {
            "intake_id": str(row.pk),
            "canonical_pk": row.canonical_pk,
            "state": row.state,
            "generation": target.generation,
            "admission_frozen": True,
        }
