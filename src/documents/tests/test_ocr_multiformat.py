import hashlib
import json
from types import SimpleNamespace

import pytest

from documents import ocr_general
from documents.ocr_application import MaterializedParser
from documents.ocr_coordination import CoordinationConflict
from documents.tests.test_ocr_coordination import operation
from documents.tests.test_ocr_delivery import CATALOG
from documents.tests.test_ocr_intake import upload
from documents.tests.test_ocr_reprocess_entry import admission

__all__ = ["admission", "operation", "upload"]


def test_multiformat_capabilities_are_additive_and_old_profile_stays_pdf_jpeg(
    settings,
    monkeypatch,
):
    monkeypatch.setenv("PAPERLESS_OCR_BRIDGE_CATALOG", str(CATALOG))
    settings.OCR_SERVICE_MICROSERVICE_CONFIGURED = True
    settings.OCR_SERVICE_MICROSERVICE = True
    settings.OCR_SERVICE_PROFILE = "general-multiformat"
    assert ocr_general.enabled()
    assert {
        "image/png",
        "message/rfc822",
        "text/plain",
        "text/markdown",
    } <= ocr_general.input_media_types()
    assert ocr_general.input_media_types(profile="general-document") == {
        "application/pdf",
        "image/jpeg",
    }


@pytest.mark.django_db
def test_office_admission_and_remote_shell_do_not_require_the_legacy_tika_parser(
    settings,
    monkeypatch,
    tmp_path,
):
    from documents.ocr_application import independent_parser_class
    from documents.parsers import is_mime_type_supported

    monkeypatch.setenv("PAPERLESS_OCR_BRIDGE_CATALOG", str(CATALOG))
    settings.OCR_SERVICE_MICROSERVICE_CONFIGURED = True
    settings.OCR_SERVICE_MICROSERVICE = True
    settings.OCR_SERVICE_PROFILE = "general-multiformat"
    settings.TIKA_ENABLED = False
    settings.SCRATCH_DIR = tmp_path
    media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert is_mime_type_supported(media)
    with independent_parser_class(media)() as parser:
        assert parser.requires_pdf_rendition
        assert ocr_general.select_archive_intent(
            parser,
            media,
            None,
            legacy=lambda *args: pytest.fail("Legacy preparation invoked"),
        )
        with pytest.raises(CoordinationConflict, match="REMOTE_RESULT_REQUIRED"):
            parser.parse(None, media)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("cloud", [False, True])
def test_text_intake_dispatches_new_profile_without_calling_legacy_extraction(
    upload,
    settings,
    monkeypatch,
    cloud,
):
    from contextlib import ExitStack

    from documents.ocr_intake import _intake
    from documents.ocr_intake import allocate
    from documents.ocr_intake import parser_for_intake
    from documents.ocr_intake import remote_intake_parser_class

    input_doc, metadata, _ = upload
    settings.OCR_SERVICE_MICROSERVICE_CONFIGURED = True
    settings.OCR_SERVICE_MICROSERVICE = True
    settings.OCR_SERVICE_PROFILE = "general-multiformat"
    settings.OCR_SERVICE_CLOUD_POLICY_DIGEST = "a" * 64
    settings.REMOTE_OCR_ENGINE = "azureai"
    settings.REMOTE_OCR_MODE = "workflow_only"
    monkeypatch.setenv("PAPERLESS_OCR_BRIDGE_CATALOG", str(CATALOG))
    monkeypatch.setattr("documents.ocr_intake.check_remote_available", lambda _: None)
    input_doc.original_file.write_bytes(b"Synthetic independent text")
    row = allocate("multiformat-text-task", input_doc, metadata)
    from documents.data_models import DocumentMetadataOverrides

    settings.OCR_I7_MAXIMUM_TEXT_BYTES = 65536
    input_doc.mime_type = "text/plain"
    consumer = SimpleNamespace(
        input_doc=input_doc,
        unmodified_original=None,
        task_id="multiformat-text-task",
        working_copy=input_doc.original_file,
        filename="synthetic.md",
        metadata=DocumentMetadataOverrides(
            owner_id=metadata.owner_id,
            remote_ocr=cloud,
        ),
    )

    class Dispatched(Exception):
        pass

    def dispatched(intake):
        intent = json.loads(intake.attempt.request_body)
        snapshot = json.loads(intent["snapshot"])
        assert snapshot["protocol"] == (
            "paperless-ocr-options/4" if cloud else "paperless-ocr-options/3"
        )
        assert snapshot["document_options"]["archive_policy"] == "text-only"
        assert intent["input"]["media_type"] == "text/plain"
        assert intake.attempt.route_revision == "general-multiformat-intake-v1"
        raise Dispatched

    monkeypatch.setattr("documents.ocr_intake.materialize", dispatched)
    monkeypatch.setattr(
        "paperless.parsers.text.TextDocumentParser.parse",
        lambda *args, **kwargs: pytest.fail("Legacy text parser invoked"),
    )
    with ExitStack() as stack:
        token = _intake.set((row, stack))
        try:
            with remote_intake_parser_class("text/plain")() as parser:
                with pytest.raises(Dispatched):
                    parser_for_intake(consumer, parser, produce_archive=False)
        finally:
            _intake.reset(token)


