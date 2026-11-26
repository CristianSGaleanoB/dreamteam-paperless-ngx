import base64
import copy
import datetime
import hashlib
import json
import os
from pathlib import Path

from django.conf import settings

from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import source_digest
from documents.ocr_delivery_models import OcrDeliveryReceipt

OPTIONS_PROTOCOL = "paperless-ocr-options/1"
REPROCESS_ROUTE = "general-pdf-reprocess-v1"
INTAKE_ROUTE = "general-pdf-intake-v1"
DOCUMENT_OPTIONS_PROTOCOL = "paperless-ocr-options/2"
DOCUMENT_PROFILE = "general-document"
DOCUMENT_REPROCESS_ROUTE = "general-document-reprocess-v1"
DOCUMENT_INTAKE_ROUTE = "general-document-intake-v1"
MULTIFORMAT_PROFILE = "general-multiformat"
MULTIFORMAT_OPTIONS_PROTOCOL = "paperless-ocr-options/3"
CLOUD_OPTIONS_PROTOCOL = "paperless-ocr-options/4"
MULTIFORMAT_INTAKE_ROUTE = "general-multiformat-intake-v1"
MULTIFORMAT_REPROCESS_ROUTE = "general-multiformat-reprocess-v1"


def enabled():
    return (
        getattr(settings, "OCR_SERVICE_MICROSERVICE_CONFIGURED", False)
        and settings.OCR_SERVICE_MICROSERVICE
        and getattr(settings, "OCR_SERVICE_PROFILE", "i7-synthetic")
        in {"general-pdf", DOCUMENT_PROFILE, MULTIFORMAT_PROFILE}
    )


def document_enabled():
    return enabled() and settings.OCR_SERVICE_PROFILE in {
        DOCUMENT_PROFILE,
        MULTIFORMAT_PROFILE,
    }


def input_media_types(*, profile=None):
    selected_profile = profile or settings.OCR_SERVICE_PROFILE
    if selected_profile not in {DOCUMENT_PROFILE, MULTIFORMAT_PROFILE}:
        return frozenset({"application/pdf"})
    catalog = Path(
        os.environ.get(
            "PAPERLESS_OCR_BRIDGE_CATALOG",
            Path(settings.BASE_DIR).parent / "specs/ocr-migration-design/contracts",
        ),
    )
    try:
        manifest = json.loads(
            (
                catalog
                / (
                    "profiles/general-document.v2.json"
                    if selected_profile == MULTIFORMAT_PROFILE
                    else "profiles/general-document.v1.json"
                )
            ).read_text(),
        )
        media = manifest["input"]["media_types"]
        if (
            manifest["id"] != DOCUMENT_PROFILE
            or manifest["revision"]
            != (2 if selected_profile == MULTIFORMAT_PROFILE else 1)
            or not isinstance(media, list)
            or not media
            or not all(isinstance(value, str) and value for value in media)
        ):
            raise ValueError
        return frozenset(media)
    except (OSError, KeyError, TypeError, ValueError):
        raise CoordinationConflict("OCR_CAPABILITY_CONFIGURATION") from None


def is_general(attempt):
    return attempt.route_revision in {
        REPROCESS_ROUTE,
        INTAKE_ROUTE,
        DOCUMENT_REPROCESS_ROUTE,
        DOCUMENT_INTAKE_ROUTE,
        MULTIFORMAT_REPROCESS_ROUTE,
        MULTIFORMAT_INTAKE_ROUTE,
    }


def is_document(attempt):
    return attempt.route_revision in {
        DOCUMENT_REPROCESS_ROUTE,
        DOCUMENT_INTAKE_ROUTE,
        MULTIFORMAT_REPROCESS_ROUTE,
        MULTIFORMAT_INTAKE_ROUTE,
    }


