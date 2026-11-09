import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import pytest
from django.contrib.auth.models import User
from django.test import override_settings
from paperless.config import OcrConfig
from rest_framework.test import APIRequestFactory
from rest_framework.test import force_authenticate

from documents.ocr_application_waiters import authorize_pre_application_retry
from documents.ocr_application_waiters import close_continuation
from documents.ocr_application_waiters import own_continuation
from documents.ocr_backend import RemoteUnavailableBeforeAdmission
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination import source_digest
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_coordination_models import OcrMutationTarget
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_reprocess_connector import admit_reprocess
from documents.tests.test_ocr_coordination import operation
from documents.tests.test_ocr_coordination import register
from documents.views import ReprocessDocumentsView

__all__ = ["operation"]

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def admission(operation, tmp_path):
    store, document, user, _ = operation
    document.source_path.write_bytes(b"%PDF-synthetic admission source")
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text("{}")
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir()
    with override_settings(
        OCR_G1_ENABLED=True,
        OCR_I7_APPLICATION_ENABLED=True,
        OCR_I7_DOCUMENT_IDS=(document.pk,),
        OCR_I7_SYNTHETIC_INPUT_SHA256S={source_digest(document.source_path)},
        OCR_I7_SNAPSHOT_FILE=snapshot,
        OCR_I7_ARTIFACT_ROOT=artifacts,
        OCR_I7_EXECUTION_DEADLINE_SECONDS=120,
        OCR_I7_WAIT_SECONDS=180,
        OCR_MODE="force",
        OCR_LANGUAGE="eng",
        OCR_OUTPUT_TYPE="pdf",
        ARCHIVE_FILE_GENERATION="always",
        OCR_CLEAN="none",
        OCR_DESKEW=False,
        OCR_ROTATE_PAGES=False,
        OCR_ROTATE_PAGES_THRESHOLD=12.0,
        OCR_PAGES=None,
        OCR_IMAGE_DPI=None,
        OCR_MAX_IMAGE_PIXELS=None,
        OCR_COLOR_CONVERSION_STRATEGY="RGB",
        OCR_USER_ARGS=None,
    ):
        yield store, document, user


def request_for(document, user):
    request = APIRequestFactory().post(
        "/api/documents/reprocess/",
        {"documents": [document.pk]},
        format="json",
    )
    force_authenticate(request, user=user)
    return request


def test_original_authorized_api_commits_intent_before_original_task_enqueue(admission):
    store, document, user = admission

    def enqueued(*, kwargs, headers):
        application = OcrApplication.objects.get(pk=kwargs["ocr_application_id"])
        assert application.initiator_pk == user.pk
        assert application.state == "waiting"
        assert application.attempt.send_count == 0
        assert store.inspect(document.pk)["owner_token"] is None

    with patch(
        "documents.bulk_edit.update_document_content_maybe_archive_file.apply_async",
        side_effect=enqueued,
    ) as enqueue:
        response = ReprocessDocumentsView.as_view()(request_for(document, user))
    assert response.status_code == 200
    enqueue.assert_called_once()
    assert OcrDeliveryAttempt.objects.count() == 1


def test_original_api_authorization_denial_never_creates_intent_or_enqueues(admission):
    _, document, _ = admission
    denied = User.objects.create_user(username="i7-no-permission")
    with patch(
        "documents.bulk_edit.update_document_content_maybe_archive_file.apply_async",
    ) as enqueue:
        response = ReprocessDocumentsView.as_view()(request_for(document, denied))
    assert response.status_code == 403
    assert not OcrDeliveryAttempt.objects.exists()
    enqueue.assert_not_called()


@pytest.mark.parametrize("excluded", ["disabled", "cohort", "options"])
def test_excluded_work_preserves_original_task_arguments_without_a_remote_intent(
    admission,
    excluded,
):
    _, document, user = admission
    change = {
        "disabled": {"OCR_I7_APPLICATION_ENABLED": False},
        "cohort": {"OCR_I7_DOCUMENT_IDS": ()},
        "options": {"OCR_MODE": "auto"},
    }[excluded]
    with (
        override_settings(**change),
        patch(
            "documents.bulk_edit.update_document_content_maybe_archive_file.apply_async",
        ) as enqueue,
    ):
        response = ReprocessDocumentsView.as_view()(request_for(document, user))
    assert response.status_code == 200
    assert enqueue.call_args.kwargs["kwargs"] == {
        "document_id": document.pk,
        "remote_ocr": False,
    }
    assert not OcrDeliveryAttempt.objects.exists()


