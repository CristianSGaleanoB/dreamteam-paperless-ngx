import base64
import hashlib
from dataclasses import asdict
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from documents.data_models import DocumentMetadataOverrides
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import process_identity
from documents.ocr_coordination_models import OcrMutation
from documents.ocr_intake import G4ReceiptStore
from documents.ocr_intake import allocate
from documents.ocr_intake import register
from documents.tests.test_ocr_delivery import CATALOG
from documents.tests.test_ocr_event_connector import candidate
from documents.tests.test_ocr_intake import upload

__all__ = ["upload"]
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def checkpoint(upload, settings, monkeypatch, request):
    import json
    from pathlib import Path

    from documents import ocr_general
    from documents.ocr_intake_continuation import capture_checkpoint
    from paperless.config import OcrConfig

    doc, metadata, _ = upload
    settings.DATA_DIR = doc.original_file.parent / "data"
    settings.DATA_DIR.mkdir()
    settings.OCR_I7_MAXIMUM_PDF_BYTES = 10485760
    settings.OCR_I7_MAXIMUM_TEXT_BYTES = 65536
    variant = getattr(request, "param", "frozen")
    text = "Invoice 12345" if "recognized" in variant else "saved text"
    general = variant != "frozen"
    present = not variant.endswith("no-archive")
    multiformat = variant == "multiformat-odt"
    extraction = None
    media_type = (
        "application/vnd.oasis.opendocument.text"
        if multiformat
        else "image/jpeg"
        if "jpeg" in variant
        else "application/pdf"
    )
    if general:
        settings.OCR_SERVICE_MICROSERVICE_CONFIGURED = True
        settings.OCR_SERVICE_MICROSERVICE = True
        settings.OCR_SERVICE_PROFILE = (
            "general-multiformat"
            if multiformat
            else "general-document"
            if media_type == "image/jpeg"
            else "general-pdf"
        )
        settings.OCR_GENERAL_MAXIMUM_INPUT_BYTES = 20 * 1024 * 1024
        if media_type == "image/jpeg":
            from PIL import Image

            path = doc.original_file.with_suffix(".jpg")
            Image.new("RGB", (100, 200), "white").save(path, dpi=(10, 10))
            doc.original_file = path
        if multiformat:
            from zipfile import ZIP_STORED
            from zipfile import ZipFile

            path = doc.original_file.with_suffix(".odt")
            with ZipFile(path, "w", compression=ZIP_STORED) as package:
                package.writestr("mimetype", media_type)
                package.writestr(
                    "content.xml",
                    '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"/>',
                )
            doc.original_file = path
    doc.mime_type = media_type
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
        snapshot=ocr_general.options_snapshot(
            OcrConfig(),
            present,
            profile="general-multiformat",
            file_name="synthetic.odt",
            archive_policy="required",
        )
        if multiformat
        else ocr_general.options_snapshot(OcrConfig(), present)
        if general
        else None,
        media_type=media_type,
    )
    delivery = candidate()
    archive = Path(settings.SCRATCH_DIR) / "working.pdf"
    archive.write_bytes(b"%PDF-saved-ocr-output")
    options_digest = "saved-options"
    if general:
        intent = json.loads(intake.attempt.request_body)
        outcome = json.loads(
            (
                CATALOG
                / (
                    "vectors/g5.v5.json"
                    if multiformat
                    else "vectors/g5.v4.json"
                    if media_type == "image/jpeg"
                    else "vectors/g5.v3.json"
                )
            ).read_text(),
        )["request"]
        outcome.update(
            event_type="OcrCompleted",
            event_id=str(uuid4()),
            causation_id=intent["context"]["event_id"],
            request_id=str(intake.request_id),
            correlation_id=intent["context"]["correlation_id"],
            producer="ocr-service",
            purpose="authoritative",
        )
        outcome["target"] = {
            "document_id": f"intake:{intake.pk}",
            "document_version": "intake:1",
        }
        outcome["checksum"]["digest"] = intake.input_sha256
        outcome["payload"] = {
            "disposition": "processing_succeeded",
            "processor_kind": "ocr",
            "text": {"representation": "inline", "value": text},
            "archive": {
                "present": present,
                **(
                    {
                        "artifact": {
                            "artifact_id": str(uuid4()),
                            "role": "working_archive",
                            "media_type": "application/pdf",
                            "byte_length": archive.stat().st_size,
                            "digest": hashlib.sha256(archive.read_bytes()).hexdigest(),
                        },
                    }
                    if present
                    else {}
                ),
            },
        }
        if multiformat:
            extraction = {
                "source_media_type": media_type,
                "date": None,
                "metadata": [],
                "archive_metadata": [],
                "source_has_text": None,
                "source_page_count": None,
                "source_frame_count": None,
                "rendition_page_count": 2,
                "canonical_page_count": 2,
                "method": "conversion",
            }
            outcome["payload"]["processor_kind"] = "conversion"
            outcome["payload"]["extraction"] = extraction
        raw = json.dumps(outcome)
        delivery = delivery | {
            "body": raw,
            "body_digest": hashlib.sha256(raw.encode()).hexdigest(),
            "event_id": outcome["event_id"],
        }
        options_digest = outcome["options_digest"]
    receipt = G4ReceiptStore(CATALOG).commit_candidate(intake.attempt, delivery)
    intake.evidence = {
        **intake.evidence,
        "text": text,
        "text_digest": hashlib.sha256(text.encode()).hexdigest(),
        "archive_path": str(archive) if present else None,
        "archive_bytes": archive.stat().st_size if present else None,
        "archive_digest": hashlib.sha256(archive.read_bytes()).hexdigest()
        if present
        else None,
        "receipt_id": receipt.pk,
        "receipt_digest": receipt.body_digest,
        "options_digest": options_digest,
        **(
            {
                "archive_intent": present,
                "archive_present": present,
                **(
                    {"input_media_type": media_type}
                    if media_type == "image/jpeg" or multiformat
                    else {}
                ),
            }
            if general
            else {}
        ),
    }
    if multiformat:
        intake.evidence.update(
            ocr_general.multiformat_evidence(
                intake.attempt,
                {"extraction": extraction},
            ),
        )
    token = uuid4()
    mutation = OcrMutation.objects.create(
        token=token,
        roots=[],
        generations={},
        kind="legacy-intake",
        evidence={"process": process_identity(), "intake_id": str(intake.pk)},
    )
    consumer = SimpleNamespace(
        input_doc=doc,
        metadata=DocumentMetadataOverrides(
            owner_id=metadata.owner_id,
            created=date(2024, 2, 3),
            custom_fields={17: Decimal("1.25")},
        ),
        working_copy=doc.original_file,
        unmodified_original=None,
        filename=doc.original_file.name,
        task_id="task-one",
    )
    proof = capture_checkpoint(intake, consumer, token)
    intake.state = "recovery_required"
    intake.mutation = mutation
    intake.evidence = {**intake.evidence, "continuation": proof}
    intake.save(update_fields=["state", "mutation", "evidence"])
    transport = Mock()
    transport.materialize.return_value = {
        "request_id": str(intake.request_id),
        "generation": intake.generation,
        "receipt_id": receipt.pk,
        "receipt_digest": receipt.body_digest,
        "options_digest": options_digest,
        "input_digest": intake.input_sha256,
        "text": text,
        "working_archive": base64.b64encode(archive.read_bytes()).decode()
        if present
        else None,
    }
    if multiformat:
        transport.materialize.return_value["extraction"] = extraction
    monkeypatch.setattr("documents.ocr_intake.connector", lambda: transport)
    monkeypatch.setattr("documents.ocr_intake_recovery.connector", lambda: transport)
    return intake, consumer


