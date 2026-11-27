"""Coordinate remote OCR inside the original new-document ingestion pipeline.

Stable ingress identity precedes remote registration. Django stages original
bytes and saved options, obtains receipt-bound materialization and substitutes a
parser view before original canonical persistence. Intake binding and complete
continuation evidence prevent a duplicate document from being created on replay.
Conclusive pre-registration unavailability can select legacy; admitted uncertainty
remains remote and requires recovery.
"""

import base64
import hashlib
import json
import logging
import os
import tempfile
import time
from contextlib import ExitStack
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import timedelta
from functools import wraps
from pathlib import Path
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import User
from django.db import DEFAULT_DB_ALIAS
from django.db import router
from django.db import transaction
from django.utils import timezone

from documents import ocr_general
from documents.ocr_application import MaterializedParser
from documents.ocr_application import load_materialization
from documents.ocr_artifacts import ArtifactVolume
from documents.ocr_backend import RemoteUnavailableBeforeAdmission
from documents.ocr_backend import admission_enabled
from documents.ocr_backend import check_remote_available
from documents.ocr_backend import event
from documents.ocr_backend import fallback
from documents.ocr_backend import retained
from documents.ocr_backend import selected
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination import _current
from documents.ocr_coordination import mutation_scope
from documents.ocr_coordination import process_identity
from documents.ocr_coordination import source_digest
from documents.ocr_coordination_models import OcrIntake
from documents.ocr_coordination_models import OcrMutation
from documents.ocr_coordination_models import OcrMutationTarget
from documents.ocr_delivery import DeliveryConflict
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_event_connector import OcrDeliveryCoordinator
from documents.ocr_event_connector import OcrReceiptStore
from documents.ocr_event_connector import RemoteOcrFailed
from documents.ocr_event_connector import _digest
from documents.ocr_event_connector import _json
from documents.ocr_event_connector import configured_connector
from documents.ocr_event_connector import raise_for_failed_outcome
from documents.ocr_reprocess_connector import eligible_options

_intake = ContextVar("ocr_intake", default=None)
COMPLETION_PROTOCOL = "i8-upload-completion/1"


def enabled():
    """Apply the public destination switch to new-intake admission."""
    return admission_enabled("OCR_I8_INTAKE_ENABLED")


def require_default_database():
    """Require canonical document and intake coordination records to share the default transaction database."""
    from documents.models import Document

    for model in (
        Document,
        OcrIntake,
        OcrDeliveryAttempt,
        OcrDeliveryReceipt,
        OcrMutation,
        OcrMutationTarget,
    ):
        if (
            router.db_for_read(model) != DEFAULT_DB_ALIAS
            or router.db_for_write(model) != DEFAULT_DB_ALIAS
        ):
            raise CoordinationConflict("I8_SHARED_DATABASE_REQUIRED")


def authorize(intake):
    """Recheck the intake initiator's active add-document authority.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
    """
    user = User.objects.filter(pk=intake.initiator_pk, is_active=True).first()
    if user is None or not user.has_perm("documents.add_document"):
        raise CoordinationConflict("I8_UPLOAD_AUTHORIZATION")


def allocate(task_id, input_doc, overrides):
    """Allocate or reuse a stable ingress-key intake, binding original digest, channel and owner before remote registration.

    Args:
        task_id: Original Celery ingress task identity retained in the intake key.
        input_doc: Original consumable source and ingress context.
        overrides: Original metadata/workflow overrides, including initiating owner.
    """
    from documents.data_models import DocumentSource

    environment = getattr(settings, "OCR_I8_ENVIRONMENT", "")
    if not task_id or not environment:
        return None
    require_default_database()
    key = f"consume:{environment}:{task_id}"
    existing = OcrIntake.objects.filter(ingress_key=key).first()
    channel = {
        DocumentSource.ApiUpload: "api_upload",
        DocumentSource.WebUI: "web_ui",
    }.get(input_doc.source)
    channel_eligible = (
        channel is not None
        and input_doc.root_document_id is None
        and input_doc.mailrule_id is None
    )
    if existing is None and (
        not enabled()
        or (not ocr_general.enabled() and task_id not in settings.OCR_I8_TASK_IDS)
        or not channel_eligible
    ):
        return None
    if not channel_eligible:
        raise CoordinationConflict("I8_INGRESS_CONFLICT")
    if not getattr(settings, "OCR_G1_ENABLED", False):
        raise CoordinationConflict("I8_COORDINATION_GATE_REQUIRED")
    if len(key) > 256 or overrides is None or overrides.owner_id is None:
        raise CoordinationConflict("I8_INGRESS_CONTEXT")
    path = input_doc.original_file
    if path.is_file():
        digest = source_digest(path)
        if (
            existing is None
            and not ocr_general.enabled()
            and digest not in settings.OCR_I8_SYNTHETIC_INPUT_SHA256S
        ):
            if existing is not None:
                raise CoordinationConflict("I8_INGRESS_CONFLICT")
            return None
    elif existing is not None:
        digest = existing.input_sha256
    else:
        return None
    with transaction.atomic():
        intake, _ = OcrIntake.objects.get_or_create(
            ingress_key=key,
            defaults={
                "intake_id": uuid4(),
                "request_id": uuid4(),
                "channel": channel,
                "input_sha256": digest,
                "original_path": str(path),
                "initiator_pk": overrides.owner_id,
                "evidence": {
                    "general_ocr": True,
                    **(
                        {"input_profile": settings.OCR_SERVICE_PROFILE}
                        if ocr_general.document_enabled()
                        else {}
                    ),
                }
                if ocr_general.enabled()
                else {},
            },
        )
        intake = OcrIntake.objects.select_for_update().get(pk=intake.pk)
        if (
            intake.input_sha256 != digest
            or intake.original_path != str(path)
            or intake.initiator_pk != overrides.owner_id
            or intake.channel != channel
        ):
            raise CoordinationConflict("I8_INGRESS_CONFLICT")
        authorize(intake)
        return intake


