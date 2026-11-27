"""Retain intake context while the remote terminal outcome is still pending.

The checkpoint precedes canonical effects and keeps original input/metadata for
restart. Recovery obtains the same receipt-bound materialization and promotes
it to a pre-effect continuation; it never silently processes the input locally.
"""

import hashlib
import json
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from django.conf import settings
from django.db import transaction

from documents.ocr_application import load_materialization
from documents.ocr_application_waiters import proven_stopped
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import process_identity
from documents.ocr_coordination import source_digest
from documents.ocr_coordination_models import OcrIntake
from documents.ocr_coordination_models import OcrMutation
from documents.ocr_intake_continuation import _directory
from documents.ocr_intake_continuation import _encode
from documents.ocr_intake_continuation import _fsync_dir
from documents.ocr_intake_continuation import _json
from documents.ocr_intake_continuation import _read
from documents.ocr_intake_continuation import _write_file
from documents.ocr_intake_continuation import capture_checkpoint
from documents.ocr_intake_continuation import release_owner
from documents.ocr_intake_continuation import restore_checkpoint

PROTOCOL = "i8-awaiting-outcome/1"


def binding(intake):
    """Verify intent integrity and bind pending context to exact intake/request/generation/input identity.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
    """
    if (
        hashlib.sha256(intake.attempt.request_body.encode()).hexdigest()
        != intake.attempt.request_fingerprint
    ):
        raise CoordinationConflict("I8_PENDING_INTENT_INTEGRITY")
    return {
        "intake_id": str(intake.pk),
        "request_id": str(intake.request_id),
        "generation": intake.generation,
        "input_sha256": intake.input_sha256,
        "initiator_pk": intake.initiator_pk,
        "request_fingerprint": intake.attempt.request_fingerprint,
    }


def read_checkpoint(intake):
    """Verify the pending checkpoint hash, protocol, source names and retained request binding.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
    """
    proof = intake.evidence.get("pending_continuation", {})
    if proof.get("protocol") != PROTOCOL:
        raise CoordinationConflict("I8_PENDING_CHECKPOINT_REQUIRED")
    directory = _directory(intake, proof["checkpoint_id"])
    raw = _read(directory / "pending.json", settings.OCR_I7_MAXIMUM_TEXT_BYTES)
    if hashlib.sha256(raw).hexdigest() != proof["checkpoint_digest"]:
        raise CoordinationConflict("I8_PENDING_CHECKPOINT_INTEGRITY")
    payload = json.loads(raw)
    if (
        payload["protocol"] != PROTOCOL
        or payload["binding"] != binding(intake)
        or Path(payload["original_name"]).name != payload["original_name"]
        or Path(payload["filename"]).name != payload["filename"]
    ):
        raise CoordinationConflict("I8_PENDING_CHECKPOINT_BINDING")
    return payload


def recovery_disposition(intake):
    """Identify safely awaiting-outcome work while retaining live owners, incidents and missing proof.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
    """
    if intake.evidence.get("publication_failure"):
        return "publication_rejected"
    if intake.evidence.get("remote_failure"):
        return "remote_failed"
    if (
        intake.state not in {"waiting", "outcome_unknown", "ready", "recovery_required"}
        or intake.mutation_id is not None
        or intake.canonical_pk is not None
        or intake.evidence.get("effects_started")
        or intake.evidence.get("receipt_incident")
    ):
        return "proof_required"
    proof = intake.evidence.get("pending_continuation", {})
    if not isinstance(proof, dict) or proof.get("protocol") != PROTOCOL:
        return (
            "proof_required"
            if intake.state == "recovery_required"
            else "pending_checkpoint_required"
        )
    if proof.get("released") is not True and not proven_stopped(proof.get("process")):
        return "owner_not_stopped"
    return "awaiting_outcome"


def release_waiter(intake_id, token):
    """Mark only the current process/token pending waiter released.

    Args:
        intake_id: Stable intake primary key.
        token: Current mutation/continuation ownership token.
    """
    with transaction.atomic():
        row = OcrIntake.objects.select_for_update().get(pk=intake_id)
        proof = row.evidence.get("pending_continuation", {})
        if (
            proof.get("owner_token") != token
            or proof.get("process") != process_identity()
        ):
            return
        row.evidence = {
            **row.evidence,
            "pending_continuation": {**proof, "released": True},
        }
        row.save(update_fields=["evidence"])