@pytest.mark.parametrize("cloud_pin", ["", "a" * 64])
@pytest.mark.django_db
def test_multiformat_snapshot_preserves_resolved_processing_context(
    settings,
    cloud_pin,
):
    settings.OCR_SERVICE_PROFILE = "general-multiformat"
    settings.TIME_ZONE = "America/La_Paz"
    settings.EMAIL_PARSE_DEFAULT_LAYOUT = 2
    settings.OCR_SERVICE_CLOUD_POLICY_DIGEST = cloud_pin
    settings.REMOTE_OCR_ENGINE = "azureai" if cloud_pin else None
    settings.REMOTE_OCR_MODE = "always"
    config = SimpleNamespace(
        mode="auto",
        language="eng",
        output_type="pdf",
        pages=None,
        clean="none",
        deskew=False,
        rotate=False,
        rotate_threshold=12,
        image_dpi=None,
        max_image_pixel=25_000_000,
        color_conversion_strategy="RGB",
        user_args=None,
    )
    value = json.loads(
        ocr_general.options_snapshot(
            config,
            archive_intent=True,
            file_name="report.docx",
        ),
    )
    assert value["protocol"] == (
        "paperless-ocr-options/4" if cloud_pin else "paperless-ocr-options/3"
    )
    if cloud_pin:
        assert value["execution_policy"] == {
            "provider_id": "azure-document-intelligence",
            "revision": 1,
            "manifest_digest": cloud_pin,
        }
    else:
        assert "execution_policy" not in value
    assert value["document_options"] == {
        "file_name": "report.docx",
        "time_zone": "America/La_Paz",
        "mail_layout": 2,
        "archive_policy": "always",
    }