def media_types_for_intent(intent, route_revision):
    if route_revision not in {
        DOCUMENT_REPROCESS_ROUTE,
        DOCUMENT_INTAKE_ROUTE,
        MULTIFORMAT_REPROCESS_ROUTE,
        MULTIFORMAT_INTAKE_ROUTE,
    }:
        return frozenset({"application/pdf"})
    try:
        snapshot = json.loads(intent["snapshot"])
        media = intent["input"]["media_type"]
        if snapshot["protocol"] not in (
            {MULTIFORMAT_OPTIONS_PROTOCOL, CLOUD_OPTIONS_PROTOCOL}
            if route_revision in {MULTIFORMAT_REPROCESS_ROUTE, MULTIFORMAT_INTAKE_ROUTE}
            else {DOCUMENT_OPTIONS_PROTOCOL}
        ) or media not in input_media_types(
            profile=MULTIFORMAT_PROFILE
            if route_revision in {MULTIFORMAT_REPROCESS_ROUTE, MULTIFORMAT_INTAKE_ROUTE}
            else DOCUMENT_PROFILE,
        ):
            raise ValueError
        return frozenset({media})
    except (KeyError, TypeError, ValueError):
        raise CoordinationConflict("GENERAL_INPUT_BINDING") from None


def media_types_for_attempt(attempt):
    if not is_document(attempt):
        return frozenset({"application/pdf"})
    if (
        hashlib.sha256(attempt.request_body.encode()).hexdigest()
        != attempt.request_fingerprint
    ):
        raise CoordinationConflict("INTENT_CORRUPT")
    return media_types_for_intent(
        json.loads(attempt.request_body),
        attempt.route_revision,
    )


def input_media_type(attempt):
    return next(iter(media_types_for_attempt(attempt)))


def canonical_page_count_valid(document, attempt):
    media = input_media_type(attempt)
    if document.mime_type != media:
        return False
    if is_multiformat(attempt):
        extraction = extraction_for_attempt(attempt)
        return document.page_count == extraction["canonical_page_count"]
    if media == "application/pdf":
        return type(document.page_count) is int and document.page_count > 0
    return document.page_count is None


def read_input(path, maximum):
    with path.open("rb") as source:
        content = source.read(maximum + 1)
    if not 1 <= len(content) <= maximum:
        raise CoordinationConflict("OCR_INPUT_BUDGET")
    return content


def options_snapshot(
    config,
    archive_intent,
    *,
    profile=None,
    file_name="document",
    archive_policy=None,
):
    selected = profile or settings.OCR_SERVICE_PROFILE
    value = {
        "protocol": MULTIFORMAT_OPTIONS_PROTOCOL
        if selected == MULTIFORMAT_PROFILE
        else DOCUMENT_OPTIONS_PROTOCOL
        if selected == DOCUMENT_PROFILE
        else OPTIONS_PROTOCOL,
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
    }
    if selected == MULTIFORMAT_PROFILE:
        value["document_options"] = {
            "file_name": Path(file_name).name,
            "time_zone": settings.TIME_ZONE,
            "mail_layout": getattr(settings, "EMAIL_PARSE_DEFAULT_LAYOUT", 1) or 1,
            "archive_policy": archive_policy
            or ("always" if archive_intent else "never"),
        }
        cloud_pin = getattr(settings, "OCR_SERVICE_CLOUD_POLICY_DIGEST", "")
        if cloud_pin:
            if not isinstance(cloud_pin, str) or len(cloud_pin) != 64 or not set(cloud_pin) <= set("0123456789abcdef"):
                raise CoordinationConflict("OCR_CLOUD_POLICY_CONFIGURATION")
            value["protocol"] = CLOUD_OPTIONS_PROTOCOL
            value["execution_policy"] = {
                "provider_id": "azure-document-intelligence",
                "revision": 1,
                "manifest_digest": cloud_pin,
            }
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def archive_intent(attempt):
    intent = json.loads(attempt.request_body)
    return json.loads(intent["snapshot"])["archive_intent"]


def archive_required(attempt):
    if not is_multiformat(attempt):
        return archive_intent(attempt)
    intent = json.loads(attempt.request_body)
    snapshot = json.loads(intent["snapshot"])
    return extraction_archive_required(snapshot, extraction_for_attempt(attempt))


def multiformat_enabled():
    return enabled() and settings.OCR_SERVICE_PROFILE == MULTIFORMAT_PROFILE


def is_multiformat(attempt):
    return attempt.route_revision in {
        MULTIFORMAT_INTAKE_ROUTE,
        MULTIFORMAT_REPROCESS_ROUTE,
    }


