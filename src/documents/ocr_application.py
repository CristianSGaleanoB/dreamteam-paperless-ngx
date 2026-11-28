"""Apply receipt-bound OCR results through the original Django reprocess continuation.

Materialization validates and stages bytes but grants no writer authority. The
coordination store must claim the current document generation before effects.
The borrowed parser supplies ordinary lifecycle behavior while OCR output comes
from checked remote evidence; applied status follows complete continuation proof.
"""

import base64
import hashlib
import os
import shutil
import tempfile
from contextvars import ContextVar
from functools import wraps
from pathlib import Path

from django.conf import settings

from documents import ocr_general
from documents.ocr_application_waiters import close_continuation
from documents.ocr_application_waiters import own_continuation
from documents.ocr_backend import event
from documents.ocr_backend import existing_application_enabled
from documents.ocr_backend import retained
from documents.ocr_backend import selected
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination import _current
from documents.ocr_coordination import mutation_completed
from documents.ocr_coordination import mutation_scope
from documents.ocr_coordination import process_identity
from documents.ocr_coordination import source_digest
from documents.ocr_coordination_models import OcrApplication

_application = ContextVar("ocr_application", default=None)


def stage_materialized_result(
    request_id,
    result,
    *,
    maximum_text_bytes,
    maximum_pdf_bytes,
):
    """Check receipt-bound output identity and finite text/archive limits, durably stage bytes and mark application ready.

    Args:
        request_id: Stable request identity retained across publication, receipt and recovery.
        result: Receipt-bound materialized output or original continuation result.
        maximum_text_bytes: Finite UTF-8 materialized text bound.
        maximum_pdf_bytes: Finite materialized archive bound.
    """
    if not existing_application_enabled():
        raise CoordinationConflict("I7_APPLICATION_DISABLED")
    if maximum_text_bytes < 1 or maximum_pdf_bytes < 1:
        raise ValueError("I7_MATERIALIZATION_LIMITS")
    application = OcrApplication.objects.get(pk=request_id)
    if (
        result["request_id"] != str(application.pk)
        or result["generation"] != application.generation
        or result["input_digest"] != application.source_sha256
    ):
        raise CoordinationConflict("I7_RESULT_BINDING")
    text = result["text"]
    general = ocr_general.is_general(application.attempt)
    archive = (
        ocr_general.checked_result(
            application.attempt,
            result,
            input_digest=application.source_sha256,
            generation=application.generation,
            maximum_text_bytes=maximum_text_bytes,
            maximum_pdf_bytes=maximum_pdf_bytes,
        )
        if general
        else base64.b64decode(result["working_archive"], validate=True)
    )
    if (
        not isinstance(text, str)
        or "\0" in text
        or len(text.encode()) > maximum_text_bytes
        or (
            archive is not None
            and (
                not 1 <= len(archive) <= maximum_pdf_bytes
                or not archive.startswith(b"%PDF-")
            )
        )
    ):
        raise CoordinationConflict("I7_MATERIALIZATION_LIMITS")
    content_digest = hashlib.sha256(text.encode()).hexdigest()
    archive_digest = (
        hashlib.sha256(archive).hexdigest() if archive is not None else None
    )
    if application.state == "ready":
        evidence = application.evidence
        if (
            evidence.get("text_digest") != content_digest
            or evidence.get("archive_digest") != archive_digest
            or evidence.get("receipt_digest") != result["receipt_digest"]
            or application.receipt_id != result["receipt_id"]
        ):
            raise CoordinationConflict("I7_MATERIALIZATION_CONFLICT")
        return load_materialization(application)
    if application.state not in {"waiting", "outcome_unknown"}:
        raise CoordinationConflict("I7_APPLICATION_CLOSED")
    directory = Path(
        tempfile.mkdtemp(prefix=f"ocr-i7-{request_id}-", dir=settings.SCRATCH_DIR),
    )
    archive_path = directory / "working.pdf"
    if archive is not None:
        with archive_path.open("xb") as output:
            output.write(archive)
            output.flush()
            os.fsync(output.fileno())
        archive_path.chmod(0o600)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    CoordinationStore().ready(
        request_id,
        result["receipt_id"],
        {
            "receipt_digest": result["receipt_digest"],
            "input_digest": result["input_digest"],
            "options_digest": result["options_digest"],
            "text": text,
            "text_digest": content_digest,
            "archive_path": str(archive_path) if archive is not None else None,
            "archive_digest": archive_digest,
            "archive_bytes": len(archive) if archive is not None else None,
            **ocr_general.multiformat_evidence(application.attempt, result),
            **(
                {
                    "archive_present": archive is not None,
                    "archive_intent": ocr_general.archive_intent(application.attempt),
                    "archive_required": ocr_general.archive_required(
                        application.attempt,
                    ),
                    **(
                        {
                            "input_media_type": ocr_general.input_media_type(
                                application.attempt,
                            ),
                        }
                        if ocr_general.is_document(application.attempt)
                        else {}
                    ),
                }
                if general
                else {}
            ),
        },
    )
    return load_materialization(OcrApplication.objects.get(pk=request_id))


