import base64
import hashlib
import os
import subprocess
import sys
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.error import URLError
from uuid import uuid4

import pytest
from django.test import override_settings

from documents import tasks
from documents.ocr_application import stage_materialized_result
from documents.ocr_application_receipts import OcrApplicationStore
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_coordination_models import OcrIntake
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_event_connector import OcrConnectorHttpClient
from documents.ocr_intake import _intake
from documents.ocr_intake import allocate
from documents.ocr_intake import intake_task
from documents.ocr_intake import parser_for_intake
from documents.ocr_intake import register
from documents.ocr_reprocess_connector import OcrApplicationConnector
from documents.ocr_reprocess_connector import admit_reprocess
from documents.tests.test_ocr_canonical_application import application
from documents.tests.test_ocr_coordination import operation
from documents.tests.test_ocr_delivery import CATALOG
from documents.tests.test_ocr_intake import upload
from documents.tests.test_ocr_remote_reprocess import continuation
from documents.tests.test_ocr_reprocess_entry import admission

__all__ = ["admission", "application", "continuation", "operation", "upload"]

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "missing_pin",
        "bad_pin",
        "multiple_roots",
        "multiple_hashes",
        "missing_cohort",
        "no_g1",
        "no_connector",
        "bad_budget",
    ],
)
def test_scoped_options_startup_requires_complete_bounded_configuration(tmp_path, case):
    snapshot = tmp_path / "scoped-snapshot.json"
    snapshot.write_text("{}")
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PAPERLESS_OCR_") and key != "OCR_SERVICE_MICROSERVICE"
    }
    environment.update(
        {
            "OCR_SERVICE_MICROSERVICE": "false",
            "PAPERLESS_OCR_G1_ENABLED": "true",
            "PAPERLESS_OCR_G5_CONNECTOR_ENABLED": "true",
            "PAPERLESS_OCR_I7_SCOPED_OPTIONS_ENABLED": "true",
            "PAPERLESS_OCR_I7_SCOPED_SNAPSHOT_SHA256": hashlib.sha256(
                snapshot.read_bytes(),
            ).hexdigest(),
            "PAPERLESS_OCR_I7_DOCUMENT_IDS": "1",
            "PAPERLESS_OCR_I7_SYNTHETIC_INPUT_SHA256S": "a" * 64,
            "PAPERLESS_OCR_I7_SNAPSHOT_FILE": str(snapshot),
            "PAPERLESS_OCR_I7_ARTIFACT_ROOT": str(tmp_path),
            "PAPERLESS_OCR_I7_WAIT_SECONDS": "180",
            "PAPERLESS_OCR_I7_EXECUTION_DEADLINE_SECONDS": "120",
            "PAPERLESS_OCR_I7_MAXIMUM_TEXT_BYTES": "1024",
            "PAPERLESS_OCR_I7_MAXIMUM_PDF_BYTES": "1024",
            "PAPERLESS_OCR_I7_MAXIMUM_RESPONSE_BYTES": "131072",
        },
    )
    changes = {
        "missing_pin": ("PAPERLESS_OCR_I7_SCOPED_SNAPSHOT_SHA256", ""),
        "bad_pin": ("PAPERLESS_OCR_I7_SCOPED_SNAPSHOT_SHA256", "G" * 64),
        "multiple_roots": ("PAPERLESS_OCR_I7_DOCUMENT_IDS", "1,2"),
        "multiple_hashes": (
            "PAPERLESS_OCR_I7_SYNTHETIC_INPUT_SHA256S",
            "a" * 64 + "," + "b" * 64,
        ),
        "missing_cohort": ("PAPERLESS_OCR_I7_DOCUMENT_IDS", ""),
        "no_g1": ("PAPERLESS_OCR_G1_ENABLED", "false"),
        "no_connector": ("PAPERLESS_OCR_G5_CONNECTOR_ENABLED", "false"),
        "bad_budget": ("PAPERLESS_OCR_I7_WAIT_SECONDS", "0"),
    }
    if case != "valid":
        key, value = changes[case]
        environment[key] = value
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "from paperless import settings as s; print(s.OCR_I7_SCOPED_OPTIONS_ENABLED, s.OCR_I7_APPLICATION_ENABLED)",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if case == "valid":
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "True False"
    else:
        assert result.returncode != 0
        assert "I7" in result.stderr