def test_waiter_timeout_or_return_is_not_permission_to_start_another_continuation(
    operation,
):
    application = register(operation)
    owner = own_continuation(application.pk)
    with pytest.raises(CoordinationConflict, match="ALREADY_OWNED"):
        own_continuation(application.pk)
    close_continuation(application.pk, owner)
    with pytest.raises(CoordinationConflict, match="ALREADY_OWNED"):
        own_continuation(application.pk)
    with pytest.raises(CoordinationConflict, match="STOPPED_OWNER_EVIDENCE"):
        authorize_pre_application_retry(application.pk)


def test_frozen_admission_is_rejected_before_input_staging(admission):
    _, document, user = admission
    OcrMutationTarget.objects.update_or_create(
        pk=document.pk,
        defaults={"admission_frozen": True},
    )
    with (
        patch(
            "documents.ocr_reprocess_connector.ArtifactVolume.stage_input",
            side_effect=AssertionError("frozen admission staged input"),
        ),
        pytest.raises(CoordinationConflict, match="ADMISSION_FROZEN"),
    ):
        admit_reprocess([document.pk], user)
    assert not OcrDeliveryAttempt.objects.exists()


@pytest.fixture
def scoped_admission(admission, settings):
    snapshot = settings.OCR_I7_SNAPSHOT_FILE
    settings.OCR_I7_SCOPED_OPTIONS_ENABLED = True
    settings.OCR_I7_SCOPED_SNAPSHOT_SHA256 = hashlib.sha256(
        snapshot.read_bytes(),
    ).hexdigest()
    settings.OCR_MODE = "auto"
    settings.OCR_OUTPUT_TYPE = "pdfa"
    settings.ARCHIVE_FILE_GENERATION = "auto"
    settings.OCR_CLEAN = "clean"
    settings.OCR_DESKEW = True
    settings.OCR_ROTATE_PAGES = True
    with patch("documents.consumer.pdf_born_digital_text", return_value=("", False)):
        yield admission


def test_scoped_admission_freezes_options_without_changing_legacy_config(
    scoped_admission,
    settings,
):
    _, document, user = scoped_admission
    before = vars(OcrConfig())
    result = admit_reprocess([document.pk], user)
    assert "ocr_application_id" in result
    application = OcrApplication.objects.get(pk=result["ocr_application_id"])
    assert application.attempt.route_revision == "i7-reprocess-scoped-v2"
    scope = application.evidence["options_scope"]
    assert scope == {
        "protocol": "i7-scoped-options/1",
        "document_id": document.pk,
        "source_sha256": source_digest(document.source_path),
        "snapshot_sha256": settings.OCR_I7_SCOPED_SNAPSHOT_SHA256,
    }
    intent = json.loads(application.attempt.request_body)
    assert (
        hashlib.sha256(intent["snapshot"].encode()).hexdigest()
        == scope["snapshot_sha256"]
    )
    assert application.attempt.send_count == 0
    assert vars(OcrConfig()) == before


@pytest.mark.parametrize(
    "excluded",
    ["scope_off", "root", "hash", "multiple", "user", "cloud"],
)
def test_scoped_admission_exclusions_preserve_legacy_and_do_not_stage(
    scoped_admission,
    settings,
    excluded,
):
    _, document, user = scoped_admission
    ids = [document.pk]
    if excluded == "scope_off":
        settings.OCR_I7_SCOPED_OPTIONS_ENABLED = False
    elif excluded == "root":
        settings.OCR_I7_DOCUMENT_IDS = (document.pk + 100,)
    elif excluded == "hash":
        settings.OCR_I7_SYNTHETIC_INPUT_SHA256S = {"0" * 64}
    elif excluded == "multiple":
        ids.append(document.pk + 100)
    elif excluded == "user":
        user = None
    before = vars(OcrConfig())
    with patch("documents.ocr_reprocess_connector.ArtifactVolume.stage_input") as stage:
        assert admit_reprocess(ids, user, remote_ocr=excluded == "cloud") == {}
    stage.assert_not_called()
    assert not OcrDeliveryAttempt.objects.exists()
    assert vars(OcrConfig()) == before


@pytest.mark.parametrize("pin", ["", "bad", "0" * 64, None])
def test_scoped_admission_rejects_bad_snapshot_pin_before_publication(
    scoped_admission,
    settings,
    pin,
):
    _, document, user = scoped_admission
    settings.OCR_I7_SCOPED_SNAPSHOT_SHA256 = pin
    with (
        patch("documents.ocr_reprocess_connector.ArtifactVolume.stage_input") as stage,
        pytest.raises(CoordinationConflict, match="SCOPED_OPTIONS"),
    ):
        admit_reprocess([document.pk], user)
    stage.assert_not_called()
    assert not OcrDeliveryAttempt.objects.exists()


