"""Checkpoint and resume the original intake continuation under durable ownership.

Private checkpoint bytes bind input, metadata, receipt, options and archive to
one intake. Recovery distinguishes pre-effects, complete and uncertain effects;
only proven stopped/released owners and the matching ticket/epoch can resume.
Original ConsumerPlugin.run performs canonical persistence and final proof.
"""

import base64
import hashlib
import json
import math
import os
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from datetime import date
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from documents.ocr_application_waiters import proven_stopped
from documents.ocr_artifacts import _fsync_dir
from documents.ocr_artifacts import _write_file
from documents.ocr_coordination import MAXIMUM_GENERATION
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import process_identity
from documents.ocr_coordination import source_digest
from documents.ocr_coordination_models import OcrIntake
from documents.ocr_coordination_models import OcrMutation
from documents.ocr_delivery_models import OcrDeliveryReceipt

PROTOCOL = "i8-pre-effect/1"
COMPLETE_PROTOCOL = "i8-continuation-complete/1"
_resume = ContextVar("ocr_intake_continuation", default=None)


def _encode(value):
    """Encode only supported finite metadata types for durable restart without arbitrary object deserialization.

    Args:
        value: Value whose exact supported shape is checked or serialized.
    """
    if value is None or type(value) in (str, int, bool):
        return ["scalar", value]
    if type(value) is float and math.isfinite(value):
        return ["scalar", value]
    if type(value) in (date, datetime, Decimal):
        return [type(value).__name__, str(value)]
    if type(value) in (list, tuple):
        return [type(value).__name__, [_encode(item) for item in value]]
    if type(value) is dict:
        return ["dict", [[_encode(key), _encode(item)] for key, item in value.items()]]
    raise CoordinationConflict("I8_CHECKPOINT_METADATA_TYPE")


def _decode(value):
    """Restore only the closed scalar/date/decimal/container metadata representation.

    Args:
        value: Value whose exact supported shape is checked or serialized.
    """
    kind, item = value
    if kind == "scalar":
        if (
            item is None
            or type(item) in (str, int, bool)
            or (type(item) is float and math.isfinite(item))
        ):
            return item
    elif kind in {"date", "datetime", "Decimal"}:
        return {
            "date": date.fromisoformat,
            "datetime": datetime.fromisoformat,
            "Decimal": Decimal,
        }[kind](item)
    elif kind in {"list", "tuple"}:
        return {"list": list, "tuple": tuple}[kind](_decode(part) for part in item)
    elif kind == "dict":
        return {_decode(key): _decode(part) for key, part in item}
    raise CoordinationConflict("I8_CHECKPOINT_METADATA_TYPE")


def _json(value):
    """Serialize finite stable checkpoint JSON bytes.

    Args:
        value: Value whose exact supported shape is checked or serialized.
    """
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def binding(intake):
    """Bind continuation identity to the exact intake, request, generation, input and committed receipt/options.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
    """
    return {
        "intake_id": str(intake.pk),
        "request_id": str(intake.request_id),
        "generation": intake.generation,
        "input_sha256": intake.input_sha256,
        "initiator_pk": intake.initiator_pk,
        "request_fingerprint": intake.attempt.request_fingerprint,
        "receipt_id": intake.evidence["receipt_id"],
        "receipt_digest": intake.evidence["receipt_digest"],
        "options_digest": intake.evidence["options_digest"],
    }


def _directory(intake, checkpoint_id):
    """Build a canonical checkpoint path under private data storage while rejecting symbolic links.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
        checkpoint_id: Canonical private checkpoint identity.
    """
    root = Path(settings.DATA_DIR).resolve() / "ocr-intake-continuations"
    directory = root / str(intake.pk) / str(UUID(checkpoint_id))
    for path in (root, directory.parent, directory):
        if path.is_symlink():
            raise CoordinationConflict("I8_CHECKPOINT_PATH")
    return directory


def _read(path, maximum):
    """Read a finite nonempty regular checkpoint file and reject missing, linked or oversized content.

    Args:
        path: Private original, canonical or checkpoint file path.
        maximum: Finite byte or record bound enforced by this operation.
    """
    if (
        path.is_symlink()
        or not path.is_file()
        or not 1 <= path.stat().st_size <= maximum
    ):
        raise CoordinationConflict("I8_CHECKPOINT_INTEGRITY")
    with path.open("rb") as stream:
        content = stream.read(maximum + 1)
    if not 1 <= len(content) <= maximum:
        raise CoordinationConflict("I8_CHECKPOINT_INTEGRITY")
    return content


