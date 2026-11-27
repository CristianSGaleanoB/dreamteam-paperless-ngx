import base64
import hashlib
import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User
from django.test import override_settings
from django.utils import timezone

from documents import tasks
from documents.models import Document
from documents.ocr_application import stage_materialized_result
from documents.ocr_application_receipts import OcrApplicationStore
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination import source_digest
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_delivery import DeliveryConflict
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_event_connector import OcrReceiptStore
from documents.search._backend import SearchIndexLockError
from documents.search._backend import TantivyBackend
from documents.tests.test_ocr_delivery import CATALOG
from documents.tests.test_ocr_event_connector import candidate
from documents.tests.test_ocr_remote_reprocess import continuation
from paperless.config import OcrConfig
from paperless.parsers.tesseract import RasterisedDocumentParser

__all__ = ["continuation", "scoped_application"]

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def application(continuation):
    document = continuation[0]
    user = User.objects.create_user(username="i7-app-author")
    user.user_permissions.add(Permission.objects.get(codename="change_document"))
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
        "snapshot": "opaque C#-checked options",
        "input": {"digest": source_digest(document.source_path)},
        "deadline_seconds": 120,
        "admission_expires_at": (timezone.now() + timedelta(seconds=120)).isoformat(),
    }
    store = CoordinationStore()
    app = store.register_application(
        intent,
        user_id=user.pk,
        origin_reference=uuid4(),
        route_revision="i7-reprocess-v2",
    )
    receipt = OcrReceiptStore(CATALOG).commit_candidate(app.attempt, candidate())
    result = {
        "request_id": str(request_id),
        "generation": 1,
        "receipt_id": receipt.pk,
        "receipt_digest": receipt.body_digest,
        "input_digest": app.source_sha256,
        "options_digest": "opaque C#-checked digest",
        "text": "I7 service text 12345",
        "working_archive": base64.b64encode(
            b"%PDF-synthetic I7 working archive",
        ).decode(),
    }
    with override_settings(OCR_G1_ENABLED=True, OCR_I7_APPLICATION_ENABLED=True):
        stage_materialized_result(
            request_id,
            result,
            maximum_text_bytes=1024,
            maximum_pdf_bytes=1024,
        )
        yield store, app, user, result


def test_checked_result_reaches_original_writer_once_and_restart_does_not_repeat(
    continuation,
    application,
):
    document, parser, _, _, backend, cache, _ = continuation
    store, app, _, result = application
    tasks.update_document_content_maybe_archive_file(
        document.pk,
        ocr_application_id=str(app.pk),
    )
    document.refresh_from_db()
    app.refresh_from_db()
    assert document.content == result["text"]
    assert document.archive_path.read_bytes() == base64.b64decode(
        result["working_archive"],
    )
    assert document.archive_checksum == source_digest(document.archive_path)
    assert app.state == "applied"
    assert app.evidence["completion"]["continuation_finished"] is True
    assert app.evidence["completion"]["archive_digest"] == document.archive_checksum
    assert store.inspect(document.pk)["phase"] == "idle"
    parser.parse.assert_not_called()
    backend.add_or_update.assert_called_once()
    cache.assert_called_once_with(document.pk)
    tasks.update_document_content_maybe_archive_file(
        document.pk,
        ocr_application_id=str(app.pk),
    )
    backend.add_or_update.assert_called_once()
    cache.assert_called_once()


def test_real_local_index_receives_the_canonical_text(
    continuation,
    application,
    monkeypatch,
    tmp_path,
):
    document = continuation[0]
    app = application[1]
    backend = TantivyBackend(path=tmp_path)
    backend.open()
    monkeypatch.setattr("documents.search.get_backend", lambda: backend)
    try:
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
        assert document.pk in backend.search_ids("12345", user=None)
        assert OcrApplication.objects.get(pk=app.pk).state == "applied"
    finally:
        backend.close()


def test_revocation_before_claim_does_not_reenter_original_parser_or_writer(
    continuation,
    application,
):
    document, parser, _, _, backend, _, _ = continuation
    _, app, user, _ = application
    user.user_permissions.clear()
    with pytest.raises(CoordinationConflict, match="AUTHORIZATION_DENIED"):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    assert Document.objects.get(pk=document.pk).content == "old content"
    assert OcrApplication.objects.get(pk=app.pk).state == "authorization_denied"
    parser.parse.assert_not_called()
    backend.add_or_update.assert_not_called()


