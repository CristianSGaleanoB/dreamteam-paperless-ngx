"""Admit and complete bounded remote OCR for an existing Django document.

Current permissions/source identity are checked before saving authoritative
intent. Frozen synthetic/scoped routes retain their own restrictions; General
multiformat snapshots preserve the existing Local/Azure UI/workflow choice.
Receipt-backed materialization does not itself claim or write the document.
"""

import hashlib
import json
import logging
import os
import time
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from documents import ocr_general
from documents.ocr_application_receipts import OcrApplicationStore
from documents.ocr_artifacts import ArtifactVolume
from documents.ocr_backend import RemoteUnavailableBeforeAdmission
from documents.ocr_backend import admission_enabled
from documents.ocr_backend import check_remote_available
from documents.ocr_backend import event
from documents.ocr_backend import fallback
from documents.ocr_backend import selected
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination import source_digest
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_delivery import DeliveryConflict
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_event_connector import OcrDeliveryCoordinator
from documents.ocr_event_connector import configured_connector
from documents.ocr_event_connector import raise_for_failed_outcome
from paperless.config import OcrConfig

SCOPED_OPTIONS_ROUTE = "i7-reprocess-scoped-v2"
SCOPED_OPTIONS_PROTOCOL = "i7-scoped-options/1"


def eligible_options():
    """Recognize the frozen synthetic force-English PDF option cohort only."""
    config = OcrConfig()
    return (
        str(config.mode) == "force"
        and config.language == "eng"
        and str(config.output_type) == "pdf"
        and str(config.archive_file_generation) == "always"
        and str(config.clean) == "none"
        and not config.deskew
        and not config.rotate
        and config.pages is None
        and config.image_dpi is None
        and config.max_image_pixel is None
        and config.rotate_threshold == 12
        and str(config.color_conversion_strategy) == "RGB"
        and config.user_args is None
    )


def _scoped_options_evidence(document, snapshot, snapshot_sha256, source_sha256):
    """Bind an explicitly supplied synthetic options snapshot to current source and archive-cohort evidence.

    Args:
        document: Canonical Django document whose current identity or effects are checked.
        snapshot: Saved resolved options wrapper; never recomputed during recovery.
        snapshot_sha256: Explicit immutable options snapshot digest.
        source_sha256: SHA-256 identity of the original canonical source.
    """
    from documents.consumer import should_produce_archive
    from paperless.parsers.tesseract import RasterisedDocumentParser

    if (
        not isinstance(snapshot, str)
        or not isinstance(snapshot_sha256, str)
        or len(snapshot_sha256) != 64
        or not set(snapshot_sha256) <= set("0123456789abcdef")
    ):
        raise CoordinationConflict("I7_SCOPED_OPTIONS_INVALID")
    try:
        digest = hashlib.sha256(snapshot.encode()).hexdigest()
    except UnicodeError:
        raise CoordinationConflict("I7_SCOPED_OPTIONS_INVALID") from None
    if digest != snapshot_sha256:
        raise CoordinationConflict("I7_SCOPED_OPTIONS_INVALID")
    with RasterisedDocumentParser() as parser:
        if not should_produce_archive(parser, document.mime_type, document.source_path):
            raise CoordinationConflict("I7_ARCHIVE_COHORT_REQUIRED")
    return {
        "protocol": SCOPED_OPTIONS_PROTOCOL,
        "document_id": document.pk,
        "source_sha256": source_sha256,
        "snapshot_sha256": snapshot_sha256,
    }


