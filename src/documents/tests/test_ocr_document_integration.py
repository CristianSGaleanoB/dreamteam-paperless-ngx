import base64
import hashlib
import json
from contextlib import ExitStack
from types import SimpleNamespace
from uuid import uuid4

import pytest

from documents import ocr_general
from documents.ocr_application import MaterializedParser
from documents.ocr_artifacts import ArtifactError
from documents.ocr_artifacts import ArtifactVolume
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_coordination_models import OcrIntake
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_intake import _intake
from documents.ocr_intake import allocate
from documents.ocr_intake import parser_for_intake
from documents.ocr_reprocess_connector import admit_reprocess
from documents.tests.test_ocr_coordination import operation
from documents.tests.test_ocr_delivery import CATALOG
from documents.tests.test_ocr_intake import upload
from documents.tests.test_ocr_reprocess_entry import admission
from paperless.config import OcrConfig
from paperless.parsers.tesseract import RasterisedDocumentParser
from paperless.parsers.text import TextDocumentParser

__all__ = ["admission", "operation", "upload"]
pytestmark = pytest.mark.django_db(transaction=True)


def jpeg():
    vector = json.loads((CATALOG / "vectors/g5.v4.json").read_text())
    return base64.b64decode(vector["input_content_base64"])


@pytest.fixture
def document_settings(settings, monkeypatch):
    settings.OCR_SERVICE_MICROSERVICE_CONFIGURED = True
    settings.OCR_SERVICE_MICROSERVICE = True
    settings.OCR_SERVICE_PROFILE = "general-document"
    settings.OCR_GENERAL_MAXIMUM_INPUT_BYTES = 20 * 1024 * 1024
    settings.OCR_I7_DOCUMENT_IDS = ()
    settings.OCR_I8_TASK_IDS = set()
    settings.OCR_I7_SYNTHETIC_INPUT_SHA256S = set()
    settings.OCR_I8_SYNTHETIC_INPUT_SHA256S = set()
    monkeypatch.setenv("PAPERLESS_OCR_BRIDGE_CATALOG", str(CATALOG))
    return settings


def test_document_profile_uses_additive_options_protocol(document_settings):
    assert ocr_general.enabled()
    snapshot = json.loads(
        ocr_general.options_snapshot(OcrConfig(), archive_intent=True),
    )
    assert snapshot["protocol"] == "paperless-ocr-options/2"
    assert snapshot["archive_intent"] is True


def test_jpeg_reprocess_stages_original_media_without_fixture_enrollment(
    admission,
    document_settings,
    monkeypatch,
):
    store, document, user = admission
    document.mime_type = "image/jpeg"
    document.save(update_fields=["mime_type"])
    original = jpeg()
    document.source_path.write_bytes(original)
    monkeypatch.setattr(
        "documents.ocr_reprocess_connector.check_remote_available",
        lambda factory: None,
    )
    result = admit_reprocess([document.pk], user)
    application = OcrApplication.objects.get(pk=result["ocr_application_id"])
    intent = json.loads(application.attempt.request_body)
    assert intent["input"]["media_type"] == "image/jpeg"
    assert intent["input"]["digest"] == hashlib.sha256(original).hexdigest()
    assert application.attempt.route_revision == "general-document-reprocess-v1"
    assert json.loads(intent["snapshot"])["protocol"] == "paperless-ocr-options/2"
    assert document.source_path.read_bytes() == original
    duplicate = store.register_application(
        intent,
        user_id=user.pk,
        origin_reference=application.origin_reference,
        route_revision=application.attempt.route_revision,
    )
    assert duplicate.pk == application.pk
    assert duplicate.generation == application.generation
    assert OcrDeliveryAttempt.objects.count() == 1