def capture_checkpoint(intake, consumer, owner_token):
    """Durably capture original source, metadata and checked archive before effects under a new checkpoint identity.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
        consumer: Current connector/continuation or intended trust consumer, as required by the containing operation.
        owner_token: Exact retained mutation or continuation owner expected by recovery.
    """
    if (
        consumer.input_doc.root_document_id is not None
        or consumer.input_doc.mailrule_id is not None
        or consumer.metadata.owner_id != intake.initiator_pk
        or consumer.unmodified_original is not None
        or Path(consumer.filename).name != consumer.filename
        or source_digest(consumer.working_copy) != intake.input_sha256
    ):
        raise CoordinationConflict("I8_CHECKPOINT_INPUT")
    checkpoint_id = str(uuid4())
    directory = _directory(intake, checkpoint_id)
    directory.mkdir(mode=0o700, parents=True)
    for path in (directory.parent.parent, directory.parent, directory):
        path.chmod(0o700)
        _fsync_dir(path.parent)
    maximum = (
        settings.OCR_GENERAL_MAXIMUM_INPUT_BYTES
        if intake.evidence.get(
            "general_ocr",
        )
        else 10485760
    )
    content = _read(consumer.input_doc.original_file, maximum)
    if hashlib.sha256(content).hexdigest() != intake.input_sha256:
        raise CoordinationConflict("I8_CHECKPOINT_INPUT")
    _write_file(directory / "input", content, exclusive=True, mode=0o600)
    stat = consumer.input_doc.original_file.stat()
    payload = {
        "protocol": PROTOCOL,
        "binding": binding(intake),
        "owner_token": str(owner_token),
        "metadata": _encode(asdict(consumer.metadata)),
        "source": int(consumer.input_doc.source),
        "original_name": consumer.input_doc.original_file.name,
        "original_path": str(consumer.input_doc.original_path)
        if getattr(consumer.input_doc, "original_path", None)
        else None,
        "filename": consumer.filename,
        "task_id": consumer.task_id,
        "atime_ns": stat.st_atime_ns,
        "mtime_ns": stat.st_mtime_ns,
        "archive_digest": intake.evidence["archive_digest"],
        "archive_bytes": intake.evidence["archive_bytes"],
        "text_digest": intake.evidence["text_digest"],
    }
    if payload["archive_digest"] is not None:
        archive = _read(
            Path(intake.evidence["archive_path"]),
            settings.OCR_I7_MAXIMUM_PDF_BYTES,
        )
        if (
            len(archive) != payload["archive_bytes"]
            or hashlib.sha256(archive).hexdigest() != payload["archive_digest"]
        ):
            raise CoordinationConflict("I8_CHECKPOINT_INTEGRITY")
        _write_file(directory / "archive", archive, exclusive=True, mode=0o600)
    raw = _json(payload)
    _write_file(directory / "checkpoint.json", raw, exclusive=True, mode=0o600)
    return {
        "protocol": PROTOCOL,
        "phase": "pre_effects",
        "checkpoint_id": checkpoint_id,
        "checkpoint_digest": hashlib.sha256(raw).hexdigest(),
        "epoch": 0,
    }


def read_checkpoint(intake):
    """Verify checkpoint hash, epoch, names and exact retained receipt/input/options/owner binding.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
    """
    proof = intake.evidence.get("continuation", {})
    if proof.get("protocol") != PROTOCOL:
        raise CoordinationConflict("I8_CHECKPOINT_PROOF_REQUIRED")
    if (
        type(proof.get("epoch")) is not int
        or not 0 <= proof["epoch"] < MAXIMUM_GENERATION
    ):
        raise CoordinationConflict("I8_CHECKPOINT_EPOCH")
    directory = _directory(intake, proof["checkpoint_id"])
    raw = _read(directory / "checkpoint.json", settings.OCR_I7_MAXIMUM_TEXT_BYTES)
    if hashlib.sha256(raw).hexdigest() != proof["checkpoint_digest"]:
        raise CoordinationConflict("I8_CHECKPOINT_INTEGRITY")
    payload = json.loads(raw)
    if (
        payload["protocol"] != PROTOCOL
        or payload["binding"] != binding(intake)
        or payload["owner_token"] != str(intake.mutation_id)
        or payload["text_digest"] != intake.evidence["text_digest"]
        or hashlib.sha256(intake.evidence["text"].encode()).hexdigest()
        != payload["text_digest"]
        or payload["archive_digest"] != intake.evidence["archive_digest"]
        or payload["archive_bytes"] != intake.evidence["archive_bytes"]
        or Path(payload["original_name"]).name != payload["original_name"]
        or Path(payload["filename"]).name != payload["filename"]
    ):
        raise CoordinationConflict("I8_CHECKPOINT_BINDING")
    return payload