def test_checkpoint_roundtrips_metadata_and_survives_original_loss(checkpoint):
    from documents.ocr_intake_continuation import read_checkpoint
    from documents.ocr_intake_continuation import restore_checkpoint

    intake, consumer = checkpoint
    payload = read_checkpoint(intake)
    consumer.input_doc.original_file.unlink()
    with restore_checkpoint(intake, payload) as (doc, metadata, archive):
        assert doc.original_file.read_bytes() == b"%PDF-synthetic-i8-input"
        assert asdict(metadata) == asdict(consumer.metadata)
        assert archive.read_bytes() == b"%PDF-saved-ocr-output"
    assert not doc.original_file.exists()


@pytest.mark.parametrize("change", ["request", "input", "owner", "payload"])
def test_checkpoint_tampering_is_held(checkpoint, change):
    from documents.ocr_intake_continuation import read_checkpoint

    intake, _ = checkpoint
    if change == "request":
        intake.request_id = uuid4()
    elif change == "input":
        intake.input_sha256 = "0" * 64
    elif change == "owner":
        intake.mutation_id = uuid4()
    else:
        intake.evidence["continuation"]["checkpoint_digest"] = "0" * 64
    with pytest.raises(CoordinationConflict):
        read_checkpoint(intake)


@pytest.mark.parametrize(
    ("phase", "stopped", "expected"),
    [
        ("pre_effects", True, "pre_effects"),
        ("pre_effects", False, "owner_not_stopped"),
        ("effects_started", True, "effects_uncertain"),
        ("unknown", True, "proof_required"),
    ],
)
def test_positive_proof_and_stopped_owner_are_required(
    checkpoint,
    monkeypatch,
    phase,
    stopped,
    expected,
):
    from documents.ocr_intake_continuation import recovery_disposition

    intake, _ = checkpoint
    intake.evidence["continuation"]["phase"] = phase
    monkeypatch.setattr(
        "documents.ocr_intake_continuation.proven_stopped",
        lambda process: stopped,
    )
    assert recovery_disposition(intake) == expected


def test_historical_intake_without_positive_proof_is_never_replayed(checkpoint):
    from documents.ocr_intake_continuation import recovery_disposition

    intake, _ = checkpoint
    intake.evidence.pop("continuation")
    assert recovery_disposition(intake) == "proof_required"


def allow_stopped(monkeypatch):
    monkeypatch.setattr(
        "documents.ocr_intake_continuation.proven_stopped",
        lambda process: True,
    )


def test_scheduler_persists_ticket_before_publication_and_suppresses_duplicates(
    checkpoint,
    monkeypatch,
):
    from documents.ocr_intake_recovery import schedule_recoveries

    intake, _ = checkpoint
    allow_stopped(monkeypatch)
    published = []

    def publish(*, args, **options):
        intake.refresh_from_db()
        assert intake.evidence["recovery_delivery"]["ticket"] == args[1]
        published.append((args, options))

    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        publish,
    )
    assert schedule_recoveries() == 1
    assert schedule_recoveries() == 0
    assert len(published) == 1
    assert published[0][1]["retry"] is False


def test_publication_unknown_retains_and_resends_same_ticket_after_existing_budget(
    checkpoint,
    monkeypatch,
    settings,
):
    from datetime import timedelta

    from django.utils import timezone

    from documents.ocr_intake_recovery import schedule_recoveries

    intake, _ = checkpoint
    allow_stopped(monkeypatch)
    sender = Mock(side_effect=TimeoutError)
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        sender,
    )
    assert schedule_recoveries() == 1
    intake.refresh_from_db()
    ticket = intake.evidence["recovery_delivery"]["ticket"]
    assert intake.evidence["automatic_recovery_hold"] == "publication_unknown"
    intake.evidence["recovery_delivery"]["last_send"] = (
        timezone.now() - timedelta(seconds=settings.CELERY_TASK_TIME_LIMIT + 1)
    ).isoformat()
    intake.save(update_fields=["evidence"])
    sender.side_effect = None
    assert schedule_recoveries() == 1
    assert sender.call_args.kwargs["args"][1] == ticket