def test_jpeg_intake_reaches_existing_dispatch_with_correct_media(
    upload,
    document_settings,
    monkeypatch,
):
    input_doc, metadata, _ = upload
    input_doc.original_file.write_bytes(jpeg())
    intake = allocate("document-unlisted-task", input_doc, metadata)
    assert intake is not None
    from documents.data_models import DocumentMetadataOverrides

    document_settings.OCR_I7_MAXIMUM_TEXT_BYTES = 65536
    input_doc.mime_type = "image/jpeg"
    consumer = SimpleNamespace(
        input_doc=input_doc,
        unmodified_original=None,
        task_id="document-unlisted-task",
        filename=input_doc.original_file.name,
        working_copy=input_doc.original_file,
        metadata=DocumentMetadataOverrides(owner_id=metadata.owner_id),
    )
    monkeypatch.setattr("documents.ocr_intake.check_remote_available", lambda _: None)

    class Dispatched(Exception):
        pass

    def awaiting_result(row):
        intent = json.loads(row.attempt.request_body)
        assert intent["input"]["media_type"] == "image/jpeg"
        assert row.attempt.route_revision == "general-document-intake-v1"
        raise Dispatched

    monkeypatch.setattr("documents.ocr_intake.materialize", awaiting_result)
    for _ in range(2):
        with ExitStack() as stack, RasterisedDocumentParser() as parser:
            token = _intake.set((intake, stack))
            try:
                with pytest.raises(Dispatched):
                    parser_for_intake(consumer, parser, produce_archive=True)
            finally:
                _intake.reset(token)
        document_settings.OCR_SERVICE_MICROSERVICE = False
        document_settings.OCR_SERVICE_PROFILE = "i7-synthetic"
        retained = allocate("document-unlisted-task", input_doc, metadata)
        assert retained.pk == intake.pk
        assert retained.request_id == intake.request_id
        intake = retained
    assert OcrDeliveryAttempt.objects.count() == 1


def test_unsupported_raster_intake_is_explicit_before_registration(
    upload,
    document_settings,
):
    input_doc, metadata, _ = upload
    intake = allocate("unsupported-raster-task", input_doc, metadata)
    consumer = SimpleNamespace(
        input_doc=SimpleNamespace(mime_type="image/png"),
        working_copy=input_doc.original_file,
        metadata=SimpleNamespace(owner_id=metadata.owner_id, remote_ocr=False),
    )
    with ExitStack() as stack, RasterisedDocumentParser() as parser:
        token = _intake.set((intake, stack))
        try:
            with pytest.raises(
                CoordinationConflict,
                match="OCR_UNSUPPORTED_CAPABILITY",
            ):
                parser_for_intake(consumer, parser, produce_archive=True)
        finally:
            _intake.reset(token)
    assert not OcrDeliveryAttempt.objects.exists()


def test_non_ocr_intake_retains_original_parser_without_remote_registration(
    upload,
    document_settings,
):
    input_doc, metadata, _ = upload
    intake = allocate("local-text-task", input_doc, metadata)
    consumer = SimpleNamespace(
        input_doc=SimpleNamespace(mime_type="text/plain"),
        working_copy=input_doc.original_file,
        metadata=SimpleNamespace(owner_id=metadata.owner_id, remote_ocr=False),
    )
    with ExitStack() as stack, TextDocumentParser() as parser:
        token = _intake.set((intake, stack))
        try:
            assert parser_for_intake(consumer, parser, produce_archive=False) is parser
        finally:
            _intake.reset(token)
    retained = OcrIntake.objects.get(pk=intake.pk)
    assert retained.state == "excluded"
    assert retained.evidence["i9_legacy_reason"] == "non_ocr_processing"
    assert not OcrDeliveryAttempt.objects.exists()


def test_bound_image_materialization_does_not_require_pdf_source_mime():
    parser = MaterializedParser(
        None,
        {"archive_intent": True, "input_media_type": "image/jpeg"},
    )
    parser.parse(None, "image/jpeg", produce_archive=True)
    with pytest.raises(CoordinationConflict):
        parser.parse(None, "image/png", produce_archive=True)


def test_legacy_selection_keeps_jpeg_on_original_reprocess(
    admission,
    document_settings,
):
    _, document, user = admission
    document_settings.OCR_SERVICE_MICROSERVICE = False
    document.mime_type = "image/jpeg"
    document.save(update_fields=["mime_type"])
    assert admit_reprocess([document.pk], user) == {}
    assert not OcrDeliveryAttempt.objects.exists()