@pytest.fixture(autouse=True)
def public_selection(settings):
    settings.OCR_SERVICE_MICROSERVICE = True
    settings.OCR_SERVICE_MICROSERVICE_CONFIGURED = True
    with (
        patch("documents.ocr_reprocess_connector.check_remote_available"),
        patch("documents.ocr_intake.check_remote_available"),
    ):
        yield


@pytest.mark.parametrize("value", [None, "false", "true", "invalid"])
def test_public_configuration_default_and_validation(value):
    environment = {
        key: item
        for key, item in os.environ.items()
        if not key.startswith("PAPERLESS_OCR_") and key != "OCR_SERVICE_MICROSERVICE"
    }
    if value is not None:
        environment["OCR_SERVICE_MICROSERVICE"] = value
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "from paperless import settings; print(settings.OCR_SERVICE_MICROSERVICE)",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if value in {"true", "invalid"}:
        assert result.returncode != 0
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "False"


@pytest.mark.parametrize(
    "profile",
    ["i7-synthetic", "general-pdf", "general-document", "general-multiformat"],
)
@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "invalid_document_id",
        "nonpositive_document_id",
        "invalid_i7_hash",
        "invalid_task_id",
        "invalid_i8_hash",
        "missing_i7_snapshot",
        "missing_i8_snapshot",
        "no_synthetic_enrollment",
        "no_g1",
        "no_connector",
        "bad_budget",
    ],
)
def test_synthetic_configuration_is_validated_only_when_used(tmp_path, profile, case):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text("{}")
    configuration = tmp_path / "paperless.conf"
    configuration.write_text("")
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PAPERLESS_OCR_") and key != "OCR_SERVICE_MICROSERVICE"
    }
    environment.update(
        {
            "PAPERLESS_CONFIGURATION_PATH": str(configuration),
            "OCR_SERVICE_MICROSERVICE": "true",
            "PAPERLESS_OCR_SERVICE_PROFILE": profile,
            "PAPERLESS_OCR_G1_ENABLED": "true",
            "PAPERLESS_OCR_G5_CONNECTOR_ENABLED": "true",
            "PAPERLESS_OCR_I7_DOCUMENT_IDS": "1",
            "PAPERLESS_OCR_I7_SYNTHETIC_INPUT_SHA256S": "a" * 64,
            "PAPERLESS_OCR_I8_TASK_IDS": "synthetic-task",
            "PAPERLESS_OCR_I8_SYNTHETIC_INPUT_SHA256S": "b" * 64,
            "PAPERLESS_OCR_I7_SNAPSHOT_FILE": str(snapshot),
            "PAPERLESS_OCR_I8_SNAPSHOT_FILE": str(snapshot),
            "PAPERLESS_OCR_I8_ENVIRONMENT": "configuration-test",
            "PAPERLESS_OCR_I7_ARTIFACT_ROOT": str(tmp_path),
            "PAPERLESS_OCR_I7_WAIT_SECONDS": "180",
            "PAPERLESS_OCR_I7_EXECUTION_DEADLINE_SECONDS": "120",
            "PAPERLESS_OCR_I7_MAXIMUM_TEXT_BYTES": "1024",
            "PAPERLESS_OCR_I7_MAXIMUM_PDF_BYTES": "1024",
            "PAPERLESS_OCR_I7_MAXIMUM_RESPONSE_BYTES": "131072",
        },
    )
    changes = {
        "invalid_document_id": ("PAPERLESS_OCR_I7_DOCUMENT_IDS", "not-an-id"),
        "nonpositive_document_id": ("PAPERLESS_OCR_I7_DOCUMENT_IDS", "-1"),
        "invalid_i7_hash": ("PAPERLESS_OCR_I7_SYNTHETIC_INPUT_SHA256S", "invalid"),
        "invalid_task_id": ("PAPERLESS_OCR_I8_TASK_IDS", "x" * 129),
        "invalid_i8_hash": ("PAPERLESS_OCR_I8_SYNTHETIC_INPUT_SHA256S", "G" * 64),
        "missing_i7_snapshot": (
            "PAPERLESS_OCR_I7_SNAPSHOT_FILE",
            str(tmp_path / "missing.json"),
        ),
        "missing_i8_snapshot": (
            "PAPERLESS_OCR_I8_SNAPSHOT_FILE",
            str(tmp_path / "missing.json"),
        ),
        "no_g1": ("PAPERLESS_OCR_G1_ENABLED", "false"),
        "no_connector": ("PAPERLESS_OCR_G5_CONNECTOR_ENABLED", "false"),
        "bad_budget": ("PAPERLESS_OCR_I7_WAIT_SECONDS", "0"),
    }
    if case == "no_synthetic_enrollment":
        for name in (
            "PAPERLESS_OCR_I7_DOCUMENT_IDS",
            "PAPERLESS_OCR_I7_SYNTHETIC_INPUT_SHA256S",
            "PAPERLESS_OCR_I8_TASK_IDS",
            "PAPERLESS_OCR_I8_SYNTHETIC_INPUT_SHA256S",
            "PAPERLESS_OCR_I7_SNAPSHOT_FILE",
            "PAPERLESS_OCR_I8_SNAPSHOT_FILE",
        ):
            environment.pop(name)
    elif case != "valid":
        key, value = changes[case]
        environment[key] = value
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "from paperless import settings as s; print(s.OCR_I7_APPLICATION_ENABLED, s.OCR_I8_INTAKE_ENABLED)",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    if case in {"no_g1", "no_connector", "bad_budget"} or (
        profile == "i7-synthetic" and case != "valid"
    ):
        assert result.returncode != 0
        assert any(code in result.stderr for code in ("I7", "I8", "ValueError"))
    else:
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "True True"