def load_materialization(application):
    """Revalidate materialized evidence and any private archive path, size and digests before reuse.


    Args:
        application: Retained existing-document application and its immutable request/evidence.
    """
    evidence = application.evidence
    if ocr_general.is_document(application.attempt) and evidence.get(
        "input_media_type",
    ) != ocr_general.input_media_type(application.attempt):
        raise CoordinationConflict("I7_MATERIALIZATION_INTEGRITY")
    required = evidence.get("archive_intent", True)
    if ocr_general.is_general(application.attempt):
        required = ocr_general.archive_required(application.attempt)
        if (
            evidence.get("archive_intent")
            is not ocr_general.archive_intent(application.attempt)
            or evidence.get("archive_required", required) is not required
            or evidence.get("archive_present", True) is not required
            or (
                ocr_general.is_multiformat(application.attempt)
                and ocr_general.evidence_extraction(evidence)
                != ocr_general.extraction_for_attempt(application.attempt)
            )
        ):
            raise CoordinationConflict("I7_MATERIALIZATION_INTEGRITY")
    if not evidence.get("archive_present", True):
        if (
            evidence.get("archive_path") is not None
            or evidence.get("archive_digest") is not None
            or evidence.get("archive_bytes") is not None
            or required is not False
            or hashlib.sha256(evidence["text"].encode()).hexdigest()
            != evidence["text_digest"]
        ):
            raise CoordinationConflict("I7_MATERIALIZATION_INTEGRITY")
        return evidence
    path = Path(evidence["archive_path"])
    if (
        not path.is_absolute()
        or not path.is_relative_to(Path(settings.SCRATCH_DIR).resolve())
        or path.is_symlink()
        or path.parent.is_symlink()
        or path.stat().st_size != evidence["archive_bytes"]
        or source_digest(path) != evidence["archive_digest"]
        or hashlib.sha256(evidence["text"].encode()).hexdigest()
        != evidence["text_digest"]
    ):
        raise CoordinationConflict("I7_MATERIALIZATION_INTEGRITY")
    return evidence


class MaterializedParser:
    """Expose checked remote text/archive/extraction through the original parser-facing continuation seam."""

    def __init__(self, borrowed, evidence):
        """Borrow parser lifecycle behavior and bind previously checked materialization evidence.

        Args:
            borrowed: Original parser lifecycle object whose non-OCR behavior remains available.
            evidence: Durable receipt, input, output or continuation evidence to validate.
        """
        self.borrowed = borrowed
        self.evidence = evidence

    def parse(self, document_path, mime_type, *, produce_archive):
        """Require the same saved MIME and archive intent without rerunning extraction or OCR.

        Args:
            document_path: Original source path supplied by the canonical parser lifecycle.
            mime_type: Declared original source media identity.
            produce_archive: Saved archive intent expected by this continuation.
        """
        if mime_type != self.evidence.get(
            "input_media_type",
            "application/pdf",
        ) or produce_archive != self.evidence.get(
            "archive_intent",
            True,
        ):
            raise CoordinationConflict("I7_ARCHIVE_COHORT_REQUIRED")

    def get_text(self):
        """Return the checked materialized text for original canonical persistence."""
        return self.evidence["text"]

    def get_archive_path(self):
        """Return the private checked working archive path, or None when saved policy requires no archive."""
        return (
            Path(self.evidence["archive_path"])
            if self.evidence.get("archive_present", True)
            else None
        )

    def get_date(self):
        """Use checked extraction date when available, otherwise delegate the retained route to the borrowed parser."""
        value = ocr_general.evidence_extraction(self.evidence)
        if value is None:
            return self.borrowed.get_date()
        import datetime

        return (
            datetime.datetime.fromisoformat(value["date"])
            if value["date"] is not None
            else None
        )

    def get_page_count(self, document_path, mime_type):
        """Return the source-appropriate canonical count from checked extraction or the retained parser fallback.

        Args:
            document_path: Original source path supplied by the canonical parser lifecycle.
            mime_type: Declared original source media identity.
        """
        value = ocr_general.evidence_extraction(self.evidence)
        return (
            value["canonical_page_count"]
            if value is not None
            else self.borrowed.get_page_count(document_path, mime_type)
        )

    def extract_metadata(self, document_path, mime_type):
        """Return checked source metadata or the retained parser metadata behavior.

        Args:
            document_path: Original source path supplied by the canonical parser lifecycle.
            mime_type: Declared original source media identity.
        """
        value = ocr_general.evidence_extraction(self.evidence)
        return (
            value["metadata"]
            if value is not None
            else self.borrowed.extract_metadata(document_path, mime_type)
        )

    def get_thumbnail(self, document_path, mime_type):
        """Create a canonical preview from checked source/archive evidence without executing remote OCR again.

        Args:
            document_path: Original source path supplied by the canonical parser lifecycle.
            mime_type: Declared original source media identity.
        """
        from documents.ocr_thumbnail import make_remote_thumbnail

        archive = self.get_archive_path()
        if self.evidence.get("multiformat") and mime_type in {
            "text/plain",
            "text/csv",
            "application/csv",
            "text/markdown",
        }:
            from PIL import Image
            from PIL import ImageDraw
            from PIL import ImageFont

            image = Image.new("RGB", (500, 500), "white")
            draw = ImageDraw.Draw(image)
            font = ImageFont.load_default()
            preview = "\n".join(
                line[:120] for line in self.get_text()[:4096].splitlines()[:40]
            )
            draw.multiline_text((10, 10), preview, fill="black", font=font)
            output = Path(self.borrowed.tempdir) / "remote-text.webp"
            image.save(output, format="WEBP")
            return output
        return make_remote_thumbnail(
            archive or document_path,
            self.borrowed.tempdir,
            "application/pdf" if archive else mime_type,
        )