@contextmanager
def restore_checkpoint(intake, payload, *, proof_key="continuation"):
    """Restore checked private source/archive and typed metadata inside a temporary continuation workspace.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
        payload: Saved connector/checkpoint representation for the selected operation.
        proof_key: Saved evidence field selecting the checked continuation protocol.
    """
    from documents.data_models import ConsumableDocument
    from documents.data_models import DocumentMetadataOverrides
    from documents.data_models import DocumentSource

    directory = _directory(intake, intake.evidence[proof_key]["checkpoint_id"])
    maximum = (
        settings.OCR_GENERAL_MAXIMUM_INPUT_BYTES
        if intake.evidence.get(
            "general_ocr",
        )
        else 10485760
    )
    content = _read(directory / "input", maximum)
    if hashlib.sha256(content).hexdigest() != intake.input_sha256:
        raise CoordinationConflict("I8_CHECKPOINT_INTEGRITY")
    with tempfile.TemporaryDirectory(
        prefix="ocr-i8-resume-",
        dir=settings.SCRATCH_DIR,
    ) as tmp:
        original = Path(tmp) / payload["original_name"]
        _write_file(original, content, exclusive=True, mode=0o600)
        os.utime(original, ns=(payload["atime_ns"], payload["mtime_ns"]))
        archive = None
        if payload["archive_digest"] is not None:
            content = _read(directory / "archive", settings.OCR_I7_MAXIMUM_PDF_BYTES)
            if (
                hashlib.sha256(content).hexdigest() != payload["archive_digest"]
                or len(content) != payload["archive_bytes"]
            ):
                raise CoordinationConflict("I8_CHECKPOINT_INTEGRITY")
            archive = Path(tmp) / "materialized.pdf"
            _write_file(archive, content, exclusive=True, mode=0o600)
        yield (
            ConsumableDocument(
                source=DocumentSource(payload["source"]),
                original_file=original,
                original_path=Path(payload["original_path"])
                if payload["original_path"]
                else None,
            ),
            DocumentMetadataOverrides(**_decode(payload["metadata"])),
            archive,
        )


def recovery_disposition(intake):
    """Classify proven pre-effects/complete recovery separately from live owners, missing proof and uncertain effects.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
    """
    if intake.evidence.get("publication_failure"):
        return "publication_rejected"
    if intake.evidence.get("remote_failure"):
        return "remote_failed"
    proof = intake.evidence.get("continuation", {})
    mutation = intake.mutation
    if (
        not isinstance(proof, dict)
        or proof.get("protocol") != PROTOCOL
        or type(proof.get("epoch")) is not int
        or not 0 <= proof["epoch"] < MAXIMUM_GENERATION
        or mutation is None
    ):
        return "proof_required"
    if mutation.state not in {"owned", "recovery_required"}:
        return "owner_changed"
    if not owner_inactive(intake):
        return "owner_not_stopped"
    witness = mutation.evidence.get("i8_completion", {})
    if witness.get("protocol") == COMPLETE_PROTOCOL:
        return "complete"
    if proof.get("phase") == "effects_started" or intake.evidence.get(
        "effects_started",
    ):
        return "effects_uncertain"
    if (
        proof.get("phase") != "pre_effects"
        or intake.canonical_pk is not None
        or mutation.roots != []
        or mutation.generations != {}
        or intake.evidence.get("receipt_incident")
    ):
        return "proof_required"
    if proof.get("failure"):
        return "continuation_failed"
    return "pre_effects"