def extraction_archive_required(snapshot, extraction):
    policy = snapshot["document_options"]["archive_policy"]
    if policy in {"required", "always"}:
        return True
    if policy in {"never", "text-only"}:
        return False
    if policy == "auto":
        if (
            extraction["source_media_type"] == "application/pdf"
            and type(extraction["source_has_text"]) is bool
        ):
            return not extraction["source_has_text"]
        if extraction["source_media_type"].startswith("image/"):
            return True
    raise CoordinationConflict("GENERAL_EXTRACTION_BINDING")


def validate_extraction(value, media):
    try:
        fields = {
            "source_media_type",
            "date",
            "metadata",
            "archive_metadata",
            "source_page_count",
            "source_frame_count",
            "rendition_page_count",
            "canonical_page_count",
            "source_has_text",
            "method",
        }
        if (
            not isinstance(value, dict)
            or set(value) != fields
            or value["source_media_type"] != media
        ):
            raise ValueError
        for name in (
            "source_page_count",
            "source_frame_count",
            "rendition_page_count",
            "canonical_page_count",
        ):
            if value[name] is not None and (
                type(value[name]) is not int or not 1 <= value[name] <= 2_147_483_647
            ):
                raise ValueError
        for entries in (value["metadata"], value["archive_metadata"]):
            if not isinstance(entries, list) or len(entries) > 1024:
                raise ValueError
            for entry in entries:
                if set(entry) != {"namespace", "prefix", "key", "value"} or any(
                    not isinstance(item, str) or "\0" in item for item in entry.values()
                ):
                    raise ValueError
        if value["date"] is not None:
            date = datetime.datetime.fromisoformat(value["date"])
            if date.tzinfo is None:
                raise ValueError
        if (
            value["source_has_text"] is not None
            and type(value["source_has_text"]) is not bool
        ):
            raise ValueError
        if value["method"] not in {
            "ocr",
            "text_extraction",
            "conversion",
            "document_processing",
        }:
            raise ValueError
        text_input = media in {
            "text/plain",
            "text/csv",
            "application/csv",
            "text/markdown",
        }
        if media == "application/pdf":
            if (
                value["source_page_count"] is None
                or value["canonical_page_count"] != value["source_page_count"]
                or value["source_frame_count"] is not None
            ):
                raise ValueError
        elif media.startswith("image/"):
            if (
                value["source_frame_count"] is None
                or value["source_page_count"] is not None
                or value["canonical_page_count"] is not None
            ):
                raise ValueError
        elif text_input:
            if any(
                value[name] is not None
                for name in (
                    "source_page_count",
                    "source_frame_count",
                    "rendition_page_count",
                    "canonical_page_count",
                )
            ):
                raise ValueError
        elif (
            value["rendition_page_count"] is None
            or value["canonical_page_count"] != value["rendition_page_count"]
        ):
            raise ValueError
        return copy.deepcopy(value)
    except (KeyError, TypeError, ValueError):
        raise CoordinationConflict("GENERAL_EXTRACTION_BINDING") from None


def multiformat_evidence(attempt, result):
    if not is_multiformat(attempt):
        return {}
    extraction = validate_extraction(result["extraction"], input_media_type(attempt))
    return {
        "multiformat": True,
        "extraction": extraction,
        "extraction_digest": extraction_digest(extraction),
    }


def extraction_digest(value):
    return hashlib.sha256(
        json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode(),
    ).hexdigest()


def evidence_extraction(evidence):
    if not evidence.get("multiformat"):
        return None
    value = evidence.get("extraction")
    if not isinstance(value, dict) or extraction_digest(value) != evidence.get(
        "extraction_digest",
    ):
        raise CoordinationConflict("GENERAL_EXTRACTION_BINDING")
    return copy.deepcopy(value)


def extraction_for_attempt(attempt):
    try:
        receipt = OcrDeliveryReceipt.objects.get(
            attempt=attempt,
            disposition="received",
        )
        if hashlib.sha256(receipt.body.encode()).hexdigest() != receipt.body_digest:
            raise ValueError
        outcome = json.loads(receipt.body)
        if (
            outcome["schema_id"] != (
                "urn:sd6:ocr:g5:v6"
                if json.loads(json.loads(attempt.request_body)["snapshot"])["protocol"] == CLOUD_OPTIONS_PROTOCOL
                else "urn:sd6:ocr:g5:v5"
            )
            or outcome["event_type"] != "OcrCompleted"
        ):
            raise ValueError
        return validate_extraction(
            outcome["payload"]["extraction"],
            input_media_type(attempt),
        )
    except (KeyError, ValueError, TypeError, OcrDeliveryReceipt.DoesNotExist):
        raise CoordinationConflict("GENERAL_EXTRACTION_BINDING") from None