@pytest.mark.parametrize("policy", ["never", "born_digital"])
def test_scoped_admission_preserves_original_archive_policy(
    scoped_admission,
    settings,
    policy,
):
    _, document, user = scoped_admission
    if policy == "never":
        settings.ARCHIVE_FILE_GENERATION = "never"
    with (
        patch(
            "documents.consumer.pdf_born_digital_text",
            return_value=("", policy == "born_digital"),
        ),
        pytest.raises(CoordinationConflict, match="ARCHIVE_COHORT"),
    ):
        admit_reprocess([document.pk], user)
    assert not OcrDeliveryAttempt.objects.exists()


def test_scoped_admission_preserves_current_authorization(scoped_admission):
    _, document, _ = scoped_admission
    denied = User.objects.create_user(username="scoped-no-permission")
    with pytest.raises(CoordinationConflict, match="AUTHORIZATION_DENIED"):
        admit_reprocess([document.pk], denied)
    assert not OcrDeliveryAttempt.objects.exists()


def test_scoped_safe_fallback_keeps_original_legacy_options(scoped_admission):
    store, document, user = scoped_admission
    before = vars(OcrConfig())
    with patch(
        "documents.ocr_reprocess_connector.check_remote_available",
        side_effect=RemoteUnavailableBeforeAdmission,
    ):
        assert admit_reprocess([document.pk], user) == {}
    assert not OcrDeliveryAttempt.objects.exists()
    assert store.inspect(document.pk)["owner_token"] is None
    assert vars(OcrConfig()) == before


def test_scoped_pin_failure_is_not_hidden_by_availability_fallback(
    scoped_admission,
    settings,
):
    _, document, user = scoped_admission
    settings.OCR_I7_SCOPED_SNAPSHOT_SHA256 = "0" * 64
    with (
        patch(
            "documents.ocr_reprocess_connector.check_remote_available",
            side_effect=RemoteUnavailableBeforeAdmission,
        ) as probe,
        pytest.raises(CoordinationConflict, match="SCOPED_OPTIONS"),
    ):
        admit_reprocess([document.pk], user)
    probe.assert_not_called()
    assert not OcrDeliveryAttempt.objects.exists()


def test_scoped_uncertain_registration_retains_committed_identity(scoped_admission):
    _, document, user = scoped_admission
    register_application = CoordinationStore.register_application

    def committed_without_acknowledgement(store, *args, **kwargs):
        register_application(store, *args, **kwargs)
        raise RuntimeError("synthetic lost commit acknowledgement")

    before = vars(OcrConfig())
    with (
        patch.object(
            CoordinationStore,
            "register_application",
            committed_without_acknowledgement,
        ),
        patch("documents.ocr_reprocess_connector.fallback") as fallback,
        pytest.raises(RuntimeError, match="lost commit acknowledgement"),
    ):
        admit_reprocess([document.pk], user)
    application = OcrApplication.objects.get()
    assert application.state == "waiting"
    assert application.attempt.route_revision == "i7-reprocess-scoped-v2"
    assert application.evidence["options_scope"]["document_id"] == document.pk
    assert application.attempt.send_count == 0
    fallback.assert_not_called()
    assert vars(OcrConfig()) == before


@pytest.mark.parametrize("invalid", ["roots", "hashes", "missing_file", "bad_utf8"])
def test_scoped_admission_rejects_incomplete_runtime_evidence(
    scoped_admission,
    settings,
    invalid,
):
    _, document, user = scoped_admission
    if invalid == "roots":
        settings.OCR_I7_DOCUMENT_IDS = (document.pk, document.pk + 1)
    elif invalid == "hashes":
        settings.OCR_I7_SYNTHETIC_INPUT_SHA256S = {
            source_digest(document.source_path),
            "0" * 64,
        }
    elif invalid == "missing_file":
        settings.OCR_I7_SNAPSHOT_FILE.unlink()
    else:
        settings.OCR_I7_SNAPSHOT_FILE.write_bytes(b"\xff")
    with (
        patch("documents.ocr_reprocess_connector.ArtifactVolume.stage_input") as stage,
        pytest.raises(CoordinationConflict, match="SCOPED_OPTIONS"),
    ):
        admit_reprocess([document.pk], user)
    stage.assert_not_called()
    assert not OcrDeliveryAttempt.objects.exists()


def test_overlapping_unrelated_request_keeps_legacy_configuration(scoped_admission):
    _, document, user = scoped_admission
    before = vars(OcrConfig())
    with ThreadPoolExecutor(max_workers=1) as executor:

        def while_scoped_admission_is_in_progress(connector):
            assert (
                executor.submit(admit_reprocess, [document.pk + 100], user).result()
                == {}
            )
            assert vars(OcrConfig()) == before

        with patch(
            "documents.ocr_reprocess_connector.check_remote_available",
            side_effect=while_scoped_admission_is_in_progress,
        ):
            assert "ocr_application_id" in admit_reprocess([document.pk], user)
    assert OcrDeliveryAttempt.objects.count() == 1
    assert vars(OcrConfig()) == before
