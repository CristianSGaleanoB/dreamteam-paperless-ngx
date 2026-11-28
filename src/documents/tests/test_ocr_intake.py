import hashlib
import json
import subprocess
import sys
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User
from django.db import transaction
from django.test import override_settings

from documents.data_models import DocumentSource
from documents.models import Document
from documents.ocr_artifact_journal import JournalGuard
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination import mutation_scope
from documents.ocr_coordination_models import OcrIntake
from documents.ocr_coordination_models import OcrMutation
from documents.ocr_delivery import DeliveryConflict
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_intake import COMPLETION_PROTOCOL
from documents.ocr_intake import G4Connector
from documents.ocr_intake import G4ReceiptStore
from documents.ocr_intake import _intake
from documents.ocr_intake import allocate
from documents.ocr_intake import bind
from documents.ocr_intake import creation_transaction
from documents.ocr_intake import intake_task
from documents.ocr_intake import parser_for_intake
from documents.ocr_intake import register
from documents.ocr_intake_recovery import reconcile_intake
from documents.ocr_writer_hooks import consumer_writer
from documents.tests.test_ocr_delivery import CATALOG
from documents.tests.test_ocr_event_connector import candidate
from documents.tests.utils import paperless_environment

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(params=[DocumentSource.ApiUpload, DocumentSource.WebUI])
def upload(tmp_path, request):
    with paperless_environment():
        path = tmp_path / "synthetic.pdf"
        path.write_bytes(b"%PDF-synthetic-i8-input")
        root = tmp_path / "artifacts"
        root.mkdir()
        snapshot = tmp_path / "snapshot.json"
        snapshot.write_text("{}")
        user = User.objects.create_user(username="i8-uploader")
        user.user_permissions.add(Permission.objects.get(codename="add_document"))
        doc = SimpleNamespace(
            source=request.param,
            original_file=path,
            root_document_id=None,
            mailrule_id=None,
        )
        metadata = SimpleNamespace(owner_id=user.pk)
        with override_settings(
            OCR_I8_INTAKE_ENABLED=True,
            OCR_G1_ENABLED=True,
            OCR_I8_TASK_IDS={"task-one", "task-two"},
            OCR_I8_ENVIRONMENT="i8-tests",
            OCR_I8_SYNTHETIC_INPUT_SHA256S={
                hashlib.sha256(path.read_bytes()).hexdigest(),
            },
            OCR_I8_SNAPSHOT_FILE=snapshot,
            OCR_I7_ARTIFACT_ROOT=root,
            OCR_I7_EXECUTION_DEADLINE_SECONDS=120,
            OCR_I7_WAIT_SECONDS=180,
        ):
            yield doc, metadata, user


def test_provisional_receipt_is_stable_without_document_reservation(upload):
    doc, metadata, _ = upload
    first = allocate("task-one", doc, metadata)
    second = allocate("task-one", doc, metadata)
    assert first.pk == second.pk
    assert first.request_id == second.request_id
    assert first.channel == (
        "web_ui" if doc.source == DocumentSource.WebUI else "api_upload"
    )
    assert Document.objects.count() == OcrDeliveryAttempt.objects.count() == 0
    other = allocate("task-two", doc, metadata)
    assert first.pk != other.pk