def test_ambiguous_effects_are_durably_observable_without_a_task(
    checkpoint,
    monkeypatch,
):
    from documents.ocr_intake_recovery import schedule_recoveries

    intake, _ = checkpoint
    allow_stopped(monkeypatch)
    intake.evidence["continuation"]["phase"] = "effects_started"
    intake.save(update_fields=["evidence"])
    sender = Mock()
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        sender,
    )
    assert schedule_recoveries() == 0
    intake.refresh_from_db()
    assert intake.evidence["automatic_recovery_hold"] == "effects_uncertain"
    sender.assert_not_called()


def ticket_for(intake):
    ticket = str(uuid4())
    intake.evidence = {**intake.evidence, "recovery_delivery": {"ticket": ticket}}
    intake.save(update_fields=["evidence"])
    return ticket


def test_revoked_uploader_cannot_resume(checkpoint, monkeypatch, upload):
    from documents.models import Document
    from documents.ocr_intake_recovery import recover_intake

    intake, _ = checkpoint
    allow_stopped(monkeypatch)
    upload[2].user_permissions.clear()
    assert recover_intake(str(intake.pk), ticket_for(intake)) == "held"
    intake.refresh_from_db()
    assert intake.evidence["automatic_recovery_hold"] == "I8_UPLOAD_AUTHORIZATION"
    assert Document.objects.count() == 0


@pytest.fixture
def canonical_consumer(checkpoint, monkeypatch, settings):
    from documents.consumer import ConsumerPlugin
    from paperless.parsers.tesseract import RasterisedDocumentParser

    intake, _ = checkpoint
    allow_stopped(monkeypatch)
    monkeypatch.setattr(
        "documents.consumer.should_produce_archive",
        lambda *args: False,
    )
    monkeypatch.setattr("documents.consumer.load_classifier", lambda: None)
    monkeypatch.setattr("documents.consumer.document_consumption_finished.send", Mock())
    monkeypatch.setattr("documents.consumer.document_consumption_started.send", Mock())
    monkeypatch.setattr(ConsumerPlugin, "_send_progress", Mock())
    monkeypatch.setattr(
        ConsumerPlugin,
        "run_pre_consume_script",
        Mock(side_effect=AssertionError("pre-consume replay")),
    )
    monkeypatch.setattr(ConsumerPlugin, "run_post_consume_script", Mock())
    monkeypatch.setattr(
        RasterisedDocumentParser,
        "parse",
        Mock(side_effect=AssertionError("legacy OCR replay")),
    )
    monkeypatch.setattr(
        RasterisedDocumentParser,
        "get_page_count",
        lambda self, path, mime: (
            None
            if mime == "image/jpeg"
            else 2
            if intake.evidence.get("general_ocr")
            else 1
        ),
    )
    monkeypatch.setattr(
        RasterisedDocumentParser,
        "get_date",
        lambda *args: date(2024, 2, 3),
    )

    def thumbnail(path, directory, mime):
        result = directory / "thumbnail.webp"
        result.write_bytes(b"synthetic-thumbnail")
        return result

    monkeypatch.setattr("documents.ocr_thumbnail.make_remote_thumbnail", thumbnail)
    return intake


def test_pre_effect_recovery_uses_original_writer_once_without_ocr_or_workflow_replay(
    canonical_consumer,
):
    from documents.consumer import ConsumerPlugin
    from documents.models import Document
    from documents.ocr_intake import connector
    from documents.ocr_intake_recovery import recover_intake

    intake = canonical_consumer
    ticket = ticket_for(intake)
    assert recover_intake(str(intake.pk), ticket) == "applied"
    intake.refresh_from_db()
    document = Document.objects.get(pk=intake.canonical_pk)
    assert document.content == "saved text"
    assert document.source_path.read_bytes() == b"%PDF-synthetic-i8-input"
    assert document.archive_path.read_bytes() == b"%PDF-saved-ocr-output"
    assert document.thumbnail_path.read_bytes() == b"synthetic-thumbnail"
    assert intake.evidence["continuation"]["epoch"] == 1
    assert intake.evidence["continuation"]["phase"] == "effects_started"
    assert (
        intake.mutation.evidence["i8_completion"]["completion"]["canonical_pk"]
        == document.pk
    )
    assert recover_intake(str(intake.pk), ticket) == "applied"
    assert Document.objects.count() == 1
    ConsumerPlugin.run_post_consume_script.assert_called_once()
    ConsumerPlugin.run_pre_consume_script.assert_not_called()
    connector().dispatch.assert_not_called()


def test_second_pre_effect_failure_is_held_and_not_automatically_looped(
    canonical_consumer,
    monkeypatch,
):
    from documents.consumer import ConsumerError
    from documents.ocr_intake_recovery import recover_intake
    from documents.ocr_intake_recovery import schedule_recoveries

    intake = canonical_consumer
    monkeypatch.setattr(
        "documents.ocr_thumbnail.make_remote_thumbnail",
        Mock(side_effect=TimeoutError("synthetic timeout")),
    )
    with pytest.raises(ConsumerError):
        recover_intake(str(intake.pk), ticket_for(intake))
    intake.refresh_from_db()
    assert intake.state == "recovery_required"
    assert intake.canonical_pk is None
    assert intake.evidence["continuation"]["failure"] == "continuation_failed"
    assert schedule_recoveries() == 0