def validate_reprocess_options(application):
    """Recheck saved archive/options evidence before application without recomputing the accepted provider choice.


    Args:
        application: Retained existing-document application and its immutable request/evidence.
    """
    attempt = application.attempt
    evidence = application.evidence
    if ocr_general.is_multiformat(attempt):
        document = CoordinationStore()._document(
            application.selected_pk,
            media_types=ocr_general.media_types_for_attempt(attempt),
        )
        intent = json.loads(attempt.request_body)
        snapshot = json.loads(intent["snapshot"])
        if (
            ocr_general.resolved_archive_policy(document.mime_type, OcrConfig())
            != snapshot["document_options"]["archive_policy"]
        ):
            raise CoordinationConflict("GENERAL_ARCHIVE_POLICY_CHANGED")
        return
    if ocr_general.is_general(attempt):
        from documents.consumer import should_produce_archive
        from paperless.parsers.tesseract import RasterisedDocumentParser

        document = CoordinationStore()._document(
            application.selected_pk,
            media_types=ocr_general.media_types_for_attempt(attempt),
        )
        with RasterisedDocumentParser() as parser:
            expected = should_produce_archive(
                parser,
                document.mime_type,
                document.source_path,
            )
        if expected != ocr_general.archive_intent(attempt) or (
            not expected
            and not ocr_general.verify_canonical_archive(
                document,
                {**evidence, "archive_present": False},
            )
        ):
            CoordinationStore().reject_before_claim(
                application.pk,
                reason="GENERAL_ARCHIVE_POLICY_CHANGED",
            )
            raise CoordinationConflict("GENERAL_ARCHIVE_POLICY_CHANGED")
        return
    if (
        not attempt.route_revision.startswith("i7-reprocess-scoped-")
        and "options_scope" not in evidence
    ):
        if evidence.get("runtime_admission") and not eligible_options():
            CoordinationStore().reject_before_claim(
                application.pk,
                reason="I7_RUNTIME_OPTIONS_CHANGED",
            )
            raise CoordinationConflict("I7_RUNTIME_OPTIONS_CHANGED")
        return
    scope = evidence.get("options_scope")
    if (
        attempt.route_revision != SCOPED_OPTIONS_ROUTE
        or not isinstance(scope, dict)
        or evidence.get("runtime_admission") != "g5-force-eng/1"
    ):
        raise CoordinationConflict("I7_SCOPED_OPTIONS_INVALID")
    try:
        intent = json.loads(attempt.request_body)
        context = intent["context"]
        bound = (
            hashlib.sha256(attempt.request_body.encode()).hexdigest()
            == attempt.request_fingerprint
            and application.pk == attempt.pk
            and application.target_id == application.selected_pk
            and context["request_id"] == str(attempt.pk)
            and context["event_id"] == str(attempt.request_event_id)
            and context["correlation_id"] == str(attempt.correlation_id)
            and context["document_id"] == str(application.selected_pk)
            and context["purpose"] == "authoritative"
            and type(context["attempt_generation"]) is int
            and context["attempt_generation"]
            == attempt.generation
            == application.generation
            and intent["input"]["digest"] == application.source_sha256
        )
        snapshot = intent["snapshot"]
    except (KeyError, TypeError, ValueError):
        raise CoordinationConflict("I7_SCOPED_OPTIONS_INVALID") from None
    if not bound:
        raise CoordinationConflict("I7_SCOPED_OPTIONS_INVALID")
    document = CoordinationStore()._document(application.selected_pk)
    digest = source_digest(document.source_path)
    if digest != application.source_sha256 or scope != _scoped_options_evidence(
        document,
        snapshot,
        scope.get("snapshot_sha256"),
        digest,
    ):
        raise CoordinationConflict("I7_SCOPED_OPTIONS_INVALID")