def validate_saved_result(intake):
    """Rematerialize the same receipt through the ACL and require unchanged saved output identities and bytes.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
    """
    from documents import ocr_general
    from documents.ocr_intake import connector

    receipt = OcrDeliveryReceipt.objects.get(
        attempt=intake.attempt,
        disposition="received",
    )
    result = connector().materialize(intake.request_id)
    archive = (
        ocr_general.checked_result(
            intake.attempt,
            result,
            input_digest=intake.input_sha256,
            generation=intake.generation,
            maximum_text_bytes=settings.OCR_I7_MAXIMUM_TEXT_BYTES,
            maximum_pdf_bytes=settings.OCR_I7_MAXIMUM_PDF_BYTES,
        )
        if ocr_general.is_general(intake.attempt)
        else base64.b64decode(result["working_archive"], validate=True)
    )
    if (
        result["request_id"] != str(intake.request_id)
        or result["generation"] != intake.generation
        or result["receipt_id"] != receipt.pk
        or result["receipt_id"] != intake.evidence["receipt_id"]
        or result["receipt_digest"] != receipt.body_digest
        or hashlib.sha256(receipt.body.encode()).hexdigest() != receipt.body_digest
        or result["receipt_digest"] != intake.evidence["receipt_digest"]
        or result["input_digest"] != intake.input_sha256
        or result["options_digest"] != intake.evidence["options_digest"]
        or result["text"] != intake.evidence["text"]
        or (hashlib.sha256(archive).hexdigest() if archive is not None else None)
        != intake.evidence["archive_digest"]
    ):
        raise CoordinationConflict("I8_RECOVERY_EVIDENCE_CHANGED")


def owner_inactive(intake):
    """Require a proven stopped process or exact protocol/epoch owner-release evidence.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
    """
    mutation = intake.mutation
    release = mutation.evidence.get("i8_owner_exit", {})
    proof = intake.evidence.get("continuation", {})
    return proven_stopped(mutation.evidence.get("process")) or (
        proof.get("protocol") == PROTOCOL
        and release
        == {
            "protocol": PROTOCOL,
            "epoch": proof.get("epoch"),
            "process": mutation.evidence.get("process"),
        }
    )


def release_owner(intake_id):
    """Record process/epoch exit evidence only after the current mutation context has closed.

    Args:
        intake_id: Stable intake primary key.
    """
    from documents.ocr_coordination import _current

    if _current.get() is not None:
        return
    with transaction.atomic():
        row = OcrIntake.objects.select_for_update().get(pk=intake_id)
        if row.mutation_id is None or row.state == "applied":
            return
        mutation = OcrMutation.objects.select_for_update().get(pk=row.mutation_id)
        proof = row.evidence.get("continuation", {})
        if (
            proof.get("protocol") != PROTOCOL
            or mutation.evidence.get("process") != process_identity()
        ):
            return
        mutation.evidence = {
            **mutation.evidence,
            "i8_owner_exit": {
                "protocol": PROTOCOL,
                "epoch": proof["epoch"],
                "process": process_identity(),
            },
        }
        mutation.save(update_fields=["evidence"])


def resuming():
    """Report whether this task owns a checkpoint-restored intake continuation."""
    return _resume.get() is not None


def archive_intent(produce_archive):
    """Preserve saved archive intent while resuming instead of recalculating current options.

    Args:
        produce_archive: Saved archive intent expected by this continuation.
    """
    current = _resume.get()
    return current["archive_intent"] if current is not None else produce_archive


def resume_parser(intake, stack, consumer, parser):
    """Require current intake/epoch/process/source ownership and return checked output to the original parser seam.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
        stack: Caller-owned ExitStack keeping continuation/writer resources live.
        consumer: Current connector/continuation or intended trust consumer, as required by the containing operation.
        parser: Original parser or workspace facade borrowed by canonical continuation.
    """
    from documents import ocr_general
    from documents.ocr_application import RemoteDocumentParser
    from documents.ocr_application import load_materialization
    from documents.ocr_coordination import mutation_scope
    from documents.ocr_intake import IntakeParser
    from documents.ocr_intake import authorize
    from paperless.parsers.tesseract import RasterisedDocumentParser

    current = _resume.get()
    intake.refresh_from_db()
    proof = intake.evidence.get("continuation", {})
    if (
        current is None
        or str(intake.pk) != current["intake_id"]
        or proof["epoch"] != current["epoch"]
        or intake.state != "applying"
        or intake.mutation.evidence.get("process") != process_identity()
        or not (
            isinstance(parser, RasterisedDocumentParser)
            or (
                ocr_general.is_multiformat(intake.attempt)
                and isinstance(parser, RemoteDocumentParser)
                and parser.source_media_type
                == ocr_general.input_media_type(intake.attempt)
            )
        )
        or consumer.metadata.owner_id != intake.initiator_pk
        or source_digest(consumer.working_copy) != intake.input_sha256
    ):
        raise CoordinationConflict("I8_RESUME_OWNER")
    authorize(intake)
    load_materialization(intake)
    stack.enter_context(
        mutation_scope([], kind="remote-intake", token=intake.mutation_id),
    )
    return IntakeParser(parser, intake.evidence)


