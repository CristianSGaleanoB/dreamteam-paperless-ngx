"""Operator-only, read-only evidence for one uploaded task; run in Django's container."""

import hashlib
import json
import os
import sys
from uuid import UUID


def initialize_django():
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "paperless.settings")
    import django

    django.setup()

    # Model imports require the initialized Django application registry.
    from django.db import connection
    from django.db import transaction

    from documents.models import Document
    from documents.models import PaperlessTask
    from documents.ocr_coordination_models import OcrIntake
    from documents.ocr_delivery_models import OcrDeliveryReceipt

    return (
        django,
        connection,
        transaction,
        Document,
        PaperlessTask,
        OcrIntake,
        OcrDeliveryReceipt,
    )


(
    django,
    connection,
    transaction,
    Document,
    PaperlessTask,
    OcrIntake,
    OcrDeliveryReceipt,
) = initialize_django()


def observe(task_id):
    UUID(task_id)
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
        task = PaperlessTask.objects.filter(task_id=task_id).first()
        result = {"task_id": task_id, "found": False}
        if task:
            result["task"] = {
                name: getattr(task, name)
                for name in (
                    "status",
                    "date_created",
                    "date_started",
                    "date_done",
                    "duration_seconds",
                )
            }
        intake = (
            OcrIntake.objects.select_related("attempt", "mutation")
            .filter(ingress_key__endswith=":" + task_id)
            .first()
        )
        if not intake:
            return result
        result.update(
            found=True,
            request_id=str(intake.request_id),
            state=intake.state,
            generation=intake.generation,
            canonical_id=intake.canonical_pk,
            input_sha256=intake.input_sha256,
            intake_created_at=intake.created_at,
            mutation_state=intake.mutation.state if intake.mutation else None,
        )
        if intake.attempt:
            attempt = intake.attempt
            result.update(
                correlation_id=str(attempt.correlation_id),
                send_count=attempt.send_count,
                publication_state=attempt.publication_state,
                hold_reason=attempt.hold_reason,
                attempt_created_at=attempt.created_at,
            )
            rejection = attempt.recovery_metadata.get("g5_publication", {})
            result["publication_rejection"] = {
                key: rejection[key]
                for key in ("safe_code", "no_publication")
                if key in rejection
            }
            receipts = list(
                OcrDeliveryReceipt.objects.filter(attempt=attempt).order_by(
                    "created_at",
                ),
            )
            result["receipts"] = [
                {
                    "event_id": str(receipt.event_id),
                    "disposition": receipt.disposition,
                    "created_at": receipt.created_at,
                    "stream": receipt.stream_name,
                    "group": receipt.group_name,
                    "entry_id": receipt.entry_id,
                    "body_digest": receipt.body_digest,
                }
                for receipt in receipts
            ]
        if intake.canonical_pk:
            document = Document.objects.get(pk=intake.canonical_pk)
            result["canonical"] = {
                "id": document.pk,
                "original_sha256": hashlib.sha256(
                    document.source_path.read_bytes(),
                ).hexdigest(),
                "text_sha256": hashlib.sha256(document.content.encode()).hexdigest(),
                "archive_exists": bool(
                    document.archive_filename and document.archive_path.is_file(),
                ),
                "thumbnail_exists": document.thumbnail_path.is_file(),
            }
        return result


if __name__ == "__main__":
    try:
        sys.stdout.write("LAB8=" + json.dumps(observe(sys.argv[1]), default=str) + "\n")
    except Exception as error:
        sys.stdout.write(
            "LAB8=" + json.dumps({"error_category": type(error).__name__}) + "\n",
        )
        raise SystemExit(2)