@pytest.fixture
def scoped_application(application, continuation, settings):
    _, app, _, _ = application
    app.refresh_from_db()
    attempt = app.attempt
    intent = json.loads(attempt.request_body)
    scope = {
        "protocol": "i7-scoped-options/1",
        "document_id": app.selected_pk,
        "source_sha256": app.source_sha256,
        "snapshot_sha256": hashlib.sha256(intent["snapshot"].encode()).hexdigest(),
    }
    OcrDeliveryAttempt.objects.filter(pk=attempt.pk).update(
        route_revision="i7-reprocess-scoped-v2",
    )
    app.evidence = {
        **app.evidence,
        "runtime_admission": "g5-force-eng/1",
        "options_scope": scope,
    }
    app.save(update_fields=["evidence"])
    continuation[1].__class__ = RasterisedDocumentParser
    settings.OCR_MODE = "auto"
    settings.OCR_OUTPUT_TYPE = "pdfa"
    settings.ARCHIVE_FILE_GENERATION = "auto"
    settings.OCR_CLEAN = "clean"
    settings.OCR_DESKEW = True
    settings.OCR_ROTATE_PAGES = True
    with patch("documents.consumer.pdf_born_digital_text", return_value=("", False)):
        yield application


def test_scoped_claim_uses_frozen_scope_and_original_writer_once(
    continuation,
    scoped_application,
    settings,
):
    document, parser, _, _, backend, _, _ = continuation
    app = scoped_application[1]
    settings.OCR_I7_SCOPED_OPTIONS_ENABLED = False
    settings.OCR_I7_SCOPED_SNAPSHOT_SHA256 = "changed-after-admission"
    before = vars(OcrConfig())
    tasks.update_document_content_maybe_archive_file(
        document.pk,
        ocr_application_id=str(app.pk),
    )
    app.refresh_from_db()
    assert app.state == "applied"
    assert app.evidence["options_scope"]["protocol"] == "i7-scoped-options/1"
    parser.parse.assert_not_called()
    tasks.update_document_content_maybe_archive_file(
        document.pk,
        ocr_application_id=str(app.pk),
    )
    backend.add_or_update.assert_called_once()
    assert vars(OcrConfig()) == before


@pytest.mark.parametrize(
    "corruption",
    [
        "missing_scope",
        "missing_runtime",
        "protocol",
        "pin",
        "root",
        "source",
        "intent",
        "scope_type",
        "route",
        "scope_extra",
        "source_bytes",
        "application_generation",
        "target",
        "body_json",
        "context_missing",
        "request_id",
        "event_id",
        "correlation_id",
        "document_id",
        "purpose",
        "attempt_generation",
        "boolean_generation",
        "input_digest",
        "snapshot_missing",
        "snapshot_type",
        "snapshot_unicode",
    ],
)
def test_scoped_claim_fails_closed_for_inconsistent_evidence(
    continuation,
    scoped_application,
    settings,
    corruption,
):
    document = continuation[0]
    app = scoped_application[1]
    if corruption == "missing_scope":
        app.evidence.pop("options_scope")
        settings.OCR_MODE = "force"
        settings.OCR_OUTPUT_TYPE = "pdf"
        settings.ARCHIVE_FILE_GENERATION = "always"
        settings.OCR_CLEAN = "none"
        settings.OCR_DESKEW = False
        settings.OCR_ROTATE_PAGES = False
    elif corruption == "missing_runtime":
        app.evidence.pop("runtime_admission")
    elif corruption == "intent":
        OcrDeliveryAttempt.objects.filter(pk=app.pk).update(
            request_fingerprint="0" * 64,
        )
    elif corruption == "scope_type":
        app.evidence["options_scope"] = []
    elif corruption == "route":
        OcrDeliveryAttempt.objects.filter(pk=app.pk).update(
            route_revision="i7-reprocess-scoped-v999",
        )
    elif corruption == "scope_extra":
        app.evidence["options_scope"]["extra"] = True
    elif corruption == "source_bytes":
        document.source_path.write_bytes(b"%PDF-changed synthetic source")
    elif corruption == "application_generation":
        app.generation += 1
        app.save(update_fields=["generation"])
    elif corruption == "target":
        app.selected_pk += 1
        app.save(update_fields=["selected_pk"])
    elif corruption in {
        "body_json",
        "context_missing",
        "request_id",
        "event_id",
        "correlation_id",
        "document_id",
        "purpose",
        "attempt_generation",
        "boolean_generation",
        "input_digest",
        "snapshot_missing",
        "snapshot_type",
        "snapshot_unicode",
    }:
        intent = json.loads(app.attempt.request_body)
        if corruption == "body_json":
            body = "{"
        else:
            if corruption == "context_missing":
                intent.pop("context")
            elif corruption == "input_digest":
                intent["input"]["digest"] = "0" * 64
            elif corruption == "snapshot_missing":
                intent.pop("snapshot")
            elif corruption == "snapshot_type":
                intent["snapshot"] = None
            elif corruption == "snapshot_unicode":
                intent["snapshot"] = "\ud800"
            elif corruption == "boolean_generation":
                intent["context"]["attempt_generation"] = True
            else:
                intent["context"][corruption] = "corrupt"
            body = json.dumps(intent)
        OcrDeliveryAttempt.objects.filter(pk=app.pk).update(
            request_body=body,
            request_fingerprint=hashlib.sha256(body.encode()).hexdigest(),
        )
    else:
        key = {
            "protocol": "protocol",
            "pin": "snapshot_sha256",
            "root": "document_id",
            "source": "source_sha256",
        }[corruption]
        app.evidence["options_scope"][key] = "corrupt"
    app.save(update_fields=["evidence"])
    reason = "TARGET_BINDING" if corruption == "target" else "SCOPED_OPTIONS"
    with pytest.raises(CoordinationConflict, match=reason):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    assert Document.objects.get(pk=document.pk).content == "old content"
    assert OcrApplication.objects.get(pk=app.pk).state == "ready"
    continuation[4].add_or_update.assert_not_called()