@pytest.mark.parametrize("binding_lost", [False, True])
def test_completed_continuation_recovers_without_replaying_effects(
    canonical_consumer,
    monkeypatch,
    upload,
    binding_lost,
):
    from django.contrib.auth.models import Permission

    from documents.consumer import ConsumerPlugin
    from documents.models import Document
    from documents.ocr_intake_recovery import recover_intake

    intake = canonical_consumer
    upload[2].user_permissions.add(Permission.objects.get(codename="change_document"))
    with monkeypatch.context() as patch:
        patch.setattr(
            "documents.ocr_intake.finish",
            Mock(
                side_effect=CoordinationConflict(
                    "synthetic interruption after completion",
                ),
            ),
        )
        assert recover_intake(str(intake.pk), ticket_for(intake)) == "held"
    intake.refresh_from_db()
    pk = intake.canonical_pk
    assert pk is not None and intake.evidence["completion"]["continuation_complete"]
    if binding_lost:
        intake.canonical_pk = None
        intake.canonical_version = ""
        intake.evidence.pop("completion")
        intake.evidence.pop("commit_marker")
        intake.save(update_fields=["canonical_pk", "canonical_version", "evidence"])
    ticket = ticket_for(intake)
    assert recover_intake(str(intake.pk), ticket) == "applied"
    intake.refresh_from_db()
    assert intake.state == "applied" and intake.canonical_pk == pk
    assert intake.evidence["recovery"]["disposition"] == "confirm_complete"
    assert Document.objects.count() == 1
    assert recover_intake(str(intake.pk), ticket) == "applied"
    ConsumerPlugin.run_post_consume_script.assert_called_once()


def test_completed_database_effects_without_finished_post_script_remain_held(
    canonical_consumer,
    monkeypatch,
):
    from documents.consumer import ConsumerPlugin
    from documents.models import Document
    from documents.ocr_intake_recovery import recover_intake
    from documents.ocr_intake_recovery import schedule_recoveries

    intake = canonical_consumer
    monkeypatch.setattr(
        ConsumerPlugin,
        "run_post_consume_script",
        Mock(side_effect=RuntimeError("synthetic unknown external effects")),
    )
    with pytest.raises(RuntimeError):
        recover_intake(str(intake.pk), ticket_for(intake))
    intake.refresh_from_db()
    assert intake.canonical_pk is not None and Document.objects.count() == 1
    assert "i8_completion" not in intake.mutation.evidence
    assert schedule_recoveries() == 0
    intake.refresh_from_db()
    assert intake.evidence["automatic_recovery_hold"] == "effects_uncertain"


def test_original_failure_signal_cannot_interrupt_a_new_recovery_owner(
    canonical_consumer,
    monkeypatch,
):
    from documents.consumer import ConsumerPlugin
    from documents.ocr_intake_recovery import observe_failed_intake
    from documents.ocr_intake_recovery import recover_intake

    intake = canonical_consumer
    original = ConsumerPlugin.run

    def running(consumer):
        observe_failed_intake(
            sender=SimpleNamespace(name="documents.tasks.consume_file"),
            task_id="task-one",
        )
        intake.refresh_from_db()
        assert intake.state == "applying"
        return original(consumer)

    monkeypatch.setattr(ConsumerPlugin, "run", running)
    assert recover_intake(str(intake.pk), ticket_for(intake)) == "applied"


def test_live_owner_exit_ack_requires_matching_epoch_and_process(
    checkpoint,
    monkeypatch,
):
    from documents.ocr_intake_continuation import recovery_disposition
    from documents.ocr_intake_continuation import release_owner

    intake, _ = checkpoint
    monkeypatch.setattr(
        "documents.ocr_intake_continuation.proven_stopped",
        lambda process: False,
    )
    assert recovery_disposition(intake) == "owner_not_stopped"
    release_owner(intake.pk)
    intake.refresh_from_db()
    assert recovery_disposition(intake) == "pre_effects"
    intake.evidence["continuation"]["epoch"] += 1
    assert recovery_disposition(intake) == "owner_not_stopped"


def test_dead_recovery_worker_can_resume_pre_effect_checkpoint_after_restart(
    canonical_consumer,
    monkeypatch,
):
    from documents.ocr_intake_recovery import observe_interrupted_intakes
    from documents.ocr_intake_recovery import recover_intake

    intake = canonical_consumer
    intake.state = "applying"
    intake.evidence["continuation"]["epoch"] = 1
    intake.evidence["recovery_delivery"] = {"ticket": "dead-worker", "claimed": True}
    intake.save(update_fields=["state", "evidence"])
    sender = Mock()
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        sender,
    )
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.proven_stopped",
        lambda process: True,
    )
    assert observe_interrupted_intakes() == 1
    args = sender.call_args.kwargs["args"]
    assert recover_intake(*args) == "applied"
    intake.refresh_from_db()
    assert intake.evidence["continuation"]["epoch"] == 2


def test_duplicate_delivery_during_continuation_cannot_enter_writer_twice(
    canonical_consumer,
    monkeypatch,
):
    from documents.consumer import ConsumerPlugin
    from documents.models import Document
    from documents.ocr_intake_recovery import recover_intake

    intake = canonical_consumer
    ticket = ticket_for(intake)
    original = ConsumerPlugin.run

    def running(consumer):
        assert recover_intake(str(intake.pk), ticket) == "stale_delivery"
        return original(consumer)

    monkeypatch.setattr(ConsumerPlugin, "run", running)
    saved = intake.attempt.request_body, intake.attempt.request_fingerprint
    assert recover_intake(str(intake.pk), ticket) == "applied"
    intake.refresh_from_db()
    assert (intake.attempt.request_body, intake.attempt.request_fingerprint) == saved
    assert Document.objects.count() == 1