class G4ReceiptStore(OcrReceiptStore):
    """Bind authoritative intake receipts to an already admitted Django intake."""

    def register_intent(self, intent, *, route_revision):
        """Reject generic receipt-store intake admission.

        Args:
            intent: Saved Django-owned request context, options and original input descriptor.
            route_revision: Saved route revision identifying the accepted integration semantics.
        """
        raise CoordinationConflict("I8_ADMISSION_REQUIRED")

    def _check_intent(self, attempt):
        """Verify intent fingerprint and intake/request/generation/target binding.

        Args:
            attempt: Durable immutable request and publication state.
        """
        if _digest(attempt.request_body) != attempt.request_fingerprint:
            raise CoordinationConflict("INTENT_CORRUPT")
        intake = OcrIntake.objects.using(self.using).get(attempt=attempt)
        context = json.loads(attempt.request_body)["context"]
        if (
            context["document_id"] != f"intake:{intake.pk}"
            or context["request_id"] != str(intake.request_id)
            or intake.request_id != attempt.pk
            or context["purpose"] != "authoritative"
            or context["attempt_generation"] != intake.generation
            or attempt.generation != intake.generation
        ):
            raise CoordinationConflict("INTENT_CORRUPT")

    def commit_candidate(self, attempt, candidate):
        """Commit receipt under intake/target locks and retain receipt incidents as quarantine or recovery state.

        Args:
            attempt: Durable immutable request and publication state.
            candidate: Checked ACL delivery observation and ephemeral confirmation evidence.
        """
        observed = OcrIntake.objects.using(self.using).get(attempt=attempt)
        conflict = None
        receipt = None
        with transaction.atomic(using=self.using):
            if observed.canonical_pk is not None:
                CoordinationStore(using=self.using)._targets([observed.canonical_pk])
            intake = (
                OcrIntake.objects.using(self.using)
                .select_for_update()
                .get(attempt=attempt)
            )
            if intake.canonical_pk != observed.canonical_pk:
                raise CoordinationConflict("I8_TARGET_BINDING_CHANGED")
            self._check_intent(attempt)
            try:
                with transaction.atomic(using=self.using):
                    receipt = super().commit_candidate(attempt, candidate)
            except DeliveryConflict as error:
                conflict = error
            if conflict is not None or candidate["disposition"] == "quarantined":
                intake.evidence = {**intake.evidence, "receipt_incident": True}
                if intake.state != "applied":
                    intake.state = (
                        "quarantined"
                        if intake.mutation_id is None
                        else "recovery_required"
                    )
                    if intake.mutation_id is not None:
                        CoordinationStore(using=self.using).interrupted(
                            intake.mutation_id,
                            reason="RECEIPT_CONFLICT",
                        )
                intake.save(update_fields=["state", "evidence"])
        if conflict is not None:
            raise conflict
        return receipt