def test_unscoped_runtime_options_guard_retains_original_rejection(
    continuation,
    application,
    settings,
):
    app = application[1]
    app.refresh_from_db()
    app.evidence["runtime_admission"] = "g5-force-eng/1"
    app.save(update_fields=["evidence"])
    settings.OCR_MODE = "auto"
    settings.OCR_I7_SCOPED_OPTIONS_ENABLED = True
    with pytest.raises(CoordinationConflict, match="RUNTIME_OPTIONS_CHANGED"):
        tasks.update_document_content_maybe_archive_file(
            continuation[0].pk,
            ocr_application_id=str(app.pk),
        )
    app.refresh_from_db()
    assert app.state == "superseded"
    assert app.evidence["pre_application_rejection"] == "I7_RUNTIME_OPTIONS_CHANGED"
    continuation[1].parse.assert_not_called()
    continuation[4].add_or_update.assert_not_called()


def test_scoped_claim_preserves_changed_archive_policy(
    continuation,
    scoped_application,
    settings,
):
    document = continuation[0]
    app = scoped_application[1]
    settings.ARCHIVE_FILE_GENERATION = "never"
    with pytest.raises(CoordinationConflict, match="ARCHIVE_COHORT"):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    assert Document.objects.get(pk=document.pk).content == "old content"
    assert OcrApplication.objects.get(pk=app.pk).state == "ready"


def test_scoped_claim_preserves_original_revocation_disposition(
    continuation,
    scoped_application,
):
    document = continuation[0]
    _, app, user, _ = scoped_application
    user.user_permissions.clear()
    with pytest.raises(CoordinationConflict, match="AUTHORIZATION_DENIED"):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    assert OcrApplication.objects.get(pk=app.pk).state == "authorization_denied"
    assert Document.objects.get(pk=document.pk).content == "old content"


def test_manual_writer_fences_a_prepared_result_without_rebasing_it(
    continuation,
    application,
):
    document = continuation[0]
    app = application[1]
    Document.objects.filter(pk=document.pk).update(content="manual content")
    with pytest.raises(CoordinationConflict):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    assert Document.objects.get(pk=document.pk).content == "manual content"
    assert OcrApplication.objects.get(pk=app.pk).state == "superseded"


def test_index_failure_holds_committed_canonical_effects_without_replay(
    continuation,
    application,
):
    document, parser, _, _, backend, _, _ = continuation
    store, app, _, _ = application
    backend.add_or_update.side_effect = OSError("synthetic index failure")
    tasks.update_document_content_maybe_archive_file(
        document.pk,
        ocr_application_id=str(app.pk),
    )
    assert OcrApplication.objects.get(pk=app.pk).state == "recovery_required"
    assert Document.objects.get(pk=document.pk).content == "I7 service text 12345"
    assert store.inspect(document.pk)["phase"] == "recovery_required"
    with pytest.raises(CoordinationConflict):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    with pytest.raises(CoordinationConflict, match="OWNED"):
        Document.objects.filter(pk=document.pk).update(content="unsafe fallback")
    parser.parse.assert_not_called()
    backend.add_or_update.assert_called_once()