def test_real_owner_process_kill_is_observed_and_resumed(
    canonical_consumer,
    monkeypatch,
):
    import json
    import subprocess
    import sys

    from documents.ocr_application_waiters import proven_stopped
    from documents.ocr_intake_continuation import recovery_disposition
    from documents.ocr_intake_recovery import observe_interrupted_intakes
    from documents.ocr_intake_recovery import recover_intake

    intake = canonical_consumer
    for module in ("ocr_intake_continuation", "ocr_intake_recovery"):
        monkeypatch.setattr(f"documents.{module}.proven_stopped", proven_stopped)
    with subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-c",
            (
                "import django;django.setup();import sys,json;"
                "from documents.ocr_coordination import process_identity;"
                "print(json.dumps(process_identity()),flush=True);sys.stdin.read()"
            ),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            identity = json.loads(child.stdout.readline())
            mutation = intake.mutation
            mutation.evidence["process"] = identity
            mutation.save(update_fields=["evidence"])
            intake.state = "applying"
            intake.save(update_fields=["state"])
            intake.refresh_from_db()
            assert recovery_disposition(intake) == "owner_not_stopped"
            child.kill()
            child.wait(timeout=10)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)
    sender = Mock()
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        sender,
    )
    assert observe_interrupted_intakes() == 1
    assert recover_intake(*sender.call_args.kwargs["args"]) == "applied"


def test_interrupted_file_effects_remain_held_even_after_database_rollback(
    canonical_consumer,
    monkeypatch,
):
    from documents.consumer import ConsumerError
    from documents.consumer import ConsumerPlugin
    from documents.models import Document
    from documents.ocr_intake_recovery import recover_intake
    from documents.ocr_intake_recovery import schedule_recoveries

    intake = canonical_consumer
    original = ConsumerPlugin._write

    def interrupted(consumer, source, target):
        original(consumer, source, target)
        raise OSError("synthetic crash after file effect")

    monkeypatch.setattr(ConsumerPlugin, "_write", interrupted)
    with pytest.raises(ConsumerError):
        recover_intake(str(intake.pk), ticket_for(intake))
    intake.refresh_from_db()
    assert intake.state == "recovery_required" and intake.canonical_pk is None
    assert Document.objects.count() == 0
    assert schedule_recoveries() == 0
    intake.refresh_from_db()
    assert intake.evidence["automatic_recovery_hold"] == "effects_uncertain"


@pytest.mark.parametrize("changed", ["source", "thumbnail", "witness"])
def test_completed_recovery_rechecks_canonical_bytes_and_independent_witness(
    canonical_consumer,
    monkeypatch,
    upload,
    changed,
):
    from django.contrib.auth.models import Permission

    from documents.models import Document
    from documents.ocr_intake_recovery import recover_intake

    intake = canonical_consumer
    upload[2].user_permissions.add(Permission.objects.get(codename="change_document"))
    with monkeypatch.context() as patch:
        patch.setattr(
            "documents.ocr_intake.finish",
            Mock(
                side_effect=CoordinationConflict("synthetic finalization interruption"),
            ),
        )
        assert recover_intake(str(intake.pk), ticket_for(intake)) == "held"
    intake.refresh_from_db()
    document = Document.objects.get(pk=intake.canonical_pk)
    if changed == "witness":
        mutation = intake.mutation
        mutation.evidence["i8_completion"]["binding"]["input_sha256"] = "0" * 64
        mutation.save(update_fields=["evidence"])
    else:
        path = document.source_path if changed == "source" else document.thumbnail_path
        path.write_bytes(b"synthetic conflicting bytes")
    assert recover_intake(str(intake.pk), ticket_for(intake)) == "held"
    intake.refresh_from_db()
    assert intake.state == "recovery_required"
    assert Document.objects.count() == 1


@pytest.mark.parametrize(
    "checkpoint",
    ["general-pdf-no-archive", "general-pdf-archive", "general-jpeg-no-archive"],
    indirect=True,
)
def test_general_recovery_preserves_archive_intent_and_source_page_semantics(
    canonical_consumer,
):
    from documents.models import Document
    from documents.ocr_intake_recovery import recover_intake

    intake = canonical_consumer
    assert recover_intake(str(intake.pk), ticket_for(intake)) == "applied"
    intake.refresh_from_db()
    document = Document.objects.get(pk=intake.canonical_pk)
    assert bool(document.archive_filename) == intake.evidence["archive_intent"]
    assert document.page_count == (None if document.mime_type == "image/jpeg" else 2)
    assert document.content == "saved text"


@pytest.mark.parametrize("checkpoint", ["general-jpeg-recognized"], indirect=True)
def test_recognized_jpeg_receipt_text_reaches_canonical_content_exactly_once(
    canonical_consumer,
):
    import json

    from documents.models import Document
    from documents.ocr_delivery_models import OcrDeliveryReceipt
    from documents.ocr_intake_recovery import recover_intake

    intake = canonical_consumer
    receipt = OcrDeliveryReceipt.objects.get(attempt=intake.attempt)
    assert json.loads(receipt.body)["payload"]["text"]["value"] == "Invoice 12345"
    ticket = ticket_for(intake)
    assert recover_intake(str(intake.pk), ticket) == "applied"
    intake.refresh_from_db()
    assert Document.objects.get(pk=intake.canonical_pk).content == "Invoice 12345"
    assert recover_intake(str(intake.pk), ticket) == "applied"
    assert Document.objects.count() == 1


