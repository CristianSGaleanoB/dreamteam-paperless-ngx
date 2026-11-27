import base64
import hashlib
import json
from contextlib import ExitStack
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from documents import ocr_general
from documents import tasks
from documents.models import Document
from documents.ocr_application import stage_materialized_result
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination import mutation_scope
from documents.ocr_coordination import source_digest
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_coordination_models import OcrMutation
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_event_connector import OcrReceiptStore
from documents.ocr_intake import _intake
from documents.ocr_intake import allocate
from documents.ocr_intake import bind
from documents.ocr_intake import complete
from documents.ocr_intake import creation_transaction
from documents.ocr_intake import intake_task
from documents.ocr_intake import parser_for_intake
from documents.ocr_intake import register
from documents.ocr_reprocess_connector import admit_reprocess
from documents.tests.test_ocr_coordination import operation
from documents.tests.test_ocr_delivery import CATALOG
from documents.tests.test_ocr_event_connector import candidate
from documents.tests.test_ocr_intake import upload
from documents.tests.test_ocr_remote_reprocess import continuation
from documents.tests.test_ocr_reprocess_entry import admission
from paperless.config import OcrConfig
from paperless.parsers.tesseract import RasterisedDocumentParser

__all__ = ["admission", "continuation", "operation", "upload"]
pytestmark = pytest.mark.django_db(transaction=True)


def pdf(*, large=False):
    vector = json.loads((CATALOG / "vectors/g5.v3.json").read_text())
    content = base64.b64decode(vector["input_content_base64"])
    if not large:
        return content
    xref = content.index(b"xref\n")
    padding = b"%" + b" " * 10485760 + b"\n"
    result = content[:xref] + padding + content[xref:]
    return result.replace(
        f"startxref\n{xref}\n".encode(),
        f"startxref\n{xref + len(padding)}\n".encode(),
    )


@pytest.fixture
def general_settings(settings):
    settings.OCR_SERVICE_MICROSERVICE_CONFIGURED = True
    settings.OCR_SERVICE_MICROSERVICE = True
    settings.OCR_SERVICE_PROFILE = "general-pdf"
    settings.OCR_GENERAL_MAXIMUM_INPUT_BYTES = 20 * 1024 * 1024
    settings.OCR_I7_DOCUMENT_IDS = ()
    settings.OCR_I8_TASK_IDS = set()
    settings.OCR_I7_SYNTHETIC_INPUT_SHA256S = set()
    settings.OCR_I8_SYNTHETIC_INPUT_SHA256S = set()
    settings.ARCHIVE_FILE_GENERATION = "never"
    settings.OCR_MODE = "auto"
    settings.OCR_LANGUAGE = "eng+spa"
    return settings


@pytest.mark.parametrize("large", [False, True])
def test_general_reprocess_registers_without_cohort_or_hash_allowlist(
    admission,
    general_settings,
    monkeypatch,
    large,
):
    _, document, user = admission
    document.source_path.write_bytes(pdf(large=large))
    monkeypatch.setattr(
        "documents.ocr_reprocess_connector.check_remote_available",
        lambda factory: None,
    )
    result = admit_reprocess([document.pk], user)
    app = OcrApplication.objects.get(pk=result["ocr_application_id"])
    intent = json.loads(app.attempt.request_body)
    snapshot = json.loads(intent["snapshot"])
    assert app.attempt.route_revision == ocr_general.REPROCESS_ROUTE
    assert snapshot["protocol"] == ocr_general.OPTIONS_PROTOCOL
    assert snapshot["effective_options"]["languages"] == "eng+spa"
    assert snapshot["effective_options"]["mode"] == "auto"
    assert snapshot["archive_intent"] is False
    assert intent["input"]["digest"] == source_digest(document.source_path)
    assert app.state == "waiting"