def admit_reprocess(document_ids, user, *, remote_ocr=False):
    """Authorize one eligible source, snapshot options/provider, stage held bytes and save authoritative intent before dispatch.

    Args:
        document_ids: Selected canonical document IDs resolved to their root targets.
        remote_ocr: Existing workflow/reprocess explicit cloud-engine request; independent of destination selection.
        user: Current initiating Django user whose document permission is checked.
    """
    general = ocr_general.enabled()
    document_profile = ocr_general.document_enabled()
    scoped = getattr(settings, "OCR_I7_SCOPED_OPTIONS_ENABLED", False)
    if (
        not admission_enabled("OCR_I7_APPLICATION_ENABLED")
        or user is None
        or (remote_ocr and not ocr_general.multiformat_enabled())
        or len(document_ids) != 1
        or (not general and document_ids[0] not in settings.OCR_I7_DOCUMENT_IDS)
        or (not general and not scoped and not eligible_options())
    ):
        selected(
            "legacy",
            "i7-reprocess",
            "unsupported_capability"
            if admission_enabled("OCR_I7_APPLICATION_ENABLED")
            else "admission_disabled",
        )
        return {}
    store = CoordinationStore()
    if general:
        try:
            store._document(
                document_ids[0],
                media_types=ocr_general.input_media_types(),
            )
        except CoordinationConflict as error:
            if str(error) != "G1_INELIGIBLE_ROOT":
                raise
            from documents.models import Document
            from paperless.parsers.tesseract import RasterisedDocumentParser

            candidate = Document.objects.filter(pk=document_ids[0]).first()
            if (
                not ocr_general.multiformat_enabled()
                and candidate is not None
                and candidate.mime_type
                not in RasterisedDocumentParser.supported_mime_types()
            ):
                selected("legacy", "general-reprocess", "non_ocr_processing")
                return {}
            raise CoordinationConflict("OCR_UNSUPPORTED_CAPABILITY") from error
    document = store._eligible(
        document_ids[0],
        user.pk,
        media_types=ocr_general.input_media_types() if general else None,
    )
    token = store._begin([document.pk], kind="snapshot", advance=False, admission=True)
    registered = False
    try:
        maximum = settings.OCR_GENERAL_MAXIMUM_INPUT_BYTES if general else 10485760
        if general and document.source_path.stat().st_size > maximum:
            raise CoordinationConflict("OCR_INPUT_BUDGET")
        content = (
            ocr_general.read_input(document.source_path, maximum)
            if general
            else document.source_path.read_bytes()
        )
        if len(content) > maximum or (
            not general
            and hashlib.sha256(content).hexdigest()
            not in settings.OCR_I7_SYNTHETIC_INPUT_SHA256S
        ):
            store.finish_mutation(
                token,
                success=True,
                evidence={"ineligible_before_publication": True},
            )
            selected("legacy", "i7-reprocess", "unsupported_input")
            return {}
        snapshot = None
        scope = None
        if scoped and not general:
            if (
                len(settings.OCR_I7_DOCUMENT_IDS) != 1
                or len(settings.OCR_I7_SYNTHETIC_INPUT_SHA256S) != 1
            ):
                raise CoordinationConflict("I7_SCOPED_OPTIONS_INVALID")
            try:
                snapshot = (
                    Path(settings.OCR_I7_SNAPSHOT_FILE).read_bytes().decode("utf-8")
                )
            except (OSError, UnicodeError, TypeError):
                raise CoordinationConflict("I7_SCOPED_OPTIONS_INVALID") from None
            scope = _scoped_options_evidence(
                document,
                snapshot,
                settings.OCR_I7_SCOPED_SNAPSHOT_SHA256,
                hashlib.sha256(content).hexdigest(),
            )
        if ocr_general.multiformat_enabled():
            snapshot = ocr_general.multiformat_snapshot(
                document.mime_type,
                document.original_filename or document.source_path.name,
                remote_ocr=remote_ocr,
            )
        elif general:
            from documents.consumer import should_produce_archive
            from paperless.parsers.tesseract import RasterisedDocumentParser

            with RasterisedDocumentParser() as parser:
                snapshot = ocr_general.options_snapshot(
                    OcrConfig(),
                    should_produce_archive(
                        parser,
                        document.mime_type,
                        document.source_path,
                    ),
                )
        try:
            check_remote_available(application_connector)
        except RemoteUnavailableBeforeAdmission:
            store.finish_mutation(
                token,
                success=True,
                evidence={"i9_fallback_before_registration": True},
            )
            fallback("i7-reprocess", target_id=document.pk)
            return {}
        request_id = uuid4()
        descriptor = ArtifactVolume(settings.OCR_I7_ARTIFACT_ROOT).stage_input(
            str(request_id),
            content,
            holder_id="acl-obligation",
            maximum_input_bytes=maximum,
            media_type=document.mime_type,
            profile=settings.OCR_SERVICE_PROFILE if general else "general-document",
        )
        generation = store.inspect(document.pk)["generation"] + 1
        intent = {
            "context": {
                "event_id": str(uuid4()),
                "request_id": str(request_id),
                "correlation_id": str(uuid4()),
                "document_id": str(document.pk),
                "attempt_generation": generation,
                "purpose": "authoritative",
            },
            "snapshot": snapshot
            if scoped or general
            else Path(settings.OCR_I7_SNAPSHOT_FILE).read_text(),
            "input": descriptor,
            "deadline_seconds": settings.OCR_I7_EXECUTION_DEADLINE_SECONDS,
            "admission_expires_at": (
                timezone.now() + timedelta(seconds=settings.OCR_I7_WAIT_SECONDS)
            ).isoformat(),
        }
        registered = True
        application = store.register_application(
            intent,
            user_id=user.pk,
            origin_reference=request_id,
            route_revision=ocr_general.MULTIFORMAT_REPROCESS_ROUTE
            if ocr_general.multiformat_enabled()
            else ocr_general.DOCUMENT_REPROCESS_ROUTE
            if document_profile
            else ocr_general.REPROCESS_ROUTE
            if general
            else SCOPED_OPTIONS_ROUTE
            if scoped
            else "i7-reprocess-v2",
            snapshot_token=token,
            admission_evidence={
                "runtime_admission": "general-document/2"
                if ocr_general.multiformat_enabled()
                else "general-document/1"
                if document_profile
                else "general-pdf/1"
                if general
                else "g5-force-eng/1",
                **(
                    {"retained_archive": ocr_general.archive_state(document)}
                    if general
                    else {}
                ),
                **({"options_scope": scope} if scoped and not general else {}),
            },
        )
        selected("remote", "i7-reprocess", "eligible", attempt=application.attempt)
        event(
            "ocr.remote.started",
            backend="remote",
            cohort="i7-reprocess",
            attempt=application.attempt,
            recovery_state=application.state,
        )
        return {"ocr_application_id": str(application.pk)}
    except BaseException as error:
        if not registered:
            store.finish_mutation(
                token,
                success=True,
                evidence={"staging_failed_no_canonical_effects": True},
            )
        event(
            "ocr.remote.failed",
            backend="remote",
            cohort="i7-reprocess",
            target_id=document.pk,
            failure_classification=type(error).__name__,
            fallback_decision="blocked",
            level=logging.ERROR,
        )
        raise