@pytest.mark.parametrize("restart", [False, True])
def test_proven_prepublication_rejection_closes_intake_without_waiting_or_recovery(
    upload,
    monkeypatch,
    restart,
):
    from documents import ocr_intake
    from documents import ocr_intake_pending
    from documents.ocr_intake_recovery import schedule_recoveries

    doc, metadata, _ = upload
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
    )
    client = Mock()
    client.call.return_value = {"status": "rejected", "safe_code": "INPUT_CONTENT"}
    transport = G4Connector(
        G4ReceiptStore(CATALOG),
        client,
        enabled=True,
        maximum_sends=1,
    )
    if restart:
        assert transport.dispatch(intake.request_id) == "rejected"
        transport = G4Connector(
            G4ReceiptStore(CATALOG),
            client,
            enabled=True,
            maximum_sends=1,
        )
    monkeypatch.setattr(ocr_intake, "connector", lambda: transport)
    monkeypatch.setattr(
        ocr_intake.time,
        "sleep",
        Mock(side_effect=AssertionError("must not wait")),
    )
    for _ in range(2):
        with pytest.raises(
            CoordinationConflict,
            match="OCR_PUBLICATION_REJECTED:INPUT_CONTENT",
        ):
            ocr_intake.materialize(intake)
    intake.refresh_from_db()
    assert intake.state == "quarantined"
    assert intake.evidence["publication_failure"]["safe_code"] == "INPUT_CONTENT"
    assert intake.evidence.get("remote_failure") is None
    assert intake.evidence["automatic_recovery_hold"] == "publication_rejected"
    assert intake.mutation_id is intake.canonical_pk is None
    assert ocr_intake_pending.recovery_disposition(intake) == "publication_rejected"
    sender = Mock()
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        sender,
    )
    assert schedule_recoveries() == 0
    sender.assert_not_called()
    assert client.call.call_count == 1
    assert OcrDeliveryReceipt.objects.count() == Document.objects.count() == 0

    @intake_task
    def repeated_task(*args):
        pytest.fail("rejected intake must not repeat the consumer")

    with pytest.raises(
        CoordinationConflict,
        match="OCR_PUBLICATION_REJECTED:INPUT_CONTENT",
    ):
        repeated_task(
            SimpleNamespace(request=SimpleNamespace(id="task-one")),
            doc,
            metadata,
        )
    assert client.call.call_count == 1


def test_prior_unknown_then_rejected_intake_keeps_pending_recovery(upload, monkeypatch):
    from documents import ocr_intake

    doc, metadata, _ = upload
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
    )
    client = Mock()
    client.call.side_effect = TimeoutError
    transport = G4Connector(G4ReceiptStore(CATALOG), client, enabled=True)
    assert transport.dispatch(intake.request_id) == "unknown"
    client.call.side_effect = None
    client.call.return_value = {"status": "rejected", "safe_code": "INPUT_CONTENT"}
    transport.receive = Mock(return_value="none")
    monkeypatch.setattr(ocr_intake, "connector", lambda: transport)
    assert ocr_intake.materialize(intake, wait_for_result=False) is None
    intake.refresh_from_db()
    assert intake.state == "waiting"
    assert "publication_failure" not in intake.evidence
    assert intake.attempt.ever_unknown
    transport.receive.assert_called_once_with(intake.request_id)


@pytest.mark.parametrize("seconds", [15, 120])
def test_configured_execution_budget_is_saved_once_and_not_rewritten_on_retry(
    upload,
    settings,
    seconds,
):
    doc, metadata, _ = upload
    settings.OCR_I7_EXECUTION_DEADLINE_SECONDS = seconds
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
    )
    saved = intake.attempt.request_body
    assert json.loads(saved)["deadline_seconds"] == seconds
    settings.OCR_I7_EXECUTION_DEADLINE_SECONDS = 120 if seconds == 15 else 15
    repeated = register(intake, doc.original_file.read_bytes())
    assert repeated.attempt.request_body == saved
    assert repeated.generation == intake.generation
    assert OcrDeliveryAttempt.objects.count() == 1


