import io
import json
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from documents import tasks
from documents.models import Document
from documents.ocr_application_waiters import proven_stopped
from documents.ocr_artifact_journal import JournalGuard
from documents.ocr_artifacts import ArtifactVolume
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import process_identity
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_coordination_models import OcrMutation
from documents.tests.test_ocr_canonical_application import application
from documents.tests.test_ocr_canonical_application import scoped_application
from documents.tests.test_ocr_remote_reprocess import continuation

__all__ = ["application", "continuation", "scoped_application"]

pytestmark = pytest.mark.django_db(transaction=True)


def test_scoped_continuation_survives_public_and_consent_disable(
    continuation,
    scoped_application,
    settings,
):
    document = continuation[0]
    app = scoped_application[1]
    request_body = app.attempt.request_body
    receipt_id = app.receipt_id
    settings.OCR_SERVICE_MICROSERVICE_CONFIGURED = True
    settings.OCR_SERVICE_MICROSERVICE = False
    settings.OCR_I7_APPLICATION_ENABLED = False
    settings.OCR_I7_SCOPED_OPTIONS_ENABLED = False
    settings.OCR_I7_DOCUMENT_IDS = ()
    settings.OCR_I7_SYNTHETIC_INPUT_SHA256S = set()
    settings.OCR_I7_SNAPSHOT_FILE = None
    settings.OCR_I7_SCOPED_SNAPSHOT_SHA256 = ""
    tasks.update_document_content_maybe_archive_file(
        document.pk,
        ocr_application_id=str(app.pk),
    )
    app.refresh_from_db()
    assert app.state == "applied"
    assert app.receipt_id == receipt_id
    assert app.attempt.request_body == request_body
    assert app.attempt.send_count == 0
    assert app.generation == 1


@pytest.mark.parametrize(
    "corruption",
    [
        "missing_boot",
        "bad_boot",
        "missing_start",
        "bad_start",
        "zero_pid",
        "negative_pid",
        "boolean_pid",
    ],
)
def test_corrupt_process_identity_never_proves_a_live_owner_stopped(corruption):
    process = process_identity()
    if corruption == "missing_boot":
        process.pop("boot_id")
    elif corruption == "bad_boot":
        process["boot_id"] = "unverifiable-boot"
    elif corruption == "missing_start":
        process.pop("start")
    elif corruption == "bad_start":
        process["start"] = "unverifiable-start"
    else:
        process["pid"] = {"zero_pid": 0, "negative_pid": -1, "boolean_pid": False}[
            corruption
        ]
    assert not proven_stopped(process)


@pytest.mark.parametrize("namespace_changed", [False, True])
def test_prior_boot_on_the_same_host_proves_owner_stopped(namespace_changed):
    from uuid import uuid4

    process = process_identity()
    process["boot_id"] = str(uuid4())
    if namespace_changed:
        process["pid_namespace"] = "pid:[prior-boot]"
    assert proven_stopped(process)


@pytest.mark.parametrize("different_boot", [False, True])
def test_foreign_host_never_proves_owner_stopped(different_boot):
    from uuid import uuid4

    process = process_identity()
    process["host"] += "-another-host"
    if different_boot:
        process["boot_id"] = str(uuid4())
    assert not proven_stopped(process)


def test_same_boot_foreign_namespace_cannot_prove_owner_stopped():
    process = process_identity()
    process["pid_namespace"] = "pid:[another-namespace]"
    assert not proven_stopped(process)


def test_applied_rejects_an_uncheckpointed_completion_flag(application):
    store, app, _, _ = application
    token = store.claim(app.pk)
    with pytest.raises(CoordinationConflict, match="COMPLETION_EVIDENCE"):
        store.applied(app.pk, token, {"continuation_finished": True})
    assert OcrApplication.objects.get(pk=app.pk).state == "applying"