def test_jpeg_claim_revalidates_saved_media_after_acquiring_ownership(
    admission,
    document_settings,
    monkeypatch,
):
    store, document, user = admission
    document.mime_type = "image/jpeg"
    document.save(update_fields=["mime_type"])
    document.source_path.write_bytes(jpeg())
    monkeypatch.setattr(
        "documents.ocr_reprocess_connector.check_remote_available",
        lambda factory: None,
    )
    result = admit_reprocess([document.pk], user)
    application = OcrApplication.objects.get(pk=result["ocr_application_id"])
    body = "{}"
    receipt = OcrDeliveryReceipt.objects.create(
        attempt=application.attempt,
        producer="ocr-service",
        event_id=uuid4(),
        body=body,
        body_digest=hashlib.sha256(body.encode()).hexdigest(),
        disposition="received",
        stream_name="claim-unit-test",
        group_name="claim-unit-test",
        entry_id="1-0",
    )
    store.ready(
        application.pk,
        receipt.pk,
        {
            "input_digest": application.source_sha256,
            "receipt_digest": receipt.body_digest,
        },
    )
    document_settings.OCR_SERVICE_MICROSERVICE = False
    document_settings.OCR_SERVICE_PROFILE = "i7-synthetic"
    token = store.claim(application.pk)
    application.refresh_from_db()
    assert application.state == "applying"
    assert application.mutation_id == token
    assert document.source_path.read_bytes() == jpeg()
    assert OcrDeliveryAttempt.objects.count() == 1


def test_retained_jpeg_media_and_authority_survive_selector_and_profile_changes(
    admission,
    document_settings,
    monkeypatch,
):
    store, document, user = admission
    document.mime_type = "image/jpeg"
    document.save(update_fields=["mime_type"])
    document.source_path.write_bytes(jpeg())
    monkeypatch.setattr(
        "documents.ocr_reprocess_connector.check_remote_available",
        lambda factory: None,
    )
    result = admit_reprocess([document.pk], user)
    application = OcrApplication.objects.get(pk=result["ocr_application_id"])
    document_settings.OCR_SERVICE_MICROSERVICE = False
    document_settings.OCR_SERVICE_PROFILE = "i7-synthetic"
    media = ocr_general.media_types_for_attempt(application.attempt)
    assert media == {"image/jpeg"}
    assert store._eligible(document.pk, user.pk, media_types=media).pk == document.pk
    assert ocr_general.canonical_page_count_valid(
        SimpleNamespace(mime_type="image/jpeg", page_count=None),
        application.attempt,
    )
    assert not ocr_general.canonical_page_count_valid(
        SimpleNamespace(mime_type="image/jpeg", page_count=1),
        application.attempt,
    )
    document.mime_type = "image/png"
    document.save(update_fields=["mime_type"])
    with pytest.raises(CoordinationConflict, match="G1_INELIGIBLE_ROOT"):
        store._eligible(document.pk, user.pk, media_types=media)


def test_unsupported_raster_reprocess_is_explicit_before_registration(
    admission,
    document_settings,
):
    _, document, user = admission
    document.mime_type = "image/png"
    document.save(update_fields=["mime_type"])
    with pytest.raises(CoordinationConflict, match="OCR_UNSUPPORTED_CAPABILITY"):
        admit_reprocess([document.pk], user)
    assert not OcrDeliveryAttempt.objects.exists()


def test_non_ocr_reprocess_retains_original_handler_without_remote_attempt(
    admission,
    document_settings,
):
    _, document, user = admission
    document.mime_type = "text/plain"
    document.save(update_fields=["mime_type"])
    assert admit_reprocess([document.pk], user) == {}
    assert not OcrDeliveryAttempt.objects.exists()


def test_image_staging_rejects_mislabeled_content_before_creating_holds(
    document_settings,
    tmp_path,
):
    from uuid import uuid4

    volume = ArtifactVolume(tmp_path)
    with pytest.raises(ArtifactError, match="ARTIFACT_MEDIA"):
        volume.stage_input(
            str(uuid4()),
            b"not an image",
            holder_id="acl-obligation",
            media_type="image/jpeg",
        )
    assert not (tmp_path / "ocr-control").exists()