def test_deferred_index_is_not_mistaken_for_completed_application(
    continuation,
    application,
    monkeypatch,
    tmp_path,
):
    document = continuation[0]
    app = application[1]
    backend = TantivyBackend(path=tmp_path)
    backend.open()
    monkeypatch.setattr("documents.search.get_backend", lambda: backend)
    monkeypatch.setattr(
        backend,
        "batch_update",
        lambda **kw: (_ for _ in ()).throw(
            SearchIndexLockError("synthetic lock exhaustion"),
        ),
    )
    queued = []
    monkeypatch.setattr(
        tasks.index_document,
        "apply_async",
        lambda **kw: queued.append(kw),
    )
    try:
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
        assert queued == [{"args": [document.pk], "countdown": 60}]
        assert OcrApplication.objects.get(pk=app.pk).state == "recovery_required"
    finally:
        backend.close()


def test_disabling_application_does_not_trigger_legacy_replay_of_queued_work(
    continuation,
    application,
):
    document, parser, _, _, _, _, _ = continuation
    _, app, _, _ = application
    with override_settings(OCR_I7_APPLICATION_ENABLED=False):
        with pytest.raises(CoordinationConflict, match="APPLICATION_DISABLED"):
            tasks.update_document_content_maybe_archive_file(
                document.pk,
                ocr_application_id=str(app.pk),
            )
    assert OcrApplication.objects.get(pk=app.pk).state == "ready"
    assert Document.objects.get(pk=document.pk).content == "old content"
    parser.parse.assert_not_called()


def test_parser_cleanup_failure_cannot_commit_applied(continuation, application):
    document = continuation[0]
    app = application[1]
    manager = tasks.get_parser_registry().get_parser_for_file.return_value.return_value
    manager.__exit__.side_effect = RuntimeError("synthetic cleanup failure")
    with pytest.raises(RuntimeError, match="synthetic cleanup failure"):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    assert OcrApplication.objects.get(pk=app.pk).state == "recovery_required"


def test_conflicting_receipt_blocks_a_prepared_application(continuation, application):
    document = continuation[0]
    app = application[1]
    conflict = candidate()
    with pytest.raises(DeliveryConflict, match="RECEIPT_CONFLICT"):
        OcrApplicationStore(CATALOG).commit_candidate(app.attempt, conflict)
    assert OcrApplication.objects.get(pk=app.pk).state == "quarantined"
    with pytest.raises(CoordinationConflict):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    assert Document.objects.get(pk=document.pk).content == "old content"


@pytest.mark.parametrize("corruption", ["target", "receipt", "materialization"])
def test_claim_revalidates_durable_application_binding(
    continuation,
    application,
    corruption,
):
    document = continuation[0]
    app = application[1]
    app.refresh_from_db()
    if corruption == "target":
        OcrApplication.objects.filter(pk=app.pk).update(selected_pk=document.pk + 1)
    elif corruption == "receipt":
        OcrDeliveryReceipt.objects.filter(pk=app.receipt_id).update(
            body="corrupt receipt",
        )
    else:
        app.refresh_from_db()
        OcrApplication.objects.filter(pk=app.pk).update(
            evidence={**app.evidence, "receipt_digest": "0" * 64},
        )
    with pytest.raises(CoordinationConflict):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    assert Document.objects.get(pk=document.pk).content == "old content"
    assert document.archive_path.read_bytes() == b"old archive"


def test_working_archive_is_rechecked_after_thumbnail_preparation(
    continuation,
    application,
):
    from pathlib import Path

    document, parser, _, thumbnail, backend, _, _ = continuation
    app = application[1]
    app.refresh_from_db()

    def corrupt_archive(*args, **kwargs):
        Path(app.evidence["archive_path"]).write_bytes(
            b"%PDF-changed after initial validation",
        )
        return thumbnail

    parser.get_thumbnail.side_effect = corrupt_archive
    tasks.update_document_content_maybe_archive_file(
        document.pk,
        ocr_application_id=str(app.pk),
    )
    assert Document.objects.get(pk=document.pk).content == "old content"
    assert document.archive_path.read_bytes() == b"old archive"
    assert OcrApplication.objects.get(pk=app.pk).state == "recovery_required"
    backend.add_or_update.assert_not_called()