def test_general_switch_disabled_preserves_legacy_without_an_attempt(
    admission,
    general_settings,
):
    _, document, user = admission
    general_settings.OCR_SERVICE_MICROSERVICE = False
    assert admit_reprocess([document.pk], user) == {}
    assert not OcrDeliveryAttempt.objects.exists()


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("cloud", [False, True])
def test_existing_config_api_routes_legacy_or_service_with_selected_provider(
    admission,
    general_settings,
    monkeypatch,
    remote,
    cloud,
):
    from rest_framework.test import APIClient

    from paperless.config import RemoteOCRConfig
    from paperless.parsers.registry import ParserRegistry
    from paperless.parsers.remote import RemoteDocumentParser

    _, document, user = admission
    general_settings.OCR_SERVICE_MICROSERVICE = remote
    general_settings.OCR_SERVICE_PROFILE = "general-multiformat"
    general_settings.OCR_SERVICE_CLOUD_POLICY_DIGEST = "a" * 64
    general_settings.REMOTE_OCR_ENGINE = None
    general_settings.REMOTE_OCR_API_KEY = None
    general_settings.REMOTE_OCR_ENDPOINT = None
    admin = User.objects.create_superuser(username="provider-config-admin")
    client = APIClient()
    client.force_authenticate(admin)
    config_id = client.get("/api/config/").data[0]["id"]
    response = client.patch(
        f"/api/config/{config_id}/",
        {
            "remote_ocr_engine": "azureai",
            "remote_ocr_mode": "always" if cloud else "workflow_only",
            "remote_ocr_api_key": "synthetic-legacy-key",
            "remote_ocr_endpoint": "https://synthetic.cognitiveservices.azure.com",
        },
        format="json",
    )
    assert response.status_code == 200
    assert "synthetic-legacy-key" not in json.dumps(response.data)
    document.source_path.write_bytes(pdf())
    monkeypatch.setattr(
        "documents.ocr_reprocess_connector.check_remote_available",
        lambda factory: None,
    )
    result = admit_reprocess([document.pk], user)
    if not remote:
        assert result == {}
        assert not OcrDeliveryAttempt.objects.exists()
        registry = ParserRegistry()
        registry.register_builtin(RemoteDocumentParser)
        registry.register_builtin(RasterisedDocumentParser)
        assert registry.get_parser_for_file(
            document.mime_type,
            "synthetic.pdf",
            document.source_path,
            allow_remote=RemoteOCRConfig().remote_ocr_by_default,
        ) is (RemoteDocumentParser if cloud else RasterisedDocumentParser)
        return
    app = OcrApplication.objects.get(pk=result["ocr_application_id"])
    saved = app.attempt.request_body
    snapshot = json.loads(json.loads(saved)["snapshot"])
    assert snapshot["remote_ocr_engine"] == ("azureai" if cloud else None)
    assert snapshot["protocol"] == (
        ocr_general.CLOUD_OPTIONS_PROTOCOL
        if cloud
        else ocr_general.MULTIFORMAT_OPTIONS_PROTOCOL
    )
    assert "synthetic-legacy-key" not in saved
    assert "synthetic.cognitiveservices" not in saved
    client.patch(
        f"/api/config/{config_id}/",
        {"remote_ocr_mode": "workflow_only" if cloud else "always"},
        format="json",
    )
    app.attempt.refresh_from_db()
    assert app.attempt.request_body == saved
    subsequent = json.loads(
        ocr_general.multiformat_snapshot("application/pdf", "next.pdf"),
    )
    assert subsequent["remote_ocr_engine"] == (None if cloud else "azureai")


@pytest.mark.parametrize("pin", ["", "invalid", None, "A" * 64, "a" * 63, " " * 64])
def test_cloud_selection_without_service_policy_fails_without_legacy_fallback(
    general_settings,
    pin,
):
    general_settings.OCR_SERVICE_PROFILE = "general-multiformat"
    general_settings.OCR_SERVICE_CLOUD_POLICY_DIGEST = pin
    general_settings.REMOTE_OCR_ENGINE = "azureai"
    general_settings.REMOTE_OCR_MODE = "always"
    with pytest.raises(CoordinationConflict, match="OCR_CLOUD_POLICY_CONFIGURATION"):
        ocr_general.multiformat_snapshot("application/pdf", "synthetic.pdf")