def test_returned_date_metadata_and_page_count_do_not_call_a_legacy_extractor():
    class LegacyUnavailable:
        def __getattr__(self, name):
            raise AssertionError(f"Legacy parser accessed: {name}")

    extraction = {
        "source_media_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "date": "2026-11-18T12:30:00.0000000+00:00",
        "canonical_page_count": 3,
        "metadata": [
            {"namespace": "", "prefix": "", "key": "Author", "value": "Synthetic"},
        ],
        "archive_metadata": [],
        "source_page_count": None,
        "source_frame_count": None,
        "rendition_page_count": 3,
        "method": "text_extraction",
    }
    raw = json.dumps(
        extraction,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    evidence = {
        "multiformat": True,
        "extraction": extraction,
        "extraction_digest": hashlib.sha256(raw.encode()).hexdigest(),
    }
    parser = MaterializedParser(LegacyUnavailable(), evidence)
    assert parser.get_date().year == 2026
    assert parser.get_page_count(None, extraction["source_media_type"]) == 3
    assert (
        parser.extract_metadata(None, extraction["source_media_type"])
        == extraction["metadata"]
    )
    evidence["extraction"]["canonical_page_count"] = 4
    with pytest.raises(CoordinationConflict, match="GENERAL_EXTRACTION_BINDING"):
        parser.get_page_count(None, extraction["source_media_type"])


@pytest.fixture
def digital_pdf_result(admission, settings, request):
    from uuid import uuid4

    from documents.ocr_coordination import CoordinationStore
    from documents.ocr_coordination import source_digest
    from documents.ocr_event_connector import OcrReceiptStore
    from documents.tests.test_ocr_event_connector import candidate
    from paperless.config import OcrConfig

    _, document, user = admission
    settings.OCR_SERVICE_MICROSERVICE_CONFIGURED = True
    settings.OCR_SERVICE_MICROSERVICE = True
    settings.OCR_SERVICE_PROFILE = "general-multiformat"
    request_id = uuid4()
    intent = {
        "context": {
            "event_id": str(uuid4()),
            "request_id": str(request_id),
            "correlation_id": str(uuid4()),
            "document_id": str(document.pk),
            "attempt_generation": 1,
            "purpose": "authoritative",
        },
        "snapshot": ocr_general.options_snapshot(
            OcrConfig(),
            archive_intent=True,
            profile=ocr_general.MULTIFORMAT_PROFILE,
            file_name="digital.pdf",
            archive_policy=getattr(request, "param", "auto"),
        ),
        "input": {
            "digest": source_digest(document.source_path),
            "media_type": "application/pdf",
        },
        "deadline_seconds": 120,
    }
    app = CoordinationStore().register_application(
        intent,
        user_id=user.pk,
        origin_reference=request_id,
        route_revision=ocr_general.MULTIFORMAT_REPROCESS_ROUTE,
    )
    outcome = json.loads((CATALOG / "vectors/g5.v5.json").read_text())["completed"]
    outcome.update(
        event_id=str(uuid4()),
        request_id=str(request_id),
        purpose="authoritative",
        correlation_id=intent["context"]["correlation_id"],
        causation_id=intent["context"]["event_id"],
        target={
            "document_id": str(document.pk),
            "document_version": app.version_string,
        },
    )
    outcome["checksum"]["digest"] = app.source_sha256
    extraction = outcome["payload"]["extraction"]
    extraction.update(
        source_media_type="application/pdf",
        source_has_text=True,
        source_frame_count=None,
        source_page_count=2,
        canonical_page_count=2,
        rendition_page_count=None,
    )
    text = "Synthetic digital PDF text with Unicode: café."
    outcome["payload"]["text"] = {"representation": "inline", "value": text}
    outcome["payload"]["archive"] = {"present": False}
    raw = json.dumps(outcome)
    receipt = OcrReceiptStore(CATALOG).commit_candidate(
        app.attempt,
        candidate()
        | {
            "body": raw,
            "body_digest": hashlib.sha256(raw.encode()).hexdigest(),
            "event_id": outcome["event_id"],
        },
    )
    return app, {
        "request_id": str(app.pk),
        "generation": app.generation,
        "input_digest": app.source_sha256,
        "receipt_id": receipt.pk,
        "receipt_digest": receipt.body_digest,
        "options_digest": outcome["options_digest"],
        "text": text,
        "working_archive": None,
        "extraction": extraction,
    }


@pytest.mark.django_db(transaction=True)
def test_digital_pdf_auto_policy_accepts_checked_text_without_an_archive(
    digital_pdf_result,
):
    from documents.ocr_application import stage_materialized_result

    app, result = digital_pdf_result
    evidence = stage_materialized_result(
        app.pk,
        result,
        maximum_text_bytes=4096,
        maximum_pdf_bytes=4096,
    )
    assert evidence["archive_intent"] is True
    assert evidence["archive_required"] is False
    assert evidence["archive_present"] is False
    assert evidence["text"] == result["text"]
    MaterializedParser(None, evidence).parse(
        None,
        "application/pdf",
        produce_archive=True,
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "field,value",
    [
        ("input_media_type", "image/jpeg"),
        ("input_media_type", None),
        ("text_digest", "0" * 64),
        ("text", "different text"),
        ("archive_path", "/unexpected.pdf"),
        ("archive_digest", "a" * 64),
        ("archive_bytes", 1),
        ("archive_required", True),
        ("archive_intent", False),
    ],
)
def test_text_only_digital_pdf_rejects_each_corrupted_integrity_predicate(
    digital_pdf_result,
    field,
    value,
):
    from documents.ocr_application import load_materialization
    from documents.ocr_application import stage_materialized_result

    app, result = digital_pdf_result
    stage_materialized_result(
        app.pk,
        result,
        maximum_text_bytes=4096,
        maximum_pdf_bytes=4096,
    )
    app.refresh_from_db()
    app.evidence[field] = value
    with pytest.raises(CoordinationConflict, match="MATERIALIZATION_INTEGRITY"):
        load_materialization(app)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("digital_pdf_result", ["always"], indirect=True)
def test_required_archive_cannot_be_replaced_by_text_only(digital_pdf_result):
    from documents.ocr_application import stage_materialized_result

    app, result = digital_pdf_result
    with pytest.raises(CoordinationConflict, match="GENERAL_RESULT_BINDING"):
        stage_materialized_result(
            app.pk,
            result,
            maximum_text_bytes=4096,
            maximum_pdf_bytes=4096,
        )


@pytest.mark.django_db(transaction=True)
def test_existing_ready_evidence_derives_requirement_without_rewriting_it(
    digital_pdf_result,
):
    from documents.ocr_application import load_materialization
    from documents.ocr_application import stage_materialized_result

    app, result = digital_pdf_result
    stage_materialized_result(
        app.pk,
        result,
        maximum_text_bytes=4096,
        maximum_pdf_bytes=4096,
    )
    app.refresh_from_db()
    app.evidence.pop("archive_required")
    evidence = load_materialization(app)
    assert evidence["archive_present"] is False
    assert evidence["archive_intent"] is True
    assert "archive_required" not in evidence