@pytest.mark.parametrize(
    "checkpoint",
    ["general-jpeg-archive", "general-jpeg-no-archive"],
    indirect=True,
)
def test_jpeg_receipt_materialization_parser_and_original_writer_preserve_text_and_bytes(
    canonical_consumer,
    checkpoint,
    monkeypatch,
    caplog,
):
    import json
    import logging

    from PIL import Image

    from documents import ocr_intake
    from documents.models import Document
    from documents.ocr_delivery_models import OcrDeliveryReceipt
    from documents.ocr_intake import G4Connector
    from documents.ocr_intake_recovery import _observe_intakes
    from documents.ocr_intake_recovery import recover_intake

    intake = canonical_consumer
    original = checkpoint[1].input_doc.original_file.read_bytes()
    result = ocr_intake.connector().materialize.return_value
    receipt = OcrDeliveryReceipt.objects.get(attempt=intake.attempt)
    client = Mock()
    client.call.return_value = {"status": "materialized", "result": result}
    bridge = G4Connector(G4ReceiptStore(CATALOG), client, enabled=True)
    bridge.dispatch = Mock(return_value="confirmed")
    monkeypatch.setattr(ocr_intake, "connector", lambda: bridge)
    intake.state = "waiting"
    intake.evidence["receipt_confirmation"] = {
        "receipt_id": receipt.pk,
        "body_digest": receipt.body_digest,
    }
    intake.save(update_fields=["state", "evidence"])
    with caplog.at_level(logging.INFO, logger="paperless.ocr"):
        ready = ocr_intake.materialize(intake)
    assert ready.state == "ready"
    assert (
        ready.evidence["text"] == json.loads(receipt.body)["payload"]["text"]["value"]
    )
    assert client.call.call_args.args[0] == {
        "version": 3,
        "operation": "materialize",
        "intent": json.loads(intake.attempt.request_body),
        "receipt": {
            "receipt_id": receipt.pk,
            "event_id": str(receipt.event_id),
            "body_digest": receipt.body_digest,
            "disposition": "received",
        },
        "outcome": receipt.body,
    }
    records = [record.ocr for record in caplog.records if hasattr(record, "ocr")]
    diagnostics = next(
        row for row in records if row["event"] == "ocr.remote.materialized"
    )
    assert diagnostics["text_bytes"] == len(result["text"].encode())
    assert (
        diagnostics["text_sha256"]
        == hashlib.sha256(result["text"].encode()).hexdigest()
    )
    assert "saved text" not in caplog.text
    assert _observe_intakes("task-one", failed=True) == 1
    ready.refresh_from_db()
    assert recover_intake(str(intake.pk), ticket_for(ready)) == "applied"
    intake.refresh_from_db()
    document = Document.objects.get(pk=intake.canonical_pk)
    assert document.content == result["text"] == "saved text"
    assert document.source_path.read_bytes() == original
    with Image.open(document.source_path) as image:
        assert image.size == (100, 200)
    assert bool(document.archive_filename) == (result["working_archive"] is not None)
    if document.archive_filename:
        assert document.archive_path.read_bytes() == base64.b64decode(
            result["working_archive"],
        )


def test_original_consumer_creates_positive_checkpoint_before_canonical_effects(
    canonical_consumer,
    checkpoint,
    monkeypatch,
):
    from pathlib import Path

    from django.conf import settings

    from documents.consumer import ConsumerPlugin
    from documents.ocr_intake import intake_task

    intake = canonical_consumer
    _, saved = checkpoint
    intake.state = "ready"
    intake.mutation = None
    intake.evidence.pop("continuation")
    intake.save(update_fields=["state", "mutation", "evidence"])
    monkeypatch.setattr("documents.ocr_intake.is_supported_intake", lambda *args: True)
    monkeypatch.setattr("documents.consumer.should_produce_archive", lambda *args: True)
    monkeypatch.setattr(ConsumerPlugin, "run_pre_consume_script", Mock())

    @intake_task
    def task(self, input_doc, metadata):
        return ConsumerPlugin(
            input_doc,
            metadata,
            Mock(),
            Path(settings.SCRATCH_DIR),
            self.request.id,
        ).run()

    result = task(
        SimpleNamespace(request=SimpleNamespace(id="task-one")),
        saved.input_doc,
        saved.metadata,
    )
    intake.refresh_from_db()
    assert result == {"document_id": intake.canonical_pk}
    assert intake.state == "applied"
    assert intake.evidence["continuation"]["epoch"] == 0
    assert intake.evidence["continuation"]["phase"] == "effects_started"
    ConsumerPlugin.run_pre_consume_script.assert_called_once()


def test_recovery_preserves_metadata_and_original_document_permissions(
    canonical_consumer,
    checkpoint,
):
    from django.contrib.auth.models import User
    from guardian.shortcuts import get_perms

    from documents.models import Document
    from documents.ocr_intake_continuation import capture_checkpoint
    from documents.ocr_intake_recovery import recover_intake

    intake = canonical_consumer
    _, saved = checkpoint
    viewer = User.objects.create_user(username="recovery-viewer")
    saved.metadata.view_users = [viewer.pk]
    saved.metadata.change_users = [viewer.pk]
    saved.metadata.title = "Recovered title"
    saved.metadata.filename = "kept.pdf"
    saved.filename = "kept.pdf"
    intake.evidence["continuation"] = capture_checkpoint(
        intake,
        saved,
        intake.mutation_id,
    )
    intake.save(update_fields=["evidence"])
    assert recover_intake(str(intake.pk), ticket_for(intake)) == "applied"
    intake.refresh_from_db()
    document = Document.objects.get(pk=intake.canonical_pk)
    assert document.title == "Recovered title"
    assert document.original_filename == "kept.pdf"
    assert document.owner_id == intake.initiator_pk
    assert set(get_perms(viewer, document)) == {"view_document", "change_document"}