def test_workflow_cloud_override_uses_existing_engine_and_service_credentials(
    general_settings,
):
    general_settings.OCR_SERVICE_PROFILE = "general-multiformat"
    general_settings.OCR_SERVICE_CLOUD_POLICY_DIGEST = "a" * 64
    general_settings.REMOTE_OCR_ENGINE = "azureai"
    general_settings.REMOTE_OCR_MODE = "workflow_only"
    general_settings.REMOTE_OCR_API_KEY = None
    assert (
        json.loads(
            ocr_general.multiformat_snapshot(
                "application/pdf",
                "local.pdf",
            ),
        )["remote_ocr_engine"]
        is None
    )
    value = json.loads(
        ocr_general.multiformat_snapshot(
            "application/pdf",
            "cloud.pdf",
            remote_ocr=True,
        ),
    )
    assert value["execution_policy"]["provider_id"] == "azure-document-intelligence"
    general_settings.REMOTE_OCR_ENGINE = "unknown"
    with pytest.raises(CoordinationConflict, match="OCR_CLOUD_PROVIDER_CONFIGURATION"):
        ocr_general.multiformat_snapshot(
            "application/pdf",
            "cloud.pdf",
            remote_ocr=True,
        )


def test_general_reprocess_authorization_and_input_budget_remain_mandatory(
    admission,
    general_settings,
):
    _, document, _ = admission
    denied = User.objects.create_user(username="general-denied")
    with pytest.raises(CoordinationConflict, match="AUTHORIZATION_DENIED"):
        admit_reprocess([document.pk], denied)
    general_settings.OCR_GENERAL_MAXIMUM_INPUT_BYTES = 1
    with pytest.raises(CoordinationConflict, match="OCR_INPUT_BUDGET"):
        admit_reprocess([document.pk], admission[2])
    assert not OcrDeliveryAttempt.objects.exists()


def test_general_upload_dispatch_uses_existing_intake_without_task_allowlist(
    upload,
    general_settings,
    monkeypatch,
):
    input_doc, metadata, _ = upload
    input_doc.original_file.write_bytes(pdf())
    intake = allocate("general-unlisted-task", input_doc, metadata)
    from documents.data_models import DocumentMetadataOverrides

    general_settings.OCR_I7_MAXIMUM_TEXT_BYTES = 65536
    input_doc.mime_type = "application/pdf"
    consumer = SimpleNamespace(
        input_doc=input_doc,
        unmodified_original=None,
        task_id="general-unlisted-task",
        filename=input_doc.original_file.name,
        working_copy=input_doc.original_file,
        metadata=DocumentMetadataOverrides(owner_id=metadata.owner_id),
    )
    monkeypatch.setattr(
        "documents.ocr_intake.check_remote_available",
        lambda factory: None,
    )

    class Dispatched(Exception):
        pass

    def awaiting_result(row):
        assert row.attempt.route_revision == ocr_general.INTAKE_ROUTE
        raise Dispatched

    monkeypatch.setattr("documents.ocr_intake.materialize", awaiting_result)
    with ExitStack() as stack, RasterisedDocumentParser() as parser:
        token = _intake.set((intake, stack))
        try:
            with pytest.raises(Dispatched):
                parser_for_intake(consumer, parser, produce_archive=False)
        finally:
            _intake.reset(token)
    intake.refresh_from_db()
    assert intake.state == "waiting"
    assert (
        json.loads(json.loads(intake.attempt.request_body)["snapshot"])[
            "archive_intent"
        ]
        is False
    )


def test_general_upload_rejects_cross_channel_or_changed_input_on_retry(
    upload,
    general_settings,
):
    input_doc, metadata, _ = upload
    first = allocate("general-retry", input_doc, metadata)
    assert allocate("general-retry", input_doc, metadata).pk == first.pk
    input_doc.original_file.write_bytes(b"changed")
    with pytest.raises(CoordinationConflict, match="INGRESS_CONFLICT"):
        allocate("general-retry", input_doc, metadata)


