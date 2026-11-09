import base64
import hashlib
import os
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
            **(
                {
                    "archive_present": archive is not None,
                    "archive_intent": ocr_general.archive_intent(application.attempt),
                }
                if general
                else {}
            ),
        },
    )
    return load_materialization(OcrApplication.objects.get(pk=request_id))


def load_materialization(application):
    evidence = application.evidence
    if not evidence.get("archive_present", True):
        if (
            evidence.get("archive_path") is not None
            or evidence.get("archive_digest") is not None
            or evidence.get("archive_bytes") is not None
            or evidence.get("archive_intent") is not False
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
    def __init__(self, borrowed, evidence):
        self.borrowed = borrowed
        self.evidence = evidence

    def parse(self, document_path, mime_type, *, produce_archive):
        if mime_type != "application/pdf" or produce_archive != self.evidence.get(
            "archive_intent",
            True,
        ):
            raise CoordinationConflict("I7_ARCHIVE_COHORT_REQUIRED")

    def get_text(self):
        return self.evidence["text"]

    def get_archive_path(self):
        return (
            Path(self.evidence["archive_path"])
            if self.evidence.get("archive_present", True)
            else None
        )

    def get_thumbnail(self, document_path, mime_type):
        return self.borrowed.get_thumbnail(
            self.get_archive_path() or document_path,
            mime_type,
        )


def parser_for_reprocess(document, parser):
    application = _application.get()
    if application is None:
        return parser
    if application.selected_pk != document.pk:
        raise CoordinationConflict("I7_TARGET_BINDING")
    if application.evidence.get("runtime_admission"):
        from paperless.parsers.tesseract import RasterisedDocumentParser

        if not isinstance(parser, RasterisedDocumentParser):
            raise CoordinationConflict("I7_UNSUPPORTED_PARSER")
    return MaterializedParser(parser, application.evidence)


def reprocess_before_write():
    application = _application.get()
    if application is not None:
        load_materialization(application)
        CoordinationStore().application_checkpoint(
            application.pk,
            _current.get().token,
            "effects_started",
        )


def reprocess_task(function):
    @wraps(function)
    def guarded(document_id, *, remote_ocr=False, ocr_application_id=None):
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