def resolved_archive_policy(media, config):
    if media in {"text/plain", "text/csv", "application/csv", "text/markdown"}:
        return "text-only"
    if media != "application/pdf" and not media.startswith("image/"):
        return "required"
    return str(config.archive_file_generation)


def select_archive_intent(parser, media, path, *, legacy):
    if getattr(parser, "remote_multiformat", False) is not True:
        return legacy(parser, media, path)
    from paperless.config import OcrConfig

    return resolved_archive_policy(media, OcrConfig()) not in {"never", "text-only"}


def multiformat_snapshot(media, file_name, *, profile=MULTIFORMAT_PROFILE):
    from paperless.config import OcrConfig

    config = OcrConfig()
    policy = resolved_archive_policy(media, config)
    return options_snapshot(
        config,
        policy not in {"never", "text-only"},
        profile=profile,
        file_name=file_name,
        archive_policy=policy,
    )


def stored_metadata_for_document(document):
    from documents.ocr_coordination_models import OcrApplication
    from documents.ocr_coordination_models import OcrIntake

    if not getattr(settings, "OCR_G1_ENABLED", False):
        return None
    rows = list(
        OcrApplication.objects.filter(
            selected_pk=document.pk,
            state="applied",
            attempt__route_revision=MULTIFORMAT_REPROCESS_ROUTE,
        ),
    )
    rows += list(
        OcrIntake.objects.filter(
            canonical_pk=document.pk,
            state="applied",
            attempt__route_revision=MULTIFORMAT_INTAKE_ROUTE,
        ),
    )
    if not rows:
        return None
    digest = source_digest(document.source_path)
    for row in sorted(rows, key=lambda value: value.created_at, reverse=True):
        expected = (
            row.source_sha256 if isinstance(row, OcrApplication) else row.input_sha256
        )
        if expected != digest:
            continue
        extraction = evidence_extraction(row.evidence)
        if extraction is None or extraction != extraction_for_attempt(row.attempt):
            raise CoordinationConflict("GENERAL_EXTRACTION_BINDING")
        archive = None
        if document.has_archive_version and row.evidence.get(
            "archive_digest",
        ) == source_digest(document.archive_path):
            archive = extraction["archive_metadata"]
        return extraction["metadata"], archive
    return None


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
        snapshot = json.loads(intent["snapshot"])
        cloud = is_multiformat(attempt) and snapshot["protocol"] == CLOUD_OPTIONS_PROTOCOL
        expected_schema = (
            "urn:sd6:ocr:g5:v6"
            if cloud
            else "urn:sd6:ocr:g5:v5"
            if is_multiformat(attempt)
            else "urn:sd6:ocr:g5:v4"
            if is_document(attempt)
            else "urn:sd6:ocr:g5:v3"
        )
        expected_version = (
            7 if cloud else 6 if is_multiformat(attempt) else 5 if is_document(attempt) else 4
        )
        expected_protocol = (
            CLOUD_OPTIONS_PROTOCOL
            if cloud
            else MULTIFORMAT_OPTIONS_PROTOCOL
            if is_multiformat(attempt)
            else DOCUMENT_OPTIONS_PROTOCOL
            if is_document(attempt)
            else OPTIONS_PROTOCOL
        )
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
            or outcome["schema_id"] != expected_schema
            or outcome["event_version"] != expected_version
            or snapshot["protocol"] != expected_protocol
            or cloud and outcome["snapshot"]["execution_policy"] != snapshot["execution_policy"]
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
        expected_archive = archive_intent(attempt)
        if is_multiformat(attempt):
            extraction = validate_extraction(
                payload["extraction"],
                input_media_type(attempt),
            )
            if result.get("extraction") != extraction:
                raise CoordinationConflict("GENERAL_EXTRACTION_BINDING")
            expected_archive = extraction_archive_required(snapshot, extraction)
        if not text_valid or type(present) is not bool or present != expected_archive:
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
