import base64
import hashlib
import json

from django.conf import settings

from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import source_digest
from documents.ocr_delivery_models import OcrDeliveryReceipt

OPTIONS_PROTOCOL = "paperless-ocr-options/1"
REPROCESS_ROUTE = "general-pdf-reprocess-v1"
INTAKE_ROUTE = "general-pdf-intake-v1"


def enabled():
    return (
        getattr(settings, "OCR_SERVICE_MICROSERVICE_CONFIGURED", False)
        and settings.OCR_SERVICE_MICROSERVICE
        and getattr(settings, "OCR_SERVICE_PROFILE", "i7-synthetic") == "general-pdf"
    )


def is_general(attempt):
    return attempt.route_revision in {REPROCESS_ROUTE, INTAKE_ROUTE}


def read_input(path, maximum):
    with path.open("rb") as source:
        content = source.read(maximum + 1)
    if not 1 <= len(content) <= maximum:
        raise CoordinationConflict("OCR_INPUT_BUDGET")
    return content


def options_snapshot(config, archive_intent):
    return json.dumps(
        {
            "protocol": OPTIONS_PROTOCOL,
            "effective_options": {
                "mode": str(config.mode),
                "languages": config.language,
                "output_type": str(config.output_type),
                "pages": config.pages,
                "clean": str(config.clean),
                "deskew": config.deskew,
                "rotate": config.rotate,
                "rotate_threshold": config.rotate_threshold,
                "image_dpi": config.image_dpi,
                "max_image_pixels": config.max_image_pixel,
                "color_conversion_strategy": str(config.color_conversion_strategy),
                "user_args": config.user_args,
            },
            "archive_intent": archive_intent,
        },
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def archive_intent(attempt):
    intent = json.loads(attempt.request_body)
    return json.loads(intent["snapshot"])["archive_intent"]


def archive_state(document):
    present = bool(document.archive_filename)
    return {
        "filename": document.archive_filename,
        "digest": source_digest(document.archive_path) if present else None,
        "bytes": document.archive_path.stat().st_size if present else None,
        "checksum": document.archive_checksum,
    }


def verify_canonical_archive(document, evidence):
    if evidence.get("archive_present", True):
        return (
            bool(document.archive_filename)
            and source_digest(document.archive_path) == evidence["archive_digest"]
        )
    previous = evidence.get("retained_archive")
    if previous is not None:
        return archive_state(document) == previous
    return not document.archive_filename


def checked_result(
    attempt,
    result,
    *,
    input_digest,
    generation,
    maximum_text_bytes,
    maximum_pdf_bytes,
):
    try:
        receipt = OcrDeliveryReceipt.objects.get(
            pk=result["receipt_id"],
            attempt=attempt,
            disposition="received",
        )
        intent = json.loads(attempt.request_body)
        outcome = json.loads(receipt.body)
        context = intent["context"]
        if (
            hashlib.sha256(attempt.request_body.encode()).hexdigest()
            != attempt.request_fingerprint
            or hashlib.sha256(receipt.body.encode()).hexdigest() != receipt.body_digest
            or result["request_id"] != str(attempt.pk)
            or context["request_id"] != str(attempt.pk)
            or result["generation"] != generation
            or type(result["generation"]) is not int
            or outcome["attempt_generation"] != generation
            or outcome["event_id"] != str(receipt.event_id)
            or outcome["request_id"] != str(attempt.pk)
            or outcome["correlation_id"] != context["correlation_id"]
            or outcome["causation_id"] != context["event_id"]
            or outcome["target"]["document_id"] != context["document_id"]
            or outcome["schema_id"] != "urn:sd6:ocr:g5:v3"
            or outcome["event_version"] != 4
            or outcome["event_type"] != "OcrCompleted"
            or result["receipt_digest"] != receipt.body_digest
            or result["input_digest"] != input_digest
            or outcome["checksum"]["digest"] != input_digest
            or result["options_digest"] != outcome["options_digest"]
        ):
            raise CoordinationConflict("GENERAL_RESULT_BINDING")
        text = result["text"]
        if (
            not isinstance(text, str)
            or "\0" in text
            or len(text.encode()) > maximum_text_bytes
        ):
            raise CoordinationConflict("GENERAL_RESULT_LIMITS")
        payload = outcome["payload"]
        text_reference = payload["text"]
        if text_reference["representation"] == "inline":
            text_valid = text_reference["value"] == text
        else:
            text_valid = text_reference["artifact"]["digest"] == hashlib.sha256(
                text.encode(),
            ).hexdigest() and text_reference["artifact"]["byte_length"] == len(
                text.encode(),
            )
        present = payload["archive"]["present"]
        if (
            not text_valid
            or type(present) is not bool
            or present != archive_intent(attempt)
        ):
            raise CoordinationConflict("GENERAL_RESULT_BINDING")
        if not present:
            if result["working_archive"] is not None:
                raise CoordinationConflict("GENERAL_RESULT_BINDING")
            return None
        archive = base64.b64decode(result["working_archive"], validate=True)
        reference = payload["archive"]["artifact"]
        if (
            not 1 <= len(archive) <= maximum_pdf_bytes
            or not archive.startswith(b"%PDF-")
            or reference["digest"] != hashlib.sha256(archive).hexdigest()
            or reference["byte_length"] != len(archive)
        ):
            raise CoordinationConflict("GENERAL_RESULT_BINDING")
        return archive
    except (KeyError, TypeError, ValueError, OcrDeliveryReceipt.DoesNotExist):
        raise CoordinationConflict("GENERAL_RESULT_BINDING") from None