def test_interruption_before_checkpoint_commit_is_explicitly_held(
    checkpoint,
    monkeypatch,
    settings,
):
    from datetime import timedelta

    from django.utils import timezone

    from documents.ocr_intake_recovery import observe_interrupted_intakes

    intake, _ = checkpoint
    intake.state = "ready"
    intake.mutation = None
    intake.evidence.pop("continuation")
    intake.created_at = timezone.now() - timedelta(
        seconds=settings.CELERY_TASK_TIME_LIMIT + 1,
    )
    intake.save(update_fields=["state", "mutation", "evidence", "created_at"])
    sender = Mock()
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        sender,
    )
    assert observe_interrupted_intakes() == 1
    intake.refresh_from_db()
    assert intake.state == "recovery_required"
    assert intake.evidence["automatic_recovery_hold"] == "proof_required"
    sender.assert_not_called()


@pytest.fixture
def timed_out_waiter(canonical_consumer, checkpoint, monkeypatch):
    from contextlib import ExitStack

    from documents import ocr_intake
    from documents.ocr_intake import _intake
    from paperless.parsers.tesseract import RasterisedDocumentParser

    intake, consumer = checkpoint
    intake.mutation = None
    intake.state = "waiting"
    intake.evidence = {
        key: value
        for key, value in intake.evidence.items()
        if key in {"general_ocr", "input_profile"}
    }
    intake.save(update_fields=["mutation", "state", "evidence"])
    transport = ocr_intake.connector()
    transport.maximum_sends = 3
    transport.dispatch.return_value = "confirmed"
    monkeypatch.setattr(ocr_intake, "is_supported_intake", lambda *args: True)
    clock = iter([0, 181])
    with monkeypatch.context() as patcher:
        patcher.setattr(
            ocr_intake,
            "time",
            SimpleNamespace(monotonic=lambda: next(clock)),
        )
        with ExitStack() as stack, RasterisedDocumentParser() as parser:
            state = _intake.set((intake, stack))
            try:
                with pytest.raises(CoordinationConflict, match="I8_OUTCOME_UNKNOWN"):
                    ocr_intake.parser_for_intake(consumer, parser, produce_archive=True)
            finally:
                _intake.reset(state)
    intake.refresh_from_db()
    return intake, consumer, transport


def test_timeout_retains_durable_input_and_releases_only_the_pending_owner(
    timed_out_waiter,
):
    from documents.models import Document

    intake, _, _ = timed_out_waiter
    assert intake.state == "outcome_unknown"
    assert intake.mutation_id is None and intake.canonical_pk is None
    proof = intake.evidence["pending_continuation"]
    assert proof["released"] is True
    assert proof["checkpoint_digest"]
    assert Document.objects.count() == 0


@pytest.mark.parametrize(
    "checkpoint",
    ["frozen", "general-no-archive", "general-jpeg", "multiformat-odt"],
    indirect=True,
)
def test_delayed_result_after_timeout_completes_once_with_the_same_request(
    timed_out_waiter,
    monkeypatch,
):
    from documents.models import Document
    from documents.ocr_intake_recovery import recover_intake
    from documents.ocr_intake_recovery import schedule_recoveries

    intake, consumer, transport = timed_out_waiter
    request_id = intake.request_id
    transport.receive.return_value = "acknowledged"
    published = []
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        lambda **kwargs: published.append(kwargs),
    )
    assert schedule_recoveries() == 1
    assert schedule_recoveries() == 0
    ticket = published[0]["args"][1]
    consumer.input_doc.original_file.unlink()
    assert recover_intake(str(intake.pk), ticket) == "applied"
    intake.refresh_from_db()
    assert intake.request_id == request_id
    assert intake.state == "applied"
    document = Document.objects.get(pk=intake.canonical_pk)
    assert document.content == "saved text"
    assert (
        hashlib.sha256(document.source_path.read_bytes()).hexdigest()
        == intake.input_sha256
    )
    if intake.evidence.get("archive_present", True):
        assert document.archive_path.read_bytes() == b"%PDF-saved-ocr-output"
    else:
        assert document.archive_filename is None
    assert recover_intake(str(intake.pk), ticket) == "applied"
    assert Document.objects.count() == 1
    assert schedule_recoveries() == 0


def test_pending_recovery_rejects_checkpoint_corruption(timed_out_waiter, monkeypatch):
    from documents.ocr_intake_continuation import _directory
    from documents.ocr_intake_recovery import recover_intake
    from documents.ocr_intake_recovery import schedule_recoveries

    intake, _, _ = timed_out_waiter
    proof = intake.evidence["pending_continuation"]
    (_directory(intake, proof["checkpoint_id"]) / "pending.json").write_text("{}")
    published = []
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        lambda **kwargs: published.append(kwargs),
    )
    assert schedule_recoveries() == 1
    assert recover_intake(str(intake.pk), published[0]["args"][1]) == "held"
    intake.refresh_from_db()
    assert intake.mutation_id is None and intake.canonical_pk is None
    assert (
        intake.evidence["automatic_recovery_hold"] == "I8_PENDING_CHECKPOINT_INTEGRITY"
    )