@pytest.mark.parametrize("retryable", [False, True])
def test_committed_remote_failure_is_retained_before_canonical_work_without_materialization_http_error(
    upload,
    monkeypatch,
    retryable,
):
    from documents import ocr_intake
    from documents.ocr_intake_continuation import recovery_disposition
    from documents.ocr_intake_recovery import schedule_recoveries

    doc, metadata, _ = upload
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
    )
    intent = json.loads(intake.attempt.request_body)
    outcome = {
        "event_id": str(uuid4()),
        "event_type": "OcrFailed",
        "options_digest": "a" * 64,
        "payload": {
            "category": "processing_failed" if retryable else "deadline_exceeded",
            "safe_code": "OCR_ENGINE_UNAVAILABLE"
            if retryable
            else "OCR_DEADLINE_EXCEEDED",
            "retryable": retryable,
        },
    }
    raw = json.dumps(outcome)
    delivery = candidate() | {
        "body": raw,
        "body_digest": hashlib.sha256(raw.encode()).hexdigest(),
        "event_id": outcome["event_id"],
    }
    receipt = G4ReceiptStore(CATALOG).commit_candidate(intake.attempt, delivery)
    failure = {
        "request_id": str(intake.request_id),
        "generation": intake.generation,
        "receipt_id": receipt.pk,
        "receipt_digest": receipt.body_digest,
        "input_digest": intake.input_sha256,
        "options_digest": outcome["options_digest"],
        **outcome["payload"],
    }
    client = Mock()
    client.call.return_value = {"status": "failed", "failure": failure}
    transport = G4Connector(G4ReceiptStore(CATALOG), client, enabled=True)
    transport.dispatch = Mock(return_value="confirmed")
    monkeypatch.setattr(ocr_intake, "connector", lambda: transport)
    intake.evidence["receipt_confirmation"] = {
        "receipt_id": receipt.pk,
        "body_digest": receipt.body_digest,
    }
    intake.save(update_fields=["evidence"])
    with pytest.raises(CoordinationConflict, match=outcome["payload"]["safe_code"]):
        ocr_intake.materialize(intake)
    intake.refresh_from_db()
    assert intake.state == "recovery_required"
    assert intake.evidence["remote_failure"] == failure
    assert recovery_disposition(intake) == "remote_failed"
    sender = Mock()
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.recover_intake.apply_async",
        sender,
    )
    assert schedule_recoveries() == 0
    sender.assert_not_called()
    assert intake.mutation_id is None and intake.canonical_pk is None
    assert Document.objects.count() == OcrMutation.objects.count() == 0
    assert OcrDeliveryReceipt.objects.get(pk=receipt.pk).body == raw
    assert json.loads(intake.attempt.request_body) == intent
    client.call.assert_called_once()


@pytest.mark.parametrize("change", ["bytes", "owner", "path", "channel"])
def test_reused_ingress_with_changed_binding_is_rejected(upload, change):
    doc, metadata, _ = upload
    allocate("task-one", doc, metadata)
    if change == "bytes":
        doc.original_file.write_bytes(b"changed")
    elif change == "owner":
        metadata.owner_id += 10
    elif change == "channel":
        doc.source = (
            DocumentSource.ApiUpload
            if doc.source == DocumentSource.WebUI
            else DocumentSource.WebUI
        )
    else:
        other = doc.original_file.with_name("other.pdf")
        other.write_bytes(doc.original_file.read_bytes())
        doc.original_file = other
    with pytest.raises(CoordinationConflict, match="I8_INGRESS_CONFLICT"):
        allocate("task-one", doc, metadata)


@pytest.mark.parametrize(
    "source",
    [DocumentSource.ConsumeFolder, DocumentSource.MailFetch],
)
def test_unapproved_channels_remain_legacy(upload, source):
    doc, metadata, _ = upload
    doc.source = source
    assert allocate("task-one", doc, metadata) is None
    assert OcrIntake.objects.count() == 0


@pytest.mark.parametrize("change", ["version", "mail", "task", "disabled", "digest"])
def test_excluded_uploads_do_not_allocate_or_dispatch(upload, change):
    doc, metadata, _ = upload
    if change == "version":
        doc.root_document_id = 10
    elif change == "mail":
        doc.mailrule_id = 10
    elif change == "digest":
        doc.original_file.write_bytes(b"not allowlisted")
    with override_settings(OCR_I8_INTAKE_ENABLED=change != "disabled"):
        assert (
            allocate("other" if change == "task" else "task-one", doc, metadata) is None
        )
    assert OcrIntake.objects.count() == 0


def test_upload_permission_is_current_and_no_new_document_is_created(upload):
    doc, metadata, user = upload
    user.user_permissions.clear()
    with pytest.raises(CoordinationConflict, match="I8_UPLOAD_AUTHORIZATION"):
        allocate("task-one", doc, metadata)
    assert OcrIntake.objects.count() == Document.objects.count() == 0


def test_intent_is_durable_once_and_bound_to_provisional_receipt(upload):
    doc, metadata, _ = upload
    intake = allocate("task-one", doc, metadata)
    intake = register(intake, doc.original_file.read_bytes())
    again = register(intake, doc.original_file.read_bytes())
    assert intake.attempt_id == again.attempt_id == intake.request_id
    assert OcrDeliveryAttempt.objects.count() == 1
    store = G4ReceiptStore(CATALOG)
    store._check_intent(intake.attempt)
    assert intake.attempt.request_body.find(f"intake:{intake.pk}") > 0
    assert intake.attempt.send_count == 0