@pytest.mark.parametrize("present", [False, True])
def test_general_multipage_intake_completion_and_redelivery_preserve_one_canonical_binding(
    upload,
    general_settings,
    present,
):
    input_doc, metadata, user = upload
    input_doc.original_file.write_bytes(pdf())
    intake = register(
        allocate("general-completion", input_doc, metadata),
        input_doc.original_file.read_bytes(),
        snapshot=ocr_general.options_snapshot(OcrConfig(), present),
    )
    archive = b"%PDF-synthetic intake archive" if present else None
    intake.evidence = {
        **intake.evidence,
        "text": "general intake text",
        "archive_present": present,
        "archive_digest": hashlib.sha256(archive).hexdigest() if present else None,
    }
    token = uuid4()
    OcrMutation.objects.create(
        token=token,
        roots=[],
        generations={},
        kind="legacy-intake",
    )
    intake.mutation_id = token
    intake.state = "applying"
    intake.save(update_fields=["mutation", "state", "evidence"])
    with ExitStack() as stack:
        context = _intake.set((intake, stack))
        try:
            with mutation_scope([], kind="remote-intake", token=token):
                if present:
                    from django.conf import settings

                    archive_path = settings.ARCHIVE_DIR / "general.pdf"
                    archive_path.parent.mkdir(parents=True, exist_ok=True)
                    archive_path.write_bytes(archive)

                with transaction.atomic(), creation_transaction():
                    document = Document.objects.create(
                        title="General synthetic intake",
                        mime_type="application/pdf",
                        owner=user,
                        filename=str(input_doc.original_file),
                        checksum="general-intake-source",
                        content="general intake text",
                        page_count=2,
                        archive_filename="general.pdf" if present else None,
                    )
                    bind(document)
                document.thumbnail_path.parent.mkdir(parents=True, exist_ok=True)
                document.thumbnail_path.write_bytes(b"synthetic thumbnail")
                complete(intake, {"document_id": document.pk})
        finally:
            _intake.reset(context)
    intake.refresh_from_db()
    assert intake.state == "applied"
    assert intake.evidence["completion"]["page_count"] == 2
    general_settings.OCR_SERVICE_MICROSERVICE = False

    @intake_task
    def no_replay(*args):
        pytest.fail("Applied intake executed the original task again")

    assert no_replay(
        SimpleNamespace(request=SimpleNamespace(id="general-completion")),
        input_doc,
        metadata,
    ) == {"document_id": document.pk}


def test_general_uncertain_intake_remains_held_after_switch_rollback(
    upload,
    general_settings,
):
    input_doc, metadata, _ = upload
    intake = allocate("general-uncertain", input_doc, metadata)
    intake.state = "recovery_required"
    intake.save(update_fields=["state"])
    general_settings.OCR_SERVICE_MICROSERVICE = False

    @intake_task
    def no_replay(*args):
        pytest.fail("Uncertain remote work fell back to legacy")

    with pytest.raises(CoordinationConflict, match="RECOVERY_REQUIRED"):
        no_replay(
            SimpleNamespace(request=SimpleNamespace(id="general-uncertain")),
            input_doc,
            metadata,
        )