class OcrApplicationConnector(OcrDeliveryCoordinator):
    """Use connector wire revision 2 for authoritative existing-document reprocessing."""

    wire_version = 2

    def receive(self, request_id):
        """Commit receipt-before-ACK and retain exact confirmation evidence on its canonical application.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        status = super().receive(request_id)
        if status == "acknowledged":
            receipt = OcrDeliveryReceipt.objects.filter(
                attempt_id=request_id,
                disposition="received",
            ).first()
            if receipt is not None:
                application = OcrApplication.objects.get(pk=request_id)
                with transaction.atomic():
                    CoordinationStore()._targets([application.target_id])
                    application = OcrApplication.objects.select_for_update().get(
                        pk=request_id,
                    )
                    application.evidence = {
                        **application.evidence,
                        "receipt_confirmation": {
                            "receipt_id": receipt.pk,
                            "body_digest": receipt.body_digest,
                        },
                    }
                    application.save(update_fields=["evidence"])
        return status

    def materialize(self, request_id):
        """Request checked result bytes from the ACL using the committed receipt and original intent.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        self._ready()
        attempt = self.store.get(request_id)
        self.store._check_intent(attempt)
        receipt = OcrDeliveryReceipt.objects.get(
            attempt_id=request_id,
            disposition="received",
        )
        response = self.client.call(
            {
                "version": 2,
                "operation": "materialize",
                "intent": json.loads(attempt.request_body),
                "receipt": {
                    "receipt_id": receipt.pk,
                    "event_id": str(receipt.event_id),
                    "body_digest": receipt.body_digest,
                    "disposition": receipt.disposition,
                },
                "outcome": receipt.body,
            },
        )
        raise_for_failed_outcome(response, attempt, receipt)
        if response.get("status") != "materialized":
            raise DeliveryConflict("I7_MATERIALIZATION_REJECTED")
        return response["result"]


def application_connector():
    """Compose the existing-document HTTP seam with authoritative receipt storage and bounded response size."""
    catalog = Path(
        os.environ.get(
            "PAPERLESS_OCR_BRIDGE_CATALOG",
            Path(settings.BASE_DIR).parent / "specs/ocr-migration-design/contracts",
        ),
    )
    store = OcrApplicationStore(catalog)
    base = configured_connector(store)
    if base is None:
        raise CoordinationConflict("I7_CONNECTOR_DISABLED")
    base.client.endpoint = base.client.endpoint.rstrip("/") + "/reprocess"
    base.client.maximum_response_bytes = settings.OCR_I7_MAXIMUM_RESPONSE_BYTES
    return OcrApplicationConnector(
        store,
        base.client,
        enabled=True,
        send_timeout_seconds=base.send_timeout,
        maximum_sends=base.maximum_sends,
    )


def complete_connector(request_id):
    """Bound dispatch/wait for the retained identity, stage verified output and retain outcome_unknown on timeout.

    Args:
        request_id: Stable request identity retained across publication, receipt and recovery.
    """
    from documents.ocr_application import stage_materialized_result

    connector = application_connector()
    deadline = time.monotonic() + settings.OCR_I7_WAIT_SECONDS
    for _ in range(connector.maximum_sends):
        status = connector.dispatch(request_id)
        if status in {"confirmed", "held", "rejected"}:
            break
    while time.monotonic() < deadline:
        application = OcrApplication.objects.get(pk=request_id)
        if application.state not in {"waiting", "outcome_unknown"}:
            raise CoordinationConflict("I7_APPLICATION_CLOSED")
        received = OcrDeliveryReceipt.objects.filter(
            attempt_id=request_id,
            disposition="received",
        ).first()
        confirmation = application.evidence.get("receipt_confirmation", {})
        confirmed = received is not None and confirmation == {
            "receipt_id": received.pk,
            "body_digest": received.body_digest,
        }
        if confirmed or connector.receive(request_id) == "acknowledged":
            result = connector.materialize(request_id)
            stage_materialized_result(
                request_id,
                result,
                maximum_text_bytes=settings.OCR_I7_MAXIMUM_TEXT_BYTES,
                maximum_pdf_bytes=settings.OCR_I7_MAXIMUM_PDF_BYTES,
            )
            return
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    with transaction.atomic():
        application = OcrApplication.objects.select_for_update().get(pk=request_id)
        if application.state == "waiting":
            application.state = "outcome_unknown"
            application.save(update_fields=["state"])
    raise CoordinationConflict("I7_OUTCOME_UNKNOWN")