def test_committed_receipt_duplicate_is_idempotent_and_conflict_is_held(upload):
    doc, metadata, _ = upload
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
    )
    store = G4ReceiptStore(CATALOG)
    value = candidate()
    receipt = store.commit_candidate(intake.attempt, value)
    assert store.commit_candidate(intake.attempt, value).pk == receipt.pk
    value["body"] = "{}"
    value["body_digest"] = hashlib.sha256(b"{}").hexdigest()
    with pytest.raises(DeliveryConflict):
        store.commit_candidate(intake.attempt, value)
    intake.refresh_from_db()
    assert intake.state == "quarantined"
    assert OcrDeliveryReceipt.objects.count() == 1


def test_ingest_artifacts_remain_held_after_receipt_until_complete_application(upload):
    doc, metadata, _ = upload
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
    )
    store = G4ReceiptStore(CATALOG)
    store.commit_candidate(intake.attempt, candidate())
    assert JournalGuard().state(intake.request_id) == "in_flight"


@pytest.mark.parametrize("rollback", [False, True])
def test_canonical_creation_and_binding_share_original_transaction(upload, rollback):
    doc, metadata, _ = upload
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
    )
    token = uuid4()
    OcrMutation.objects.create(
        token=token,
        roots=[],
        generations={},
        kind="legacy-intake",
    )
    intake.mutation_id = token
    intake.state = "applying"
    intake.save(update_fields=["mutation", "state"])
    with ExitStack() as stack:
        context = _intake.set((intake, stack))
        try:
            with mutation_scope([], kind="remote-intake", token=token):
                try:
                    with transaction.atomic(), creation_transaction():
                        created = Document.objects.create(
                            title="I8 root",
                            checksum="i8-root",
                        )
                        bind(created)
                        assert (
                            OcrIntake.objects.get(pk=intake.pk).canonical_pk
                            == created.pk
                        )
                        assert CoordinationStore().inspect(created.pk)[
                            "owner_token"
                        ] == str(token)
                        if rollback:
                            raise ValueError("synthetic rollback")
                except ValueError:
                    pass
        finally:
            _intake.reset(context)
    intake.refresh_from_db()
    assert (intake.canonical_pk is None) == rollback
    assert Document.objects.count() == (0 if rollback else 1)


def test_applied_redelivery_returns_bound_document_without_running_task(upload):
    doc, metadata, user = upload
    intake = allocate("task-one", doc, metadata)
    with override_settings(OCR_G1_ENABLED=False):
        document = Document.objects.create(checksum="redelivery", owner=user)
    intake.canonical_pk = document.pk
    intake.state = "applied"
    intake.save(update_fields=["canonical_pk", "state"])
    doc.original_file.unlink()

    @intake_task
    def task(*args):
        pytest.fail("original task repeated after Applied")

    assert task(
        SimpleNamespace(request=SimpleNamespace(id="task-one")),
        doc,
        metadata,
    ) == {"document_id": document.pk}


def test_uncertain_application_redelivery_is_held_without_task_replay(upload):
    doc, metadata, _ = upload
    intake = allocate("task-one", doc, metadata)
    intake.state = "recovery_required"
    intake.save(update_fields=["state"])

    @intake_task
    def task(*args):
        pytest.fail("uncertain task replayed")

    with pytest.raises(CoordinationConflict, match="I8_RECOVERY_REQUIRED"):
        task(SimpleNamespace(request=SimpleNamespace(id="task-one")), doc, metadata)


@pytest.mark.parametrize("change", ["disabled", "cohort"])
def test_admission_rollback_does_not_replay_an_existing_uncertain_intake(
    upload,
    change,
):
    doc, metadata, _ = upload
    intake = allocate("task-one", doc, metadata)
    intake.state = "recovery_required"
    intake.save(update_fields=["state"])

    @intake_task
    def task(*args):
        pytest.fail("rollback replayed an uncertain admitted operation")

    with override_settings(
        OCR_I8_INTAKE_ENABLED=change != "disabled",
        OCR_I8_TASK_IDS=set(),
    ):
        with pytest.raises(CoordinationConflict, match="I8_RECOVERY_REQUIRED"):
            task(SimpleNamespace(request=SimpleNamespace(id="task-one")), doc, metadata)