def parser_for_reprocess(document, parser):
    """Substitute remote evidence only for the currently bound application/document.

    Args:
        document: Canonical Django document whose current identity or effects are checked.
        parser: Original parser or workspace facade borrowed by canonical continuation.
    """
    application = _application.get()
    if application is None:
        return parser
    if application.selected_pk != document.pk:
        raise CoordinationConflict("I7_TARGET_BINDING")
    if application.evidence.get("runtime_admission") and not ocr_general.is_multiformat(
        application.attempt,
    ):
        from paperless.parsers.tesseract import RasterisedDocumentParser

        if not isinstance(parser, RasterisedDocumentParser):
            raise CoordinationConflict("I7_UNSUPPORTED_PARSER")
    return MaterializedParser(parser, application.evidence)


class RemoteDocumentParser:
    """Own only a private parser workspace for independently processed documents; direct parse is forbidden."""

    name = "Independent document processing"
    version = "1"
    uses_remote_service = False
    remote_multiformat = True
    source_media_type = ""

    def __init__(self, logging_group=None):
        """Allocate the private continuation workspace without initializing a legacy OCR engine.

        Args:
            logging_group: Original parser logging context.
        """
        self.tempdir = Path(
            tempfile.mkdtemp(prefix="remote-document-", dir=settings.SCRATCH_DIR),
        )

    def __enter__(self):
        """Return the workspace-owning parser facade."""
        return self

    def __exit__(self, *args):
        """Remove the owned private workspace when the original continuation exits.

        Args:
            args: Original positional arguments forwarded unchanged by this wrapper.
        """
        shutil.rmtree(self.tempdir)

    def configure(self, context):
        """Accept the parser lifecycle configuration hook without applying local OCR settings.

        Args:
            context: Original parser lifecycle context.
        """
        return None

    @property
    def can_produce_archive(self):
        """Exclude source-text formats from archive-producing capability."""
        return self.source_media_type not in {
            "text/plain",
            "text/csv",
            "application/csv",
            "text/markdown",
        }

    @property
    def requires_pdf_rendition(self):
        """Report whether non-PDF/non-image archive-capable sources need a service-produced rendition."""
        return (
            self.source_media_type != "application/pdf"
            and not self.source_media_type.startswith("image/")
            and self.can_produce_archive
        )

    def parse(self, *args, **kwargs):
        """Reject direct parsing because receipt-bound independent results are required.

        Args:
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        raise CoordinationConflict("REMOTE_RESULT_REQUIRED")


def independent_parser_class(media):
    """Create a parser facade bound to the declared original source media.

    Args:
        media: Declared original source media identity.
    """

    class BoundRemoteDocumentParser(RemoteDocumentParser):
        """Bind the original source media while retaining the workspace-only parser behavior."""

        source_media_type = media

    return BoundRemoteDocumentParser


def remote_reprocess_parser_class(media):
    """Select the independent facade only for a matching saved multiformat application.

    Args:
        media: Declared original source media identity.
    """
    application = _application.get()
    if application is not None and ocr_general.is_multiformat(application.attempt):
        if media != ocr_general.input_media_type(application.attempt):
            raise CoordinationConflict("GENERAL_INPUT_BINDING")
        return independent_parser_class(media)
    return None


def reprocess_before_write():
    """Revalidate materialization and persist effects_started before canonical reprocess writes."""
    application = _application.get()
    if application is not None:
        load_materialization(application)
        CoordinationStore().application_checkpoint(
            application.pk,
            _current.get().token,
            "effects_started",
        )


def reprocess_task(function):
    """Wrap the original task with generation/continuation fencing while preserving ordinary legacy execution.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(document_id, *, remote_ocr=False, ocr_application_id=None):
        """Reuse retained remote materialization under a claimed writer token and mark applied only after complete continuation proof.

        Args:
            document_id: Selected canonical document primary key.
            remote_ocr: Existing workflow/reprocess explicit cloud-engine request; independent of destination selection.
            ocr_application_id: Retained authoritative application identity; omitted for ordinary legacy execution.
        """
        if ocr_application_id is None:
            selected("legacy", "i7-reprocess", "original_task")
            with mutation_scope(
                [document_id],
                kind="legacy-reprocess",
                explicit=True,
            ) as scope:
                result = function(document_id, remote_ocr=remote_ocr)
                if scope is not None and scope.completed and not scope.failed:
                    event(
                        "ocr.processing.completed",
                        backend="legacy",
                        cohort="i7-reprocess",
                    )
                return result
        if not existing_application_enabled():
            raise CoordinationConflict("I7_APPLICATION_DISABLED")
        application = OcrApplication.objects.get(pk=ocr_application_id)
        if application.selected_pk != document_id:
            raise CoordinationConflict("I7_TARGET_BINDING")
        if application.state == "applied":
            return None
        if application.state not in {"waiting", "outcome_unknown", "ready"}:
            retained(
                application.attempt,
                "i7-reprocess",
                application.state,
                CoordinationConflict("I7_APPLICATION_NOT_READY"),
            )
            raise CoordinationConflict("I7_APPLICATION_NOT_READY")
        selected(
            "remote",
            "i7-reprocess",
            "retained_attempt",
            attempt=application.attempt,
        )
        waiter = own_continuation(application.pk)
        try:
            if application.state != "ready":
                from documents.ocr_reprocess_connector import complete_connector

                complete_connector(application.pk)
            application.refresh_from_db()
            from documents.ocr_reprocess_connector import validate_reprocess_options

            validate_reprocess_options(application)
            load_materialization(application)
            token = CoordinationStore().claim(application.pk)
            state = _application.set(application)
            try:
                with mutation_scope(
                    [document_id],
                    kind="remote-reprocess",
                    explicit=True,
                    token=token,
                ):
                    result = function(
                        document_id,
                        remote_ocr=remote_ocr,
                        ocr_application_id=ocr_application_id,
                    )
                    scope = _current.get()
                    if scope.completed and not scope.failed:
                        completion = {
                            **(scope.completion_evidence or {}),
                            "parser_cleanup_finished": True,
                        }
                        CoordinationStore().application_checkpoint(
                            application.pk,
                            token,
                            "continuation_complete",
                            completion,
                        )
                        CoordinationStore().applied(
                            application.pk,
                            token,
                            completion,
                        )
                        event(
                            "ocr.remote.completed",
                            backend="remote",
                            cohort="i7-reprocess",
                            attempt=application.attempt,
                            recovery_state="applied",
                        )
                        event(
                            "ocr.processing.completed",
                            backend="remote",
                            cohort="i7-reprocess",
                            attempt=application.attempt,
                        )
                    return result
            finally:
                _application.reset(state)
        except Exception as error:
            application.refresh_from_db()
            retained(application.attempt, "i7-reprocess", application.state, error)
            raise
        finally:
            close_continuation(application.pk, waiter)

    return guarded


def reprocess_succeeded(document):
    """Verify canonical text/source/archive/thumbnail evidence and record original continuation completion.

    Args:
        document: Canonical Django document whose current identity or effects are checked.
    """
    scope = _current.get()
    if scope is None or scope.failed:
        return
    application = _application.get()
    if application is not None:
        evidence = application.evidence
        if (
            document.content != evidence["text"]
            or not ocr_general.verify_canonical_archive(document, evidence)
            or source_digest(document.source_path) != application.source_sha256
            or not document.thumbnail_path.is_file()
        ):
            raise CoordinationConflict("I7_CANONICAL_VERIFICATION")
        scope.completion_evidence = {
            "continuation_finished": True,
            "content_digest": hashlib.sha256(document.content.encode()).hexdigest(),
            "archive_digest": source_digest(document.archive_path)
            if document.archive_filename
            else None,
            **(
                {"archive_state": ocr_general.archive_state(document)}
                if ocr_general.is_general(application.attempt)
                else {}
            ),
            "archive_filename": document.archive_filename,
            "thumbnail_digest": source_digest(document.thumbnail_path),
            "process": process_identity(),
        }
    mutation_completed()