def test_pending_active_owner_cannot_be_scheduled(timed_out_waiter, monkeypatch):
    from documents.ocr_intake_recovery import schedule_recoveries

    intake, _, _ = timed_out_waiter
    intake.evidence["pending_continuation"]["released"] = False
    intake.save(update_fields=["evidence"])
    monkeypatch.setattr("documents.ocr_intake_pending.proven_stopped", lambda _: False)
    publish = Mock()
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        publish,
    )
    assert schedule_recoveries() == 0
    publish.assert_not_called()
    intake.refresh_from_db()
    assert intake.evidence["automatic_recovery_hold"] == "owner_not_stopped"


@pytest.mark.parametrize(
    "checkpoint",
    ["frozen", "general-no-archive", "general-jpeg", "multiformat-odt"],
    indirect=True,
)
def test_pending_recovery_polls_once_without_blocking_then_resumes_the_same_request(
    timed_out_waiter,
    monkeypatch,
    settings,
):
    from datetime import timedelta

    from django.utils import timezone

    from documents import ocr_intake
    from documents.ocr_intake_recovery import recover_intake
    from documents.ocr_intake_recovery import schedule_recoveries

    intake, _, transport = timed_out_waiter
    transport.receive.return_value = "none"
    request_id = intake.request_id
    request_body = intake.attempt.request_body
    published = []
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        lambda **kwargs: published.append(kwargs),
    )
    assert schedule_recoveries() == 1
    sleep = Mock(side_effect=AssertionError("Pending recovery must not sleep"))
    with monkeypatch.context() as patcher:
        patcher.setattr(
            ocr_intake,
            "time",
            SimpleNamespace(monotonic=lambda: 0, sleep=sleep),
        )
        transport.receive.reset_mock()
        assert recover_intake(str(intake.pk), published[0]["args"][1]) == "pending"
    sleep.assert_not_called()
    transport.receive.assert_called_once_with(request_id)
    transport.materialize.assert_not_called()
    intake.refresh_from_db()
    assert intake.state == "outcome_unknown"
    assert intake.evidence["pending_continuation"]["released"] is True
    assert intake.mutation_id is None and intake.canonical_pk is None
    assert "automatic_recovery_hold" not in intake.evidence
    assert intake.request_id == request_id
    assert intake.attempt.request_body == request_body
    assert schedule_recoveries() == 0
    intake.evidence["recovery_delivery"]["last_send"] = (
        timezone.now()
        - timedelta(
            seconds=min(settings.CELERY_TASK_TIME_LIMIT, settings.OCR_I7_WAIT_SECONDS)
            + 1,
        )
    ).isoformat()
    intake.save(update_fields=["evidence"])
    assert schedule_recoveries() == 1
    transport.receive.return_value = "acknowledged"
    assert recover_intake(str(intake.pk), published[-1]["args"][1]) == "applied"
    intake.refresh_from_db()
    assert intake.request_id == request_id
    assert intake.attempt.request_body == request_body
    assert recover_intake(str(intake.pk), published[0]["args"][1]) == "applied"


def test_pending_recovery_rechecks_authorization(timed_out_waiter, monkeypatch):
    from django.contrib.auth.models import User

    from documents.ocr_intake_recovery import recover_intake
    from documents.ocr_intake_recovery import schedule_recoveries

    intake, _, transport = timed_out_waiter
    published = []
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        lambda **kwargs: published.append(kwargs),
    )
    assert schedule_recoveries() == 1
    User.objects.filter(pk=intake.initiator_pk).update(is_active=False)
    assert recover_intake(str(intake.pk), published[0]["args"][1]) == "held"
    transport.materialize.assert_not_called()
    intake.refresh_from_db()
    assert intake.evidence["automatic_recovery_hold"] == "I8_UPLOAD_AUTHORIZATION"
    assert intake.canonical_pk is None


def test_pending_input_corruption_never_reaches_canonical_writes(
    timed_out_waiter,
    monkeypatch,
):
    from documents.models import Document
    from documents.ocr_intake_continuation import _directory
    from documents.ocr_intake_recovery import recover_intake
    from documents.ocr_intake_recovery import schedule_recoveries

    intake, _, transport = timed_out_waiter
    transport.receive.return_value = "acknowledged"
    proof = intake.evidence["pending_continuation"]
    (_directory(intake, proof["checkpoint_id"]) / "input").write_bytes(b"changed input")
    published = []
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        lambda **kwargs: published.append(kwargs),
    )
    assert schedule_recoveries() == 1
    assert recover_intake(str(intake.pk), published[0]["args"][1]) == "held"
    assert Document.objects.count() == 0
    intake.refresh_from_db()
    assert intake.mutation_id is None and intake.canonical_pk is None


def test_pending_recovery_requires_a_finite_wait_budget(
    timed_out_waiter,
    settings,
    monkeypatch,
):
    from documents.ocr_intake_recovery import schedule_recoveries

    intake, _, _ = timed_out_waiter
    settings.OCR_I7_WAIT_SECONDS = None
    publish = Mock()
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        publish,
    )
    assert schedule_recoveries() == 0
    publish.assert_not_called()
    intake.refresh_from_db()
    assert intake.evidence["automatic_recovery_hold"] == "wait_budget_required"


def test_pending_checkpoint_recovers_an_observer_hold_without_a_canonical_owner(
    timed_out_waiter,
    monkeypatch,
):
    from documents.models import Document
    from documents.ocr_intake_recovery import recover_intake
    from documents.ocr_intake_recovery import schedule_recoveries

    intake, _, transport = timed_out_waiter
    intake.state = "recovery_required"
    intake.save(update_fields=["state"])
    transport.receive.return_value = "acknowledged"
    published = []
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        lambda **kwargs: published.append(kwargs),
    )
    assert schedule_recoveries() == 1
    assert recover_intake(str(intake.pk), published[0]["args"][1]) == "applied"
    assert Document.objects.count() == 1