def test_register_rejects_changed_bytes_before_artifact_or_request_admission(upload):
    doc, metadata, _ = upload
    intake = allocate("task-one", doc, metadata)
    with pytest.raises(CoordinationConflict, match="I8_INPUT_CHANGED"):
        register(intake, b"changed bytes")
    assert OcrDeliveryAttempt.objects.count() == 0


def test_unbound_interrupted_effects_cannot_be_repaired_by_repeating_creation(upload):
    doc, metadata, user = upload
    intake = allocate("task-one", doc, metadata)
    with pytest.raises(CoordinationConflict, match="I8_UNBOUND_EFFECTS_REMAIN_HELD"):
        reconcile_intake(
            intake.pk,
            uuid4(),
            operator_user_id=user.pk,
            reference="i8-unit-evidence",
        )


@pytest.mark.parametrize(
    "proof",
    ["live_owner", "protocol", "continuation_complete", "parser_cleanup_finished"],
)
def test_unproven_application_cannot_be_reconciled_even_with_a_completion_marker(
    upload,
    monkeypatch,
    proof,
):
    from documents.ocr_coordination import process_identity

    doc, metadata, user = upload
    user.user_permissions.add(Permission.objects.get(codename="change_document"))
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
    )
    token = uuid4()
    process = process_identity()
    if proof != "live_owner":
        child = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "import django;django.setup();import json;from documents.ocr_coordination import process_identity;print(json.dumps(process_identity()))",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        process = json.loads(child.stdout)
    OcrMutation.objects.create(
        token=token,
        roots=[],
        generations={},
        kind="legacy-intake",
        evidence={"process": process},
    )
    intake.mutation_id = token
    intake.state = "applying"
    intake.save(update_fields=["mutation", "state"])
    with ExitStack() as stack:
        context = _intake.set((intake, stack))
        try:
            with mutation_scope([], kind="remote-intake", token=token):
                with transaction.atomic(), creation_transaction():
                    created = Document.objects.create(
                        checksum="live-owner",
                        mime_type="application/pdf",
                        owner=user,
                    )
                    bind(created)
        finally:
            _intake.reset(context)
    intake.refresh_from_db()
    intake.evidence = {
        **intake.evidence,
        "completion": {
            "process": process,
            "canonical_pk": created.pk,
            "continuation_complete": True,
            "protocol": COMPLETION_PROTOCOL,
            "parser_cleanup_finished": True,
        },
    }
    intake.save(update_fields=["evidence"])
    if proof != "live_owner":
        intake.evidence["completion"][proof] = {
            "protocol": "old",
            "continuation_complete": 1,
            "parser_cleanup_finished": "true",
        }[proof]
        intake.save(update_fields=["evidence"])
    monkeypatch.setattr(
        "documents.ocr_intake_recovery.connector",
        lambda: pytest.fail("live owner reached materialization"),
    )
    with pytest.raises(
        CoordinationConflict,
        match="I8_RECOVERY_COMPLETION_PROOF_REQUIRED",
    ):
        reconcile_intake(
            intake.pk,
            token,
            operator_user_id=user.pk,
            reference="i8-live-owner",
        )
    target = CoordinationStore().inspect(created.pk)
    assert target["owner_token"] == str(token) and target["admission_frozen"]


def test_receipt_is_committed_before_ack_and_confirmation_survives_connector_restart(
    upload,
):
    doc, metadata, _ = upload
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
    )
    store = G4ReceiptStore(CATALOG)
    value = candidate()
    client = Mock()

    def respond(request):
        assert request["version"] == 3
        if request["operation"] == "receive":
            return value
        assert request["operation"] == "confirm"
        receipt = OcrDeliveryReceipt.objects.get(
            attempt_id=intake.request_id,
            disposition="received",
        )
        assert request["receipt"]["receipt_id"] == receipt.pk
        return {"status": "acknowledged"}

    client.call.side_effect = respond
    assert (
        G4Connector(store, client, enabled=True).receive(intake.request_id)
        == "acknowledged"
    )
    intake.refresh_from_db()
    receipt = OcrDeliveryReceipt.objects.get(
        attempt_id=intake.request_id,
        disposition="received",
    )
    assert intake.evidence["receipt_confirmation"] == {
        "receipt_id": receipt.pk,
        "body_digest": receipt.body_digest,
    }
    assert G4ReceiptStore(CATALOG).get(intake.request_id).send_count == 0