def run_continuation(intake, ticket):
    """Claim a matching recovery ticket and epoch, restore proven pre-effect state and run the original ConsumerPlugin continuation.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
        ticket: Durable recovery-delivery identity that must match before reclaim.
    """
    from contextlib import ExitStack

    from documents.consumer import ConsumerPlugin
    from documents.ocr_intake import _intake
    from documents.ocr_intake import authorize
    from documents.ocr_intake import complete
    from documents.plugins.helpers import ProgressManager

    if recovery_disposition(intake) != "pre_effects":
        return "held"
    read_checkpoint(intake)
    validate_saved_result(intake)
    with transaction.atomic():
        row = OcrIntake.objects.select_for_update().get(pk=intake.pk)
        mutation = OcrMutation.objects.select_for_update().get(pk=row.mutation_id)
        row.mutation = mutation
        if (
            row.state != "recovery_required"
            or row.evidence.get("recovery_delivery", {}).get("ticket") != ticket
        ):
            return "stale_delivery"
        if recovery_disposition(row) != "pre_effects":
            return "held"
        if binding(row) != binding(intake) or row.evidence != intake.evidence:
            raise CoordinationConflict("I8_RECOVERY_EVIDENCE_CHANGED")
        authorize(row)
        payload = read_checkpoint(row)
        proof = {
            **row.evidence["continuation"],
            "epoch": row.evidence["continuation"]["epoch"] + 1,
        }
        mutation.evidence = {
            **mutation.evidence,
            "process": process_identity(),
            "prior_process": mutation.evidence.get("process"),
            "prior_started_at": mutation.started_at.isoformat(),
        }
        mutation.evidence.pop("i8_owner_exit", None)
        mutation.started_at = timezone.now()
        mutation.state = "owned"
        mutation.save(update_fields=["state", "evidence", "started_at"])
        row.state = "applying"
        row.evidence = {
            **row.evidence,
            "continuation": proof,
            "recovery_delivery": {"ticket": ticket, "claimed": True},
        }
        row.save(update_fields=["state", "evidence"])
    try:
        with (
            restore_checkpoint(row, payload) as (doc, metadata, archive),
            ExitStack() as stack,
        ):
            stack.callback(release_owner, row.pk)
            with transaction.atomic():
                row = OcrIntake.objects.select_for_update().get(pk=row.pk)
                row.evidence = {
                    **row.evidence,
                    "archive_path": str(archive) if archive else None,
                }
                row.save(update_fields=["evidence"])
            state = _intake.set((row, stack))
            resume_state = _resume.set(
                {
                    "intake_id": str(row.pk),
                    "epoch": proof["epoch"],
                    "archive_intent": row.evidence.get("archive_intent", True),
                },
            )
            try:
                with ProgressManager(
                    filename=payload["filename"],
                    task_id=payload["task_id"],
                ) as status_mgr:
                    consumer = ConsumerPlugin(
                        doc,
                        metadata,
                        status_mgr,
                        Path(settings.SCRATCH_DIR),
                        payload["task_id"],
                    )
                    result = consumer.run()
                complete(row, result)
                return "applied"
            finally:
                _resume.reset(resume_state)
                _intake.reset(state)
    except BaseException:
        with transaction.atomic():
            row = OcrIntake.objects.select_for_update().get(pk=row.pk)
            if row.state != "applied":
                row.state = "recovery_required"
                row.evidence = {
                    **row.evidence,
                    "continuation": {
                        **row.evidence["continuation"],
                        "failure": "continuation_failed",
                    },
                }
                row.save(update_fields=["state", "evidence"])
        raise