def test_receipt_does_not_authorize_cleanup_while_application_is_outstanding(
    continuation,
    application,
    tmp_path,
):
    document = continuation[0]
    app = application[1]
    volume = ArtifactVolume(tmp_path)
    volume.stage_input(
        str(app.pk),
        b"%PDF-synthetic held input",
        holder_id="acl-obligation",
    )
    assert JournalGuard().state(str(app.pk)) == "in_flight"
    with pytest.raises(CommandError, match="OBLIGATION_RETAINED"):
        call_command(
            "ocr_reconcile",
            "release",
            str(app.pk),
            "acl-obligation",
            root=str(tmp_path),
        )
    assert not volume.inspect(str(app.pk))["holds"]["acl-obligation"]["released"]
    tasks.update_document_content_maybe_archive_file(
        document.pk,
        ocr_application_id=str(app.pk),
    )
    assert JournalGuard().state(str(app.pk)) == "terminal"
    call_command(
        "ocr_reconcile",
        "release",
        str(app.pk),
        "acl-obligation",
        root=str(tmp_path),
        stdout=io.StringIO(),
    )
    assert volume.inspect(str(app.pk))["holds"]["acl-obligation"]["released"]


def test_reconcile_can_inspect_freeze_and_hold_without_releasing_ownership(
    continuation,
    application,
):
    document = continuation[0]
    store, app, user, _ = application
    output = io.StringIO()
    call_command(
        "ocr_reconcile",
        "application-inspect",
        str(document.pk),
        stdout=output,
    )
    assert json.loads(output.getvalue())["applications"][0]["request_id"] == str(app.pk)
    call_command(
        "ocr_reconcile",
        "application-freeze",
        str(document.pk),
        stdout=io.StringIO(),
    )
    intent = json.loads(app.attempt.request_body)
    intent["context"].update(
        event_id=str(uuid4()),
        request_id=str(uuid4()),
        attempt_generation=2,
    )
    with pytest.raises(CoordinationConflict, match="ADMISSION_FROZEN"):
        store.register_application(
            intent,
            user_id=user.pk,
            origin_reference=uuid4(),
            route_revision="i7-reprocess-v2",
        )
    token = store.claim(app.pk)
    call_command("ocr_reconcile", "application-hold", str(token), stdout=io.StringIO())
    assert store.inspect(document.pk)["owner_token"] == str(token)
    assert OcrApplication.objects.get(pk=app.pk).state == "recovery_required"


def test_interruption_after_original_cleanup_retains_durable_completion_checkpoint(
    continuation,
    application,
    monkeypatch,
):
    document = continuation[0]
    store, app, _, _ = application

    def unavailable_commit(*args, **kwargs):
        raise RuntimeError("synthetic loss before Applied")

    monkeypatch.setattr(type(store), "applied", unavailable_commit)
    with pytest.raises(RuntimeError, match="synthetic loss before Applied"):
        tasks.update_document_content_maybe_archive_file(
            document.pk,
            ocr_application_id=str(app.pk),
        )
    app.refresh_from_db()
    mutation = OcrMutation.objects.get(pk=app.mutation_id)
    assert app.state == "recovery_required"
    assert mutation.evidence["application_phase"] == "continuation_complete"
    assert mutation.evidence["continuation_evidence"]["parser_cleanup_finished"] is True
    assert (
        mutation.evidence["continuation_evidence"]["archive_digest"]
        == Document.objects.get(pk=document.pk).archive_checksum
    )


@pytest.fixture
def completed_owner(continuation, application, monkeypatch):
    document = continuation[0]
    store, app, user, _ = application

    def interrupted(*args, **kwargs):
        raise RuntimeError("synthetic interruption before Applied")

    with monkeypatch.context() as changed:
        changed.setattr(type(store), "applied", interrupted)
        with pytest.raises(RuntimeError):
            tasks.update_document_content_maybe_archive_file(
                document.pk,
                ocr_application_id=str(app.pk),
            )
    app.refresh_from_db()
    document.refresh_from_db()
    return store, app, user, document