def test_materialization_without_validated_receipt_fails_before_http(upload):
    doc, metadata, _ = upload
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
    )
    client = Mock()
    with pytest.raises(CoordinationConflict, match="I8_VALIDATED_RECEIPT_REQUIRED"):
        G4Connector(G4ReceiptStore(CATALOG), client, enabled=True).materialize(
            intake.request_id,
        )
    client.call.assert_not_called()


def test_permission_revocation_before_creation_keeps_canonical_binding_absent(upload):
    doc, metadata, user = upload
    intake = register(
        allocate("task-one", doc, metadata),
        doc.original_file.read_bytes(),
    )
    token = uuid4()
    OcrMutation.objects.create(
        token=token,
        roots=[],
        generations={},
        kind="legacy-intake",
    )
    intake.mutation_id = token
    intake.state = "applying"
    intake.save(update_fields=["mutation", "state"])
    user.user_permissions.clear()
    with ExitStack() as stack:
        context = _intake.set((intake, stack))
        try:
            with pytest.raises(CoordinationConflict, match="I8_UPLOAD_AUTHORIZATION"):
                with mutation_scope([], kind="remote-intake", token=token):
                    with transaction.atomic(), creation_transaction():
                        pytest.fail("revoked upload entered original creation")
        finally:
            _intake.reset(context)
    intake.refresh_from_db()
    assert intake.canonical_pk is None and Document.objects.count() == 0
    assert OcrMutation.objects.get(pk=token).state == "recovery_required"


def test_excluded_parser_preserves_original_legacy_creation_fence(upload):
    doc, metadata, _ = upload
    borrowed = object()

    @consumer_writer
    def consume(consumer):
        assert parser_for_intake(consumer, borrowed, produce_archive=True) is borrowed
        with transaction.atomic():
            document = Document.objects.create(
                checksum="i8-excluded",
                title="Original local continuation",
            )
            assert CoordinationStore().inspect(document.pk)["phase"] == "mutation"
        return {"document_id": document.pk}

    @intake_task
    def task(self, input_doc, overrides):
        return consume(SimpleNamespace(input_doc=input_doc, metadata=overrides))

    result = task(
        SimpleNamespace(request=SimpleNamespace(id="task-one")),
        doc,
        metadata,
    )
    assert CoordinationStore().inspect(result["document_id"])["phase"] == "idle"
    assert OcrIntake.objects.get().state == "excluded"
    assert OcrDeliveryAttempt.objects.count() == 0


def test_stale_exclusion_cannot_select_legacy_after_remote_intent_registration(upload):
    doc, metadata, _ = upload
    stale = allocate("task-one", doc, metadata)
    register(stale, doc.original_file.read_bytes())
    with ExitStack() as stack:
        context = _intake.set((stale, stack))
        try:
            with pytest.raises(
                CoordinationConflict,
                match="I8_LEGACY_SELECTION_CONFLICT",
            ):
                parser_for_intake(SimpleNamespace(), object(), produce_archive=True)
        finally:
            _intake.reset(context)
    assert OcrIntake.objects.get().state == "waiting"
    assert Document.objects.count() == 0


@pytest.mark.parametrize(
    "model_name,access",
    [("OcrIntake", "read"), ("Document", "write"), ("OcrDeliveryAttempt", "read")],
)
def test_nondefault_database_routing_is_ineligible_before_admission(
    upload,
    monkeypatch,
    model_name,
    access,
):
    from django.db import router

    doc, metadata, _ = upload
    monkeypatch.setattr(
        router,
        "db_for_" + access,
        lambda model, **hints: "other" if model.__name__ == model_name else "default",
    )
    with pytest.raises(CoordinationConflict, match="I8_SHARED_DATABASE_REQUIRED"):
        allocate("task-one", doc, metadata)
    assert (
        Document.objects.using("default").count()
        == OcrIntake.objects.using("default").count()
        == 0
    )