@pytest.fixture(params=[False, True])
def general_result(continuation, request, monkeypatch, settings):
    document = continuation[0]
    present = request.param
    settings.OCR_G1_ENABLED = True
    settings.OCR_I7_APPLICATION_ENABLED = True
    monkeypatch.setattr(tasks, "should_produce_archive", lambda *args: present)
    monkeypatch.setattr(
        "documents.consumer.should_produce_archive",
        lambda *args: present,
    )
    user = User.objects.create_user(username="general-canonical")
    user.user_permissions.add(Permission.objects.get(codename="change_document"))
    request_id, event_id, correlation = uuid4(), uuid4(), uuid4()
    intent = {
        "context": {
            "event_id": str(event_id),
            "request_id": str(request_id),
            "correlation_id": str(correlation),
            "document_id": str(document.pk),
            "attempt_generation": 1,
            "purpose": "authoritative",
        },
        "snapshot": ocr_general.options_snapshot(OcrConfig(), present),
        "input": {"digest": source_digest(document.source_path)},
        "deadline_seconds": 120,
        "admission_expires_at": (timezone.now() + timedelta(seconds=120)).isoformat(),
    }
    app = CoordinationStore().register_application(
        intent,
        user_id=user.pk,
        origin_reference=request_id,
        route_revision=ocr_general.REPROCESS_ROUTE,
        admission_evidence={"retained_archive": ocr_general.archive_state(document)},
    )
    outcome = json.loads((CATALOG / "vectors/g5.v3.json").read_text())["request"]
    outcome.update(
        event_type="OcrCompleted",
        event_id=str(uuid4()),
        causation_id=str(event_id),
        request_id=str(request_id),
        correlation_id=str(correlation),
        producer="ocr-service",
        purpose="authoritative",
    )
    outcome["target"] = {
        "document_id": str(document.pk),
        "document_version": f"row:{document.pk}:index:root",
    }
    outcome["checksum"]["digest"] = app.source_sha256
    outcome["snapshot"]["required_outputs"]["archive_intent"] = present
    archive = b"%PDF-synthetic general result" if present else None
    output_archive = {"present": present}
    if present:
        output_archive["artifact"] = {
            "artifact_id": str(uuid4()),
            "role": "working_archive",
            "media_type": "application/pdf",
            "byte_length": len(archive),
            "digest": hashlib.sha256(archive).hexdigest(),
        }
    outcome["payload"] = {
        "disposition": "processing_succeeded",
        "processor_kind": "ocr",
        "text": {"representation": "inline", "value": "general service text"},
        "archive": output_archive,
    }
    raw = json.dumps(outcome)
    delivery = candidate() | {
        "body": raw,
        "body_digest": hashlib.sha256(raw.encode()).hexdigest(),
        "event_id": outcome["event_id"],
    }
    receipt = OcrReceiptStore(CATALOG).commit_candidate(app.attempt, delivery)
    result = {
        "request_id": str(app.pk),
        "generation": 1,
        "receipt_id": receipt.pk,
        "receipt_digest": receipt.body_digest,
        "input_digest": app.source_sha256,
        "options_digest": outcome["options_digest"],
        "text": "general service text",
        "working_archive": base64.b64encode(archive).decode() if present else None,
    }
    yield app, result, archive


def stage(app, result):
    return stage_materialized_result(
        app.pk,
        result,
        maximum_text_bytes=4096,
        maximum_pdf_bytes=4096,
    )


def test_general_result_reuses_original_canonical_writer_once(
    continuation,
    general_result,
):
    document, parser, _, _, backend, cache, _ = continuation
    app, result, archive = general_result
    stage(app, result)
    stage(app, result)
    tasks.update_document_content_maybe_archive_file(
        document.pk,
        ocr_application_id=str(app.pk),
    )
    document.refresh_from_db()
    assert document.content == "general service text"
    assert document.archive_path.read_bytes() == (
        archive if archive is not None else b"old archive"
    )
    assert OcrApplication.objects.get(pk=app.pk).state == "applied"
    tasks.update_document_content_maybe_archive_file(
        document.pk,
        ocr_application_id=str(app.pk),
    )
    backend.add_or_update.assert_called_once()
    cache.assert_called_once()
    parser.parse.assert_not_called()
    app.refresh_from_db()
    from documents.ocr_application_recovery import _verify_complete

    proof = _verify_complete(CoordinationStore(), app, app.mutation)
    assert proof["continuation_finished"] is True


@pytest.mark.parametrize(
    "field,value",
    [
        ("text", "altered"),
        ("options_digest", "0" * 64),
        ("input_digest", "0" * 64),
        ("generation", 2),
    ],
)
def test_general_conflicting_materialization_never_becomes_ready(
    general_result,
    field,
    value,
):
    app, result, _ = general_result
    with pytest.raises(CoordinationConflict, match="RESULT_BINDING"):
        stage(app, result | {field: value})
    app.refresh_from_db()
    assert app.state == "waiting"


def test_general_staged_text_integrity_and_revoked_permission_block_application(
    continuation,
    general_result,
):
    document = continuation[0]
    app, result, _ = general_result
    stage(app, result)
    User.objects.get(pk=app.initiator_pk).user_permissions.clear()
    with pytest.raises(CoordinationConflict, match="AUTHORIZATION_DENIED"):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    document.refresh_from_db()
    assert document.content == "old content"