@pytest.mark.parametrize("cohort", ["i7", "i8", "both"])
def test_one_public_switch_derives_configured_cohort_gates(tmp_path, cohort):
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text("{}")
    environment = {
        key: item
        for key, item in os.environ.items()
        if not key.startswith("PAPERLESS_OCR_")
    }
    environment.update(
        {
            "OCR_SERVICE_MICROSERVICE": "true",
            "PAPERLESS_OCR_G1_ENABLED": "true",
            "PAPERLESS_OCR_G5_CONNECTOR_ENABLED": "true",
            "PAPERLESS_OCR_I7_APPLICATION_ENABLED": "false",
            "PAPERLESS_OCR_I8_INTAKE_ENABLED": "false",
            "PAPERLESS_OCR_I7_DOCUMENT_IDS": "1" if cohort != "i8" else "",
            "PAPERLESS_OCR_I8_TASK_IDS": "synthetic-task" if cohort != "i7" else "",
            "PAPERLESS_OCR_I7_SYNTHETIC_INPUT_SHA256S": "a" * 64,
            "PAPERLESS_OCR_I8_SYNTHETIC_INPUT_SHA256S": "a" * 64,
            "PAPERLESS_OCR_I7_SNAPSHOT_FILE": str(snapshot),
            "PAPERLESS_OCR_I8_SNAPSHOT_FILE": str(snapshot),
            "PAPERLESS_OCR_I8_ENVIRONMENT": "i9-synthetic",
            "PAPERLESS_OCR_I7_ARTIFACT_ROOT": str(tmp_path),
            "PAPERLESS_OCR_I7_WAIT_SECONDS": "180",
            "PAPERLESS_OCR_I7_EXECUTION_DEADLINE_SECONDS": "120",
            "PAPERLESS_OCR_I7_MAXIMUM_TEXT_BYTES": "1024",
            "PAPERLESS_OCR_I7_MAXIMUM_PDF_BYTES": "1024",
            "PAPERLESS_OCR_I7_MAXIMUM_RESPONSE_BYTES": "131072",
        },
    )
    script = "from paperless import settings as s; print(s.OCR_SERVICE_MICROSERVICE, s.OCR_I7_APPLICATION_ENABLED, s.OCR_I8_INTAKE_ENABLED)"
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"True {cohort != 'i8'} {cohort != 'i7'}"
    environment["PAPERLESS_OCR_G1_ENABLED"] = "false"
    rejected = subprocess.run(
        [sys.executable, "-B", "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert rejected.returncode != 0
    assert "G1" in rejected.stderr
    environment["PAPERLESS_OCR_G1_ENABLED"] = "true"
    environment["OCR_SERVICE_MICROSERVICE"] = "false"
    environment["PAPERLESS_OCR_I7_APPLICATION_ENABLED"] = "true"
    environment["PAPERLESS_OCR_I8_INTAKE_ENABLED"] = "true"
    result = subprocess.run(
        [sys.executable, "-B", "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "False False False"


@pytest.mark.parametrize(
    "kind",
    ["network", "timeout", "unavailable", "trust", "denied"],
)
def test_availability_probe_falls_back_only_for_pre_registration_availability(kind):
    import ssl

    from documents.ocr_backend import RemoteUnavailableBeforeAdmission

    client = object.__new__(OcrConnectorHttpClient)
    client.endpoint = "https://acl.invalid/api/ocr/g5"
    client.timeout = 2
    client.opener = Mock()
    errors = {
        "network": URLError(ConnectionRefusedError()),
        "timeout": TimeoutError(),
        "unavailable": HTTPError(client.endpoint, 503, "synthetic", {}, None),
        "trust": URLError(ssl.SSLCertVerificationError()),
        "denied": HTTPError(client.endpoint, 403, "synthetic", {}, None),
    }
    client.opener.open.side_effect = errors[kind]
    expected = (
        RemoteUnavailableBeforeAdmission
        if kind in {"network", "timeout", "unavailable"}
        else type(errors[kind])
    )
    with pytest.raises(expected):
        client.check_available()
    assert (
        client.opener.open.call_args.args[0].full_url
        == "https://acl.invalid/health/live"
    )


def test_public_false_prevents_new_reprocess_despite_historical_gate(admission):
    _, document, user = admission
    with override_settings(
        OCR_SERVICE_MICROSERVICE=False,
        OCR_SERVICE_MICROSERVICE_CONFIGURED=True,
    ):
        assert admit_reprocess([document.pk], user) == {}
    assert not OcrDeliveryAttempt.objects.exists()


def test_public_switch_cycle_retains_frozen_attempts_and_generation(admission):
    store, document, user = admission
    first = admit_reprocess([document.pk], user)["ocr_application_id"]
    with override_settings(OCR_SERVICE_MICROSERVICE=False):
        assert admit_reprocess([document.pk], user) == {}
    assert OcrApplication.objects.get(pk=first).state == "waiting"
    second = admit_reprocess([document.pk], user)["ocr_application_id"]
    assert first != second
    assert OcrApplication.objects.get(pk=first).state == "superseded"
    assert OcrApplication.objects.get(pk=second).generation == 2
    assert store.inspect(document.pk)["generation"] == 2
    assert OcrDeliveryAttempt.objects.count() == 2


def test_definitive_connector_rejection_preserves_post_reservation_fallback_gate(
    admission,
):
    _, document, user = admission
    request_id = admit_reprocess([document.pk], user)["ocr_application_id"]
    store = OcrApplicationStore(CATALOG)
    client = Mock()
    client.call.return_value = {"status": "rejected"}
    connector = OcrApplicationConnector(store, client, enabled=True)
    assert connector.dispatch(request_id) == "rejected"
    attempt = store.get(request_id)
    assert attempt.send_count == 1
    assert not attempt.ever_unknown and not attempt.ever_confirmed
    disposition = store.select_local(
        request_id,
        revision=attempt.revision,
        operation_id=uuid4(),
    )
    assert not disposition.selected
    assert disposition.reason == "PREVIOUSLY_RESERVED"
    assert OcrApplication.objects.get(pk=request_id).state == "waiting"


def test_public_false_cannot_bypass_g1_for_existing_attempt(continuation, application):
    document = continuation[0]
    _, app, _, _ = application
    with (
        override_settings(OCR_G1_ENABLED=False, OCR_SERVICE_MICROSERVICE=False),
        pytest.raises(CoordinationConflict, match="APPLICATION_DISABLED"),
    ):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    app.refresh_from_db()
    assert app.state == "ready"


def test_i8_availability_failure_cannot_override_concurrent_registration(upload):
    from documents.ocr_backend import RemoteUnavailableBeforeAdmission

    doc, metadata, _ = upload
    intake = allocate("task-one", doc, metadata)

    def racing_registration(*args):
        register(intake, doc.original_file.read_bytes())
        raise RemoteUnavailableBeforeAdmission

    with ExitStack() as stack:
        token = _intake.set((intake, stack))
        try:
            with (
                patch("documents.ocr_intake.is_supported_intake", return_value=True),
                patch(
                    "documents.ocr_intake.check_remote_available",
                    side_effect=racing_registration,
                ),
                pytest.raises(CoordinationConflict, match="LEGACY_SELECTION_CONFLICT"),
            ):
                parser_for_intake(
                    SimpleNamespace(working_copy=doc.original_file),
                    Mock(),
                    produce_archive=True,
                )
        finally:
            _intake.reset(token)
    intake.refresh_from_db()
    assert intake.state == "waiting" and intake.attempt_id is not None


def test_safe_availability_failure_releases_snapshot_without_remote_intent(
    admission,
    caplog,
):
    from documents.ocr_backend import RemoteUnavailableBeforeAdmission

    store, document, user = admission
    with patch(
        "documents.ocr_reprocess_connector.check_remote_available",
        side_effect=RemoteUnavailableBeforeAdmission,
    ):
        assert admit_reprocess([document.pk], user) == {}
    assert not OcrDeliveryAttempt.objects.exists()
    assert store.inspect(document.pk)["owner_token"] is None
    assert any(
        record.ocr["event"] == "ocr.fallback.activated" for record in caplog.records
    )


def test_trust_failure_does_not_activate_fallback(admission, caplog):
    import ssl

    _, document, user = admission
    with (
        patch(
            "documents.ocr_reprocess_connector.check_remote_available",
            side_effect=ssl.SSLCertVerificationError("synthetic trust failure"),
        ),
        pytest.raises(ssl.SSLCertVerificationError),
    ):
        admit_reprocess([document.pk], user)
    assert not OcrDeliveryAttempt.objects.exists()
    assert not any(
        getattr(record, "ocr", {}).get("event") == "ocr.fallback.activated"
        for record in caplog.records
    )


def test_existing_i7_result_applies_with_both_admission_switches_off(
    continuation,
    application,
    caplog,
):
    document, parser, _, _, _, _, _ = continuation
    _, app, _, result = application
    with override_settings(
        OCR_SERVICE_MICROSERVICE=False,
        OCR_SERVICE_MICROSERVICE_CONFIGURED=True,
        OCR_I7_APPLICATION_ENABLED=False,
    ):
        stage_materialized_result(
            app.pk,
            result,
            maximum_text_bytes=1024,
            maximum_pdf_bytes=1024,
        )
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    app.refresh_from_db()
    document.refresh_from_db()
    assert app.state == "applied"
    assert document.archive_path.read_bytes() == base64.b64decode(
        result["working_archive"],
    )
    parser.parse.assert_not_called()
    assert OcrApplication.objects.count() == 1
    events = [getattr(record, "ocr", {}) for record in caplog.records]
    assert sum(event.get("event") == "ocr.remote.completed" for event in events) == 1


def test_i8_public_false_preserves_existing_intake_identity(upload):
    doc, metadata, _ = upload
    first = allocate("task-one", doc, metadata)
    register(first, doc.original_file.read_bytes())
    with override_settings(
        OCR_SERVICE_MICROSERVICE=False,
        OCR_SERVICE_MICROSERVICE_CONFIGURED=True,
    ):
        assert allocate("task-one", doc, metadata).pk == first.pk
        assert allocate("task-two", doc, metadata) is None
    assert OcrIntake.objects.count() == OcrDeliveryAttempt.objects.count() == 1


def test_i8_safe_pre_registration_fallback_keeps_original_parser(upload, caplog):
    from documents.ocr_backend import RemoteUnavailableBeforeAdmission

    doc, metadata, _ = upload
    intake = allocate("task-one", doc, metadata)
    parser = Mock()
    consumer = SimpleNamespace(input_doc=doc, metadata=metadata)
    with ExitStack() as stack:
        token = _intake.set((intake, stack))
        try:
            with (
                patch("documents.ocr_intake.is_supported_intake", return_value=True),
                patch(
                    "documents.ocr_intake.check_remote_available",
                    side_effect=RemoteUnavailableBeforeAdmission,
                ),
            ):
                assert (
                    parser_for_intake(consumer, parser, produce_archive=True) is parser
                )
        finally:
            _intake.reset(token)
    intake.refresh_from_db()
    assert intake.state == "excluded"
    assert intake.attempt_id is None
    assert not OcrDeliveryAttempt.objects.exists()
    assert any(
        record.ocr["event"] == "ocr.fallback.activated" for record in caplog.records
    )


def test_pending_intake_never_runs_legacy_after_switch_off(upload, caplog):
    doc, metadata, _ = upload
    intake = allocate("task-one", doc, metadata)
    intake.state = "recovery_required"
    intake.save(update_fields=["state"])
    original = Mock()
    with (
        override_settings(
            OCR_SERVICE_MICROSERVICE=False,
            OCR_SERVICE_MICROSERVICE_CONFIGURED=True,
        ),
        pytest.raises(CoordinationConflict, match="RECOVERY_REQUIRED"),
    ):
        intake_task(original)(
            SimpleNamespace(request=SimpleNamespace(id="task-one")),
            doc,
            metadata,
        )
    original.assert_not_called()
    intake.refresh_from_db()
    assert intake.state == "recovery_required"


@pytest.mark.parametrize("failure", ["timeout", "rejected"])
def test_admitted_reprocess_failure_never_invokes_legacy(
    continuation,
    application,
    failure,
    caplog,
):
    document, parser, _, _, _, _, _ = continuation
    _, app, _, _ = application
    OcrApplication.objects.filter(pk=app.pk).update(state="waiting")
    with (
        patch(
            "documents.ocr_reprocess_connector.complete_connector",
            side_effect=CoordinationConflict(f"I9_{failure.upper()}"),
        ),
        pytest.raises(CoordinationConflict),
    ):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    parser.parse.assert_not_called()
    assert OcrApplication.objects.filter(pk=app.pk).exists()
    events = [getattr(record, "ocr", {}).get("event") for record in caplog.records]
    assert "ocr.fallback.blocked" in events
    assert "ocr.recovery.pending" in events


@pytest.mark.parametrize("worker_seconds,expected", [(1800, 180), (60, 60)])
def test_intake_observer_uses_the_shorter_existing_wait_or_worker_budget(
    worker_seconds,
    expected,
):
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PAPERLESS_OCR_") and key != "OCR_SERVICE_MICROSERVICE"
    }
    environment.update(
        {
            "OCR_SERVICE_MICROSERVICE": "false",
            "PAPERLESS_OCR_G1_ENABLED": "true",
            "PAPERLESS_OCR_I8_ENVIRONMENT": "observer-timing-tests",
            "PAPERLESS_OCR_I7_WAIT_SECONDS": "180",
            "PAPERLESS_WORKER_TIMEOUT": str(worker_seconds),
        },
    )
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "from paperless import settings as s; print(s.CELERY_BEAT_SCHEDULE['ocr-intake-interruption-observation']['schedule'])",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert int(result.stdout.strip()) == expected


def test_observer_preserves_the_worker_budget_when_unused_wait_is_not_configured():
    environment = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PAPERLESS_OCR_") and key != "OCR_SERVICE_MICROSERVICE"
    }
    environment.update(
        {
            "OCR_SERVICE_MICROSERVICE": "false",
            "PAPERLESS_OCR_G1_ENABLED": "true",
            "PAPERLESS_OCR_I8_ENVIRONMENT": "observer-timing-tests",
            "PAPERLESS_WORKER_TIMEOUT": "1800",
        },
    )
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "from paperless import settings as s; print(s.CELERY_BEAT_SCHEDULE['ocr-intake-interruption-observation']['schedule'])",
        ],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert int(result.stdout.strip()) == 1800