def resolve(app, user, disposition="confirm_complete"):
    output = io.StringIO()
    call_command(
        "ocr_reconcile",
        "application-resolve",
        str(app.pk),
        expected_owner=app.mutation_id,
        disposition=disposition,
        operator_user=user.pk,
        reference="I7-fixture-incident",
        stdout=output,
    )
    return json.loads(output.getvalue())


def test_operator_confirms_stopped_completed_owner_without_repeating_effects(
    completed_owner,
    monkeypatch,
):
    store, app, user, document = completed_owner
    with pytest.raises(CommandError, match="STOPPED_OWNER"):
        resolve(app, user)
    monkeypatch.setattr(
        "documents.ocr_application_recovery.proven_stopped",
        lambda process: True,
    )
    assert resolve(app, user)["state"] == "applied"
    assert store.inspect(document.pk)["generation"] == app.generation + 1
    assert store.inspect(document.pk)["owner_token"] is None
    assert store.inspect(document.pk)["admission_frozen"]
    app.refresh_from_db()
    assert app.evidence["completion"]["parser_cleanup_finished"]
    assert app.evidence["recovery"]["operator_user_id"] == user.pk
    with pytest.raises(CommandError):
        resolve(app, user)
    call_command(
        "ocr_reconcile",
        "application-unfreeze",
        str(document.pk),
        operator_user=user.pk,
        reference="I7-fixture-resume",
        stdout=io.StringIO(),
    )
    assert not store.inspect(document.pk)["admission_frozen"]
    assert OcrMutation.objects.filter(
        kind="admission-resume",
        state="complete",
    ).exists()


@pytest.mark.parametrize(
    "fault",
    ["archive", "thumbnail", "receipt", "revoked", "namespace", "old_protocol"],
)
def test_operator_cannot_release_unverifiable_completion(
    completed_owner,
    monkeypatch,
    fault,
):
    from documents.ocr_delivery_models import OcrDeliveryReceipt

    store, app, user, document = completed_owner
    monkeypatch.setattr(
        "documents.ocr_application_recovery.proven_stopped",
        lambda process: fault != "namespace",
    )
    if fault == "archive":
        document.archive_path.write_bytes(b"corrupt")
    elif fault == "thumbnail":
        document.thumbnail_path.write_bytes(b"corrupt")
    elif fault == "receipt":
        OcrDeliveryReceipt.objects.filter(pk=app.receipt_id).update(body="corrupt")
    elif fault == "revoked":
        user.user_permissions.clear()
    elif fault == "old_protocol":
        mutation = OcrMutation.objects.get(pk=app.mutation_id)
        mutation.evidence.pop("application_protocol")
        mutation.save(update_fields=["evidence"])
    with pytest.raises(CommandError):
        resolve(app, user)
    assert store.inspect(document.pk)["owner_token"] == str(app.mutation_id)
    assert OcrApplication.objects.get(pk=app.pk).state == "recovery_required"


@pytest.mark.parametrize("effects_started", [False, True])
def test_no_effects_disposition_requires_a_durable_prewrite_boundary(
    application,
    continuation,
    monkeypatch,
    effects_started,
):
    store, app, user, _ = application
    token = store.claim(app.pk)
    app.refresh_from_db()
    if effects_started:
        store.application_checkpoint(app.pk, token, "effects_started")
    store.interrupted(token, reason="fixture process interrupted")
    monkeypatch.setattr(
        "documents.ocr_application_recovery.proven_stopped",
        lambda process: True,
    )
    if effects_started:
        with pytest.raises(CommandError, match="PARTIAL_EFFECTS_REMAIN_HELD"):
            resolve(app, user, "abandon_before_effects")
        assert store.inspect(app.target_id)["owner_token"] == str(token)
    else:
        assert resolve(app, user, "abandon_before_effects")["state"] == "superseded"
        assert store.inspect(app.target_id)["generation"] == 2
        assert Document.objects.get(pk=app.target_id).content == "old content"