def capture_waiter(intake, consumer, stack):
    """Durably preserve original input and metadata before waiting, or validate/reclaim matching released context.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
        consumer: Current connector/continuation or intended trust consumer, as required by the containing operation.
        stack: Caller-owned ExitStack keeping continuation/writer resources live.
    """
    if (
        consumer.input_doc.root_document_id is not None
        or consumer.input_doc.mailrule_id is not None
        or consumer.metadata.owner_id != intake.initiator_pk
        or consumer.unmodified_original is not None
        or Path(consumer.filename).name != consumer.filename
        or source_digest(consumer.working_copy) != intake.input_sha256
    ):
        raise CoordinationConflict("I8_PENDING_CHECKPOINT_INPUT")
    with transaction.atomic():
        row = OcrIntake.objects.select_for_update().get(pk=intake.pk)
        if row.evidence.get("pending_continuation"):
            if recovery_disposition(row) != "awaiting_outcome":
                raise CoordinationConflict("I8_PENDING_RECOVERY_REQUIRED")
            payload = read_checkpoint(row)
            if (
                payload["metadata"] != _encode(asdict(consumer.metadata))
                or payload["source"] != int(consumer.input_doc.source)
                or payload["task_id"] != consumer.task_id
                or payload["filename"] != consumer.filename
                or payload["original_name"] != consumer.input_doc.original_file.name
                or source_digest(consumer.input_doc.original_file) != row.input_sha256
            ):
                raise CoordinationConflict("I8_PENDING_CHECKPOINT_BINDING")
            proof = {
                **row.evidence["pending_continuation"],
                "owner_token": str(uuid4()),
                "process": process_identity(),
                "released": False,
            }
            row.evidence = {**row.evidence, "pending_continuation": proof}
            row.save(update_fields=["evidence"])
            stack.callback(release_waiter, row.pk, proof["owner_token"])
            intake.evidence = row.evidence
            return
        if (
            row.state not in {"waiting", "outcome_unknown", "ready"}
            or row.mutation_id is not None
            or row.canonical_pk is not None
        ):
            raise CoordinationConflict("I8_PENDING_INTAKE_CLOSED")
        checkpoint_id = str(uuid4())
        directory = _directory(row, checkpoint_id)
        directory.mkdir(mode=0o700, parents=True)
        for path in (directory.parent.parent, directory.parent, directory):
            path.chmod(0o700)
            _fsync_dir(path.parent)
        maximum = (
            settings.OCR_GENERAL_MAXIMUM_INPUT_BYTES
            if row.evidence.get("general_ocr")
            else 10485760
        )
        content = _read(consumer.input_doc.original_file, maximum)
        if hashlib.sha256(content).hexdigest() != row.input_sha256:
            raise CoordinationConflict("I8_PENDING_CHECKPOINT_INPUT")
        _write_file(directory / "input", content, exclusive=True, mode=0o600)
        original_stat = consumer.input_doc.original_file.stat()
        payload = {
            "protocol": PROTOCOL,
            "binding": binding(row),
            "metadata": _encode(asdict(consumer.metadata)),
            "source": int(consumer.input_doc.source),
            "original_name": consumer.input_doc.original_file.name,
            "original_path": str(consumer.input_doc.original_path)
            if getattr(consumer.input_doc, "original_path", None)
            else None,
            "filename": consumer.filename,
            "task_id": consumer.task_id,
            "atime_ns": original_stat.st_atime_ns,
            "mtime_ns": original_stat.st_mtime_ns,
            "archive_digest": None,
            "archive_bytes": None,
        }
        raw = _json(payload)
        if len(raw) > settings.OCR_I7_MAXIMUM_TEXT_BYTES:
            raise CoordinationConflict("I8_PENDING_CHECKPOINT_LIMITS")
        _write_file(directory / "pending.json", raw, exclusive=True, mode=0o600)
        proof = {
            "protocol": PROTOCOL,
            "checkpoint_id": checkpoint_id,
            "checkpoint_digest": hashlib.sha256(raw).hexdigest(),
            "owner_token": str(uuid4()),
            "process": process_identity(),
            "released": False,
        }
        row.evidence = {**row.evidence, "pending_continuation": proof}
        row.save(update_fields=["evidence"])
    stack.callback(release_waiter, row.pk, proof["owner_token"])
    intake.evidence = row.evidence


def prepare_continuation(intake, ticket):
    """Claim the matching recovery ticket, obtain the same materialized receipt and promote it to a checked pre-effect continuation.

    Args:
        intake: Stable Django intake and its saved intent/application evidence.
        ticket: Durable recovery-delivery identity that must match before reclaim.
    """
    from documents.ocr_intake import authorize
    from documents.ocr_intake import materialize

    payload = read_checkpoint(intake)
    with transaction.atomic():
        row = OcrIntake.objects.select_for_update().get(pk=intake.pk)
        if row.evidence.get("recovery_delivery", {}).get("ticket") != ticket:
            return False
        if recovery_disposition(row) != "awaiting_outcome":
            return False
        if row.evidence != intake.evidence or binding(row) != binding(intake):
            raise CoordinationConflict("I8_PENDING_CHECKPOINT_BINDING")
        authorize(row)
        proof = {
            **row.evidence["pending_continuation"],
            "owner_token": str(uuid4()),
            "process": process_identity(),
            "released": False,
        }
        row.evidence = {
            **row.evidence,
            "pending_continuation": proof,
            "recovery_delivery": {**row.evidence["recovery_delivery"], "claimed": True},
        }
        if row.state == "recovery_required":
            row.state = "outcome_unknown"
        row.save(update_fields=["evidence", "state"])
    try:
        materialized = materialize(row, wait_for_result=False)
        if materialized is None:
            return False
        row = materialized
        load_materialization(row)
        with restore_checkpoint(row, payload, proof_key="pending_continuation") as (
            doc,
            metadata,
            _,
        ):
            consumer = SimpleNamespace(
                input_doc=doc,
                metadata=metadata,
                working_copy=doc.original_file,
                unmodified_original=None,
                filename=payload["filename"],
                task_id=payload["task_id"],
            )
            token = uuid4()
            continuation = capture_checkpoint(row, consumer, token)
            with transaction.atomic():
                current = OcrIntake.objects.select_for_update().get(pk=row.pk)
                if (
                    current.state != "ready"
                    or current.mutation_id is not None
                    or current.canonical_pk is not None
                    or current.evidence != row.evidence
                    or current.evidence["pending_continuation"]["owner_token"]
                    != proof["owner_token"]
                ):
                    raise CoordinationConflict("I8_PENDING_INTAKE_CLOSED")
                authorize(current)
                OcrMutation.objects.create(
                    token=token,
                    roots=[],
                    generations={},
                    kind="legacy-intake",
                    evidence={
                        "process": process_identity(),
                        "intake_id": str(current.pk),
                    },
                )
                current.mutation_id = token
                current.state = "recovery_required"
                current.evidence = {**current.evidence, "continuation": continuation}
                current.save(update_fields=["mutation", "state", "evidence"])
        release_owner(row.pk)
        return True
    finally:
        release_waiter(row.pk, proof["owner_token"])