class G4Connector(OcrDeliveryCoordinator):
    """Use connector wire revision 3 for authoritative pre-document intake."""

    wire_version = 3

    def receive(self, request_id):
        """Reuse receipt-before-ACK exchange and persist matching acknowledgement evidence on the intake.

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
                with transaction.atomic():
                    intake = OcrIntake.objects.select_for_update().get(
                        request_id=request_id,
                    )
                    intake.evidence = {
                        **intake.evidence,
                        "receipt_confirmation": {
                            "receipt_id": receipt.pk,
                            "body_digest": receipt.body_digest,
                        },
                    }
                    intake.save(update_fields=["evidence"])
        return status

    def materialize(self, request_id):
        """Request checked intake bytes only for an already committed successful receipt or raise the bound remote failure.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        self._ready()
        attempt = self.store.get(request_id)
        self.store._check_intent(attempt)
        receipt = OcrDeliveryReceipt.objects.filter(
            attempt=attempt,
            disposition="received",
        ).first()
        if receipt is None:
            raise CoordinationConflict("I8_VALIDATED_RECEIPT_REQUIRED")
        result = self.client.call(
            {
                "version": 3,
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
        raise_for_failed_outcome(result, attempt, receipt)
        if result.get("status") != "materialized":
            raise CoordinationConflict("I8_MATERIALIZATION_REJECTED")
        return result["result"]


def connector():
    """Compose the active intake HTTP seam and finite materialization response bound."""
    catalog = Path(
        os.environ.get(
            "PAPERLESS_OCR_BRIDGE_CATALOG",
            Path(settings.BASE_DIR).parent / "specs/ocr-migration-design/contracts",
        ),
    )
    store = G4ReceiptStore(catalog)
    base = configured_connector(store)
    if base is None:
        raise CoordinationConflict("I8_CONNECTOR_DISABLED")
    base.client.endpoint = base.client.endpoint.rstrip("/") + "/intake"
    base.client.maximum_response_bytes = settings.OCR_I7_MAXIMUM_RESPONSE_BYTES
    return G4Connector(
        store,
        base.client,
        enabled=True,
        send_timeout_seconds=base.send_timeout,
        maximum_sends=base.maximum_sends,
    )


def register(intake, content, *, snapshot=None, media_type="application/pdf"):
    """Stage original bytes and atomically save immutable intake intent, correlation and selected provider/options.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
        content: Original bytes staged under their immutable input digest.
        snapshot: Saved resolved options wrapper; never recomputed during recovery.
        media_type: Original declared source media identity used by the saved route.
    """
    general = intake.evidence.get("general_ocr", False)
    maximum = settings.OCR_GENERAL_MAXIMUM_INPUT_BYTES if general else 10485760
    if general and not isinstance(snapshot, str):
        raise CoordinationConflict("GENERAL_OPTIONS_REQUIRED")
    if (
        hashlib.sha256(content).hexdigest() != intake.input_sha256
        or not 1 <= len(content) <= maximum
    ):
        raise CoordinationConflict("I8_INPUT_CHANGED")
    descriptor = ArtifactVolume(settings.OCR_I7_ARTIFACT_ROOT).stage_input(
        str(intake.request_id),
        content,
        holder_id="acl-obligation",
        maximum_input_bytes=maximum,
        media_type=media_type,
        profile=intake.evidence.get("input_profile", "general-document"),
    )
    with transaction.atomic():
        intake = OcrIntake.objects.select_for_update().get(pk=intake.pk)
        if intake.attempt_id is not None:
            return intake
        if intake.state != "allocated":
            raise CoordinationConflict("I8_INTAKE_CLOSED")
        authorize(intake)
        intent = {
            "context": {
                "event_id": str(uuid4()),
                "request_id": str(intake.request_id),
                "correlation_id": str(uuid4()),
                "document_id": f"intake:{intake.pk}",
                "attempt_generation": intake.generation,
                "purpose": "authoritative",
            },
            "snapshot": snapshot
            if general
            else Path(settings.OCR_I8_SNAPSHOT_FILE).read_text(),
            "input": descriptor,
            "deadline_seconds": settings.OCR_I7_EXECUTION_DEADLINE_SECONDS,
            "admission_expires_at": (
                timezone.now() + timedelta(seconds=settings.OCR_I7_WAIT_SECONDS)
            ).isoformat(),
        }
        raw = _json(intent)
        attempt = OcrDeliveryAttempt.objects.create(
            request_id=intake.request_id,
            request_event_id=intent["context"]["event_id"],
            generation=intake.generation,
            correlation_id=intent["context"]["correlation_id"],
            request_body=raw,
            request_fingerprint=_digest(raw),
            route_revision=ocr_general.MULTIFORMAT_INTAKE_ROUTE
            if intake.evidence.get("input_profile") == ocr_general.MULTIFORMAT_PROFILE
            else ocr_general.DOCUMENT_INTAKE_ROUTE
            if intake.evidence.get("input_profile") == ocr_general.DOCUMENT_PROFILE
            else ocr_general.INTAKE_ROUTE
            if general
            else "i8-g4-upload-v1",
        )
        intake.attempt = attempt
        intake.state = "waiting"
        intake.save(update_fields=["attempt", "state"])
        return intake


def raise_for_publication_rejection(intake, transport):
    """Retain conclusive no-publication rejection evidence before raising a visible intake failure.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
        transport: Existing C# connector or bounded historical publication transport.
    """
    with transaction.atomic():
        row = OcrIntake.objects.select_for_update().get(pk=intake.pk)
        attempt = OcrDeliveryAttempt.objects.select_for_update().get(pk=row.attempt_id)
        proof = transport.store.definitive_rejection(attempt)
        if (
            not isinstance(proof, dict)
            or row.mutation_id is not None
            or row.canonical_pk is not None
        ):
            return
        if row.state not in {"waiting", "outcome_unknown", "quarantined"}:
            return
        if row.state != "quarantined":
            attempt = transport.store.hold(
                attempt.pk,
                revision=attempt.revision,
                reason="PUBLICATION_REJECTED",
            )
            row.state = "quarantined"
            row.evidence = {
                **row.evidence,
                "publication_failure": proof,
                "automatic_recovery_hold": "publication_rejected",
            }
            row.save(update_fields=["state", "evidence"])
    raise CoordinationConflict("OCR_PUBLICATION_REJECTED:" + proof["safe_code"])


def materialize(intake, *, wait_for_result=True):
    """Dispatch/recover the same request, confirm a durable receipt and stage bounded verified outputs without canonical application.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
        wait_for_result: Whether to wait within the finite UI/task budget or perform one nonblocking recovery iteration.
    """
    transport = connector()
    raise_for_publication_rejection(intake, transport)
    deadline = time.monotonic() + settings.OCR_I7_WAIT_SECONDS
    for _ in range(transport.maximum_sends):
        if transport.dispatch(intake.request_id) in {"confirmed", "held", "rejected"}:
            break
    raise_for_publication_rejection(intake, transport)
    while not wait_for_result or time.monotonic() < deadline:
        intake.refresh_from_db()
        if intake.state == "ready":
            return intake
        if intake.state not in {"waiting", "outcome_unknown"}:
            raise CoordinationConflict("I8_INTAKE_CLOSED")
        receipt = OcrDeliveryReceipt.objects.filter(
            attempt_id=intake.request_id,
            disposition="received",
        ).first()
        confirmed = receipt is not None and intake.evidence.get(
            "receipt_confirmation",
        ) == {
            "receipt_id": receipt.pk,
            "body_digest": receipt.body_digest,
        }
        if confirmed or transport.receive(intake.request_id) == "acknowledged":
            try:
                result = transport.materialize(intake.request_id)
            except RemoteOcrFailed as error:
                with transaction.atomic():
                    row = OcrIntake.objects.select_for_update().get(pk=intake.pk)
                    if (
                        row.state not in {"waiting", "outcome_unknown"}
                        or row.mutation_id is not None
                    ):
                        raise CoordinationConflict("I8_INTAKE_CLOSED") from None
                    row.state = "recovery_required"
                    row.evidence = {
                        **row.evidence,
                        "remote_failure": error.failure,
                        "automatic_recovery_hold": "remote_failed",
                    }
                    row.save(update_fields=["state", "evidence"])
                event(
                    "ocr.remote.failed",
                    backend="remote",
                    cohort="i8",
                    attempt=intake.attempt,
                    safe_code=error.failure["safe_code"],
                    failure_category=error.failure["category"],
                    retryable=error.failure["retryable"],
                    fallback_decision="blocked",
                    level=logging.ERROR,
                )
                raise
            general = ocr_general.is_general(intake.attempt)
            archive = (
                ocr_general.checked_result(
                    intake.attempt,
                    result,
                    input_digest=intake.input_sha256,
                    generation=intake.generation,
                    maximum_text_bytes=settings.OCR_I7_MAXIMUM_TEXT_BYTES,
                    maximum_pdf_bytes=settings.OCR_I7_MAXIMUM_PDF_BYTES,
                )
                if general
                else base64.b64decode(result["working_archive"], validate=True)
            )
            text = result["text"]
            receipt = OcrDeliveryReceipt.objects.get(
                attempt_id=intake.request_id,
                disposition="received",
            )
            if (
                result["request_id"] != str(intake.request_id)
                or result["generation"] != intake.generation
                or result["receipt_id"] != receipt.pk
                or result["receipt_digest"] != receipt.body_digest
                or result["input_digest"] != intake.input_sha256
                or not isinstance(text, str)
                or "\0" in text
                or len(text.encode()) > settings.OCR_I7_MAXIMUM_TEXT_BYTES
                or (
                    archive is not None
                    and (
                        not 1 <= len(archive) <= settings.OCR_I7_MAXIMUM_PDF_BYTES
                        or not archive.startswith(b"%PDF-")
                    )
                )
            ):
                raise CoordinationConflict("I8_RESULT_BINDING")
            directory = Path(
                tempfile.mkdtemp(prefix="ocr-i8-", dir=settings.SCRATCH_DIR),
            )
            path = directory / "working.pdf"
            from documents.ocr_artifacts import _write_file

            if archive is not None:
                _write_file(path, archive, exclusive=True, mode=0o600)
            with transaction.atomic():
                intake = OcrIntake.objects.select_for_update().get(pk=intake.pk)
                if intake.state == "ready":
                    return intake
                if intake.state not in {"waiting", "outcome_unknown"}:
                    raise CoordinationConflict("I8_INTAKE_CLOSED")
                intake.evidence = {
                    **intake.evidence,
                    "text": text,
                    "text_digest": hashlib.sha256(text.encode()).hexdigest(),
                    "archive_path": str(path) if archive is not None else None,
                    "archive_digest": hashlib.sha256(archive).hexdigest()
                    if archive is not None
                    else None,
                    "archive_bytes": len(archive) if archive is not None else None,
                    **(
                        {
                            "archive_present": archive is not None,
                            "archive_intent": ocr_general.archive_intent(
                                intake.attempt,
                            ),
                            "archive_required": ocr_general.archive_required(
                                intake.attempt,
                            ),
                            **(
                                {
                                    "input_media_type": ocr_general.input_media_type(
                                        intake.attempt,
                                    ),
                                }
                                if ocr_general.is_document(intake.attempt)
                                else {}
                            ),
                        }
                        if general
                        else {}
                    ),
                    "receipt_id": receipt.pk,
                    "receipt_digest": receipt.body_digest,
                    "options_digest": result["options_digest"],
                    **ocr_general.multiformat_evidence(intake.attempt, result),
                }
                intake.state = "ready"
                intake.save(update_fields=["state", "evidence"])
                event(
                    "ocr.remote.materialized",
                    backend="remote",
                    cohort="i8",
                    attempt=intake.attempt,
                    receipt_id=receipt.pk,
                    text_bytes=len(text.encode()),
                    text_sha256=intake.evidence["text_digest"],
                    archive_bytes=intake.evidence["archive_bytes"],
                )
                return intake
        if not wait_for_result:
            return None
        time.sleep(min(0.1, max(0, deadline - time.monotonic())))
    OcrIntake.objects.filter(pk=intake.pk, state="waiting").update(
        state="outcome_unknown",
    )
    raise CoordinationConflict("I8_OUTCOME_UNKNOWN")


class IntakeParser(MaterializedParser):
    """Expose materialized output while delegating ordinary parser lifecycle attributes."""

    def __getattr__(self, name):
        """Delegate only attributes not supplied by the materialized-result facade.

        Args:
            name: Safe field/event name selected by the containing operation.
        """
        return getattr(self.borrowed, name)


def remote_intake_parser_class(media):
    """Select the independent facade for a supported new/retained multiformat intake, with pre-registration availability fallback.

    Args:
        media: Declared original source media identity.
    """
    current = _intake.get()
    if current is None:
        return None
    intake, stack = current
    if (
        intake.evidence.get("input_profile") != ocr_general.MULTIFORMAT_PROFILE
        or intake.state == "excluded"
    ):
        return None
    if media not in ocr_general.input_media_types(
        profile=ocr_general.MULTIFORMAT_PROFILE,
    ):
        raise CoordinationConflict("OCR_UNSUPPORTED_CAPABILITY")
    if intake.attempt_id is None:
        try:
            check_remote_available(connector)
        except RemoteUnavailableBeforeAdmission:
            exclude_to_legacy(intake, stack, unavailable=True)
            intake.state = "excluded"
            return None
    from documents.ocr_application import independent_parser_class

    return independent_parser_class(media)


def is_supported_intake(consumer, parser, produce_archive, intake):
    """Check saved cohort, parser capability, owner, original digest and finite source limits before registration.

    Args:
        consumer: Current connector/continuation or intended trust consumer, as required by the containing operation.
        parser: Original parser or workspace facade borrowed by canonical continuation.
        produce_archive: Saved archive intent expected by this continuation.
        intake: Stable Django intake and its saved intent/application evidence.
    """
    from paperless.parsers.tesseract import RasterisedDocumentParser

    general = intake.evidence.get("general_ocr", False)
    return not (
        (not general and not produce_archive)
        or (
            not isinstance(parser, RasterisedDocumentParser)
            and intake.evidence.get("input_profile") != ocr_general.MULTIFORMAT_PROFILE
        )
        or consumer.input_doc.mime_type
        not in ocr_general.input_media_types(
            profile=intake.evidence.get("input_profile", "general-pdf"),
        )
        or (not general and not eligible_options())
        or consumer.metadata.owner_id != intake.initiator_pk
        or (
            consumer.metadata.remote_ocr
            and intake.evidence.get("input_profile") != ocr_general.MULTIFORMAT_PROFILE
        )
        or source_digest(consumer.working_copy) != intake.input_sha256
        or consumer.working_copy.stat().st_size
        > (settings.OCR_GENERAL_MAXIMUM_INPUT_BYTES if general else 10485760)
    )


def exclude_to_legacy(intake, stack, *, unavailable=False, reason="unsupported"):
    """Record legacy selection only while intake is allocated with no remote attempt, then enter the original writer scope.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
        stack: Caller-owned ExitStack keeping continuation/writer resources live.
        unavailable: Whether conclusive pre-registration availability failure proves safe legacy selection.
        reason: Bounded safe hold/rejection classification.
    """
    with transaction.atomic():
        row = OcrIntake.objects.select_for_update().get(pk=intake.pk)
        if row.attempt_id is not None or row.state != "allocated":
            raise CoordinationConflict("I8_LEGACY_SELECTION_CONFLICT")
        row.state = "excluded"
        row.evidence = {
            **row.evidence,
            "i9_legacy_reason": "pre_admission_unavailable" if unavailable else reason,
        }
        row.save(update_fields=["state", "evidence"])
    from documents.ocr_writer_hooks import legacy_intake_scope

    stack.enter_context(legacy_intake_scope())
    if unavailable:
        fallback(
            "i8-g4-upload",
            request_id=str(intake.request_id),
            generation=intake.generation,
        )
    else:
        selected(
            "legacy",
            "i8-g4-upload",
            "unsupported_capability" if reason == "unsupported" else reason,
        )


def parser_for_intake(consumer, parser, produce_archive):
    """Register saved remote intent when eligible and substitute a receipt-bound parser under checkpointed mutation ownership.

    Args:
        consumer: Current connector/continuation or intended trust consumer, as required by the containing operation.
        parser: Original parser or workspace facade borrowed by canonical continuation.
        produce_archive: Saved archive intent expected by this continuation.
    """
    current = _intake.get()
    if current is None:
        return parser
    intake, stack = current
    from documents import ocr_intake_continuation as continuation

    if continuation.resuming():
        return continuation.resume_parser(intake, stack, consumer, parser)
    if intake.state == "excluded" and intake.attempt_id is None:
        return parser
    eligible = is_supported_intake(consumer, parser, produce_archive, intake)
    if intake.attempt_id is None and not eligible:
        from paperless.parsers.tesseract import RasterisedDocumentParser

        if intake.evidence.get("general_ocr") and (
            intake.evidence.get("input_profile") == ocr_general.MULTIFORMAT_PROFILE
            or isinstance(
                parser,
                RasterisedDocumentParser,
            )
        ):
            raise CoordinationConflict("OCR_UNSUPPORTED_CAPABILITY")
        exclude_to_legacy(
            intake,
            stack,
            reason="non_ocr_processing"
            if intake.evidence.get("general_ocr")
            else "unsupported",
        )
        return parser
    if not eligible:
        raise CoordinationConflict("I8_INPUT_CHANGED")
    if intake.attempt_id is None:
        try:
            if getattr(parser, "remote_multiformat", False) is not True:
                check_remote_available(connector)
        except RemoteUnavailableBeforeAdmission:
            exclude_to_legacy(intake, stack, unavailable=True)
            return parser
        from paperless.config import OcrConfig

        snapshot = (
            (
                ocr_general.multiformat_snapshot(
                    consumer.input_doc.mime_type,
                    consumer.filename
                    if hasattr(consumer, "filename")
                    else consumer.working_copy.name,
                    remote_ocr=consumer.metadata.remote_ocr,
                )
                if intake.evidence.get("input_profile")
                == ocr_general.MULTIFORMAT_PROFILE
                else ocr_general.options_snapshot(
                    OcrConfig(),
                    produce_archive,
                    profile=intake.evidence.get("input_profile", "general-pdf"),
                )
            )
            if intake.evidence.get("general_ocr")
            else None
        )
        content = (
            ocr_general.read_input(
                consumer.working_copy,
                settings.OCR_GENERAL_MAXIMUM_INPUT_BYTES,
            )
            if intake.evidence.get("general_ocr")
            else consumer.working_copy.read_bytes()
        )
        intake = register(
            intake,
            content,
            snapshot=snapshot,
            media_type=consumer.input_doc.mime_type,
        )
        selected("remote", "i8-g4-upload", "eligible", attempt=intake.attempt)
        event(
            "ocr.remote.started",
            backend="remote",
            cohort="i8-g4-upload",
            attempt=intake.attempt,
            recovery_state=intake.state,
        )
    from documents.ocr_intake_pending import capture_waiter

    capture_waiter(intake, consumer, stack)
    if intake.state != "ready":
        intake = materialize(intake)
    load_materialization(intake)
    if (
        intake.evidence.get("general_ocr")
        and produce_archive != intake.evidence["archive_intent"]
    ):
        raise CoordinationConflict("GENERAL_ARCHIVE_POLICY_CHANGED")
    token = uuid4()
    proof = continuation.capture_checkpoint(intake, consumer, token)
    with transaction.atomic():
        intake = OcrIntake.objects.select_for_update().get(pk=intake.pk)
        if intake.state != "ready" or intake.mutation_id is not None:
            raise CoordinationConflict("I8_ALREADY_CLAIMED")
        authorize(intake)
        OcrMutation.objects.create(
            token=token,
            roots=[],
            generations={},
            kind="legacy-intake",
            evidence={"process": process_identity(), "intake_id": str(intake.pk)},
        )
        intake.mutation_id = token
        intake.state = "applying"
        intake.evidence = {**intake.evidence, "continuation": proof}
        intake.save(update_fields=["mutation", "state", "evidence"])
    stack.enter_context(mutation_scope([], kind="remote-intake", token=token))
    _intake.set((intake, stack))
    return IntakeParser(parser, intake.evidence)


def before_write():
    """Revalidate checked output and persist effects_started before original canonical intake writes."""
    current = _intake.get()
    if current is None:
        return
    intake, _ = current
    if intake.mutation_id is not None:
        load_materialization(intake)
        with transaction.atomic():
            row = OcrIntake.objects.select_for_update().get(pk=intake.pk)
            if (
                row.state != "applying"
                or _current.get() is None
                or _current.get().token != row.mutation_id
                or row.mutation.evidence.get("process") != process_identity()
            ):
                raise CoordinationConflict("I8_BINDING_OWNER")
            proof = row.evidence.get("continuation")
            row.evidence = {**row.evidence, "effects_started": True}
            if proof is not None:
                from documents.ocr_intake_continuation import PROTOCOL

                if (
                    proof.get("protocol") != PROTOCOL
                    or proof.get("phase") != "pre_effects"
                ):
                    raise CoordinationConflict("I8_CHECKPOINT_PHASE")
                row.evidence["continuation"] = {**proof, "phase": "effects_started"}
            row.save(update_fields=["evidence"])
        intake.refresh_from_db()


@contextmanager
def creation_transaction():
    """Lock intake/request and recheck ownership and add permission inside original canonical creation."""
    current = _intake.get()
    if current is None or current[0].mutation_id is None:
        yield
        return
    intake, _ = current
    row = OcrIntake.objects.select_for_update().get(pk=intake.pk)
    OcrDeliveryAttempt.objects.select_for_update().get(pk=row.request_id)
    if (
        row.state != "applying"
        or row.canonical_pk is not None
        or _current.get().token != row.mutation_id
        or (
            row.evidence.get("continuation") is not None
            and row.mutation.evidence.get("process") != process_identity()
        )
    ):
        raise CoordinationConflict("I8_BINDING_OWNER")
    authorize(row)
    yield


def bind(document):
    """Bind the one newly created root to the retained intake within the canonical creation transaction.

    Args:
        document: Canonical Django document whose current identity or effects are checked.
    """
    current = _intake.get()
    if current is None or current[0].mutation_id is None:
        return
    intake, _ = current
    if not transaction.get_connection().in_atomic_block:
        raise CoordinationConflict("I8_BINDING_TRANSACTION")
    row = OcrIntake.objects.select_for_update().get(pk=intake.pk)
    if (
        row.state != "applying"
        or row.canonical_pk is not None
        or document.root_document_id is not None
    ):
        raise CoordinationConflict("I8_BINDING_CONFLICT")
    CoordinationStore().assert_owner(row.mutation_id, [document.pk])
    row.canonical_pk = document.pk
    row.canonical_version = f"row:{document.pk}:index:root"
    row.state = "bound"
    row.evidence = {**row.evidence, "commit_marker": "Bound"}
    row.save(update_fields=["canonical_pk", "canonical_version", "state", "evidence"])


def complete(intake, result):
    """Verify original consumer success and canonical artifacts before storing complete-continuation proof.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
        result: Receipt-bound materialized output or original continuation result.
    """
    from documents.models import Document

    intake.refresh_from_db()
    if intake.state != "bound" or result != {"document_id": intake.canonical_pk}:
        raise CoordinationConflict("I8_CONTINUATION_INCOMPLETE")
    document = Document.objects.get(pk=intake.canonical_pk)
    evidence = intake.evidence
    if (
        _current.get() is None
        or _current.get().failed
        or document.content != evidence["text"]
        or document.owner_id != intake.initiator_pk
        or source_digest(document.source_path) != intake.input_sha256
        or not ocr_general.verify_canonical_archive(document, evidence)
        or not document.thumbnail_path.is_file()
        or (not evidence.get("general_ocr") and document.page_count != 1)
        or (
            evidence.get("general_ocr")
            and not ocr_general.canonical_page_count_valid(document, intake.attempt)
        )
    ):
        raise CoordinationConflict("I8_CANONICAL_VERIFICATION")
    completion = {
        "protocol": COMPLETION_PROTOCOL,
        "process": process_identity(),
        "canonical_pk": document.pk,
        "text_digest": hashlib.sha256(document.content.encode()).hexdigest(),
        "source_digest": source_digest(document.source_path),
        "archive_digest": source_digest(document.archive_path)
        if document.archive_filename
        else None,
        **({"page_count": document.page_count} if evidence.get("general_ocr") else {}),
        "thumbnail_digest": source_digest(document.thumbnail_path),
        "continuation_complete": True,
        "parser_cleanup_finished": True,
    }
    with transaction.atomic():
        row = OcrIntake.objects.select_for_update().get(pk=intake.pk)
        if row.state != "bound" or row.mutation_id != intake.mutation_id:
            raise CoordinationConflict("I8_BINDING_OWNER")
        row.evidence = {**row.evidence, "completion": completion}
        row.save(update_fields=["evidence"])
        from documents.ocr_intake_continuation import COMPLETE_PROTOCOL
        from documents.ocr_intake_continuation import PROTOCOL
        from documents.ocr_intake_continuation import binding

        if row.evidence.get("continuation", {}).get("protocol") == PROTOCOL:
            mutation = OcrMutation.objects.select_for_update().get(pk=row.mutation_id)
            if mutation.evidence.get("process") != completion["process"]:
                raise CoordinationConflict("I8_BINDING_OWNER")
            mutation.evidence = {
                **mutation.evidence,
                "i8_completion": {
                    "protocol": COMPLETE_PROTOCOL,
                    "binding": binding(row),
                    "completion": completion,
                    "canonical_version": row.canonical_version,
                    "owner_token": str(row.mutation_id),
                    "checkpoint_digest": row.evidence["continuation"][
                        "checkpoint_digest"
                    ],
                    "epoch": row.evidence["continuation"]["epoch"],
                },
            }
            mutation.save(update_fields=["evidence"])
    finish(intake.pk)


def finish(intake_id):
    """Mark the bound intake applied only after full continuation and parser-cleanup proof under current ownership.

    Args:
        intake_id: Stable intake primary key.
    """
    intake = OcrIntake.objects.get(pk=intake_id)
    with transaction.atomic():
        CoordinationStore()._targets([intake.canonical_pk])
        row = OcrIntake.objects.select_for_update().get(pk=intake_id)
        if (
            row.state != "bound"
            or _current.get() is None
            or _current.get().token != row.mutation_id
            or row.evidence.get("completion", {}).get("protocol") != COMPLETION_PROTOCOL
            or row.evidence.get("completion", {}).get("continuation_complete")
            is not True
            or row.evidence.get("completion", {}).get("parser_cleanup_finished")
            is not True
        ):
            raise CoordinationConflict("I8_COMPLETION_PROOF_REQUIRED")
        CoordinationStore().finish_mutation(
            row.mutation_id,
            success=True,
            evidence={"i8_complete": True},
        )
        row.state = "applied"
        row.save(update_fields=["state"])


def intake_task(function):
    """Wrap original consumption with stable intake identity and retained recovery state.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(self, input_doc, overrides=None):
        """Reuse terminal intake identity, fence original continuation and retain failures without automatic admitted-work fallback.

        Args:
            input_doc: Original consumable source and ingress context.
            overrides: Original metadata/workflow overrides, including initiating owner.
        """
        intake = allocate(self.request.id, input_doc, overrides)
        if intake is None:
            selected(
                "legacy",
                "i8-g4-upload",
                "unsupported_capability" if enabled() else "admission_disabled",
                task_id=self.request.id,
            )
            result = function(self, input_doc, overrides)
            if isinstance(result, dict) and "document_id" in result:
                event(
                    "ocr.processing.completed",
                    backend="legacy",
                    cohort="i8-g4-upload",
                    task_id=self.request.id,
                )
            return result
        if intake.state == "excluded":
            return function(self, input_doc, overrides)
        if intake.attempt_id is not None:
            selected(
                "remote",
                "i8-g4-upload",
                "retained_" + intake.state,
                attempt=intake.attempt,
            )
        if intake.state == "applied":
            from documents.models import Document

            if not Document.objects.filter(pk=intake.canonical_pk).exists():
                raise CoordinationConflict("I8_DELETED_BINDING")
            return {"document_id": intake.canonical_pk}
        if intake.state == "duplicate":
            return intake.evidence["duplicate_result"]
        if intake.state == "quarantined" and intake.evidence.get("publication_failure"):
            raise_for_publication_rejection(intake, connector())
        if intake.state in {"applying", "bound", "recovery_required", "quarantined"}:
            retained(
                intake.attempt,
                "i8-g4-upload",
                intake.state,
                CoordinationConflict("I8_RECOVERY_REQUIRED"),
            )
            raise CoordinationConflict("I8_RECOVERY_REQUIRED")
        with ExitStack() as stack:
            from documents.ocr_intake_continuation import release_owner

            stack.callback(release_owner, intake.pk)
            state = _intake.set((intake, stack))
            try:
                result = function(self, input_doc, overrides)
                intake.refresh_from_db()
                if intake.mutation_id is not None:
                    complete(intake, result)
                    event(
                        "ocr.remote.completed",
                        backend="remote",
                        cohort="i8-g4-upload",
                        attempt=intake.attempt,
                        recovery_state="applied",
                    )
                    event(
                        "ocr.processing.completed",
                        backend="remote",
                        cohort="i8-g4-upload",
                        attempt=intake.attempt,
                    )
                elif isinstance(result, dict) and "duplicate_of" in result:
                    intake.state = "duplicate"
                    intake.evidence = {**intake.evidence, "duplicate_result": result}
                    intake.save(update_fields=["state", "evidence"])
                elif isinstance(result, dict) and "document_id" in result:
                    event(
                        "ocr.processing.completed",
                        backend="legacy",
                        cohort="i8-g4-upload",
                        task_id=self.request.id,
                    )
                return result
            except BaseException as error:
                intake.refresh_from_db()
                if intake.mutation_id is not None:
                    OcrIntake.objects.filter(pk=intake.pk).exclude(
                        state="applied",
                    ).update(state="recovery_required")
                if intake.attempt_id is not None:
                    intake.refresh_from_db()
                    retained(intake.attempt, "i8-g4-upload", intake.state, error)
                else:
                    event(
                        "ocr.remote.failed",
                        backend="remote",
                        cohort="i8-g4-upload",
                        request_id=str(intake.request_id),
                        failure_classification=type(error).__name__,
                        fallback_decision="blocked",
                        level=logging.ERROR,
                    )
                raise
            finally:
                _intake.reset(state)

    return guarded


def active():
    """Report whether the current task is running inside an intake coordination context."""
    return _intake.get() is not None
