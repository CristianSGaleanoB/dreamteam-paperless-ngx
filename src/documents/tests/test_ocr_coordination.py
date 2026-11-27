import hashlib
from datetime import timedelta
from uuid import uuid4

import pytest
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from documents.models import Document
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_coordination_models import OcrMutation
from documents.ocr_coordination_models import OcrMutationTarget
from documents.ocr_event_connector import OcrReceiptStore
from documents.tests.test_ocr_delivery import CATALOG
from documents.tests.test_ocr_event_connector import candidate
from documents.tests.utils import paperless_environment

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def operation(tmp_path):
    with paperless_environment():
        source = tmp_path / "synthetic.pdf"
        source.write_bytes(b"synthetic immutable source")
        user = User.objects.create_user(username="i7-author")
        user.user_permissions.add(Permission.objects.get(codename="change_document"))
        document = Document.objects.create(
            title="I7 coordination",
            filename=str(source),
            mime_type="application/pdf",
            content="before",
            checksum="synthetic",
            owner=user,
        )
        intent = {
            "context": {
                "event_id": str(uuid4()),
                "request_id": str(uuid4()),
                "correlation_id": str(uuid4()),
                "document_id": str(document.pk),
                "attempt_generation": 1,
                "purpose": "authoritative",
            },
            "snapshot": "opaque checked C# snapshot",
            "input": {
                "digest": hashlib.sha256(document.source_path.read_bytes()).hexdigest(),
            },
            "deadline_seconds": 120,
            "admission_expires_at": (
                timezone.now() + timedelta(seconds=120)
            ).isoformat(),
        }
        yield CoordinationStore(), document, user, intent


def register(operation):
    store, _, user, intent = operation
    return store.register_application(
        intent,
        user_id=user.pk,
        origin_reference=uuid4(),
        route_revision="i7-reprocess-v2",
    )


def ready(operation):
    store, _, _, _ = operation
    application = register(operation)
    receipt = OcrReceiptStore(CATALOG).commit_candidate(
        application.attempt,
        candidate(),
    )
    return store.ready(
        application.pk,
        receipt.pk,
        {
            "receipt_digest": receipt.body_digest,
            "input_digest": application.source_sha256,
        },
    )


def test_admission_binds_current_user_root_and_committed_i3_intent(operation):
    store, document, user, intent = operation
    application = register(operation)
    assert application.selected_pk == application.target_id == document.pk
    assert application.initiator_pk == user.pk
    assert application.generation == application.attempt.generation == 1
    assert application.version_string == f"row:{document.pk}:index:root"
    assert application.source_sha256 == intent["input"]["digest"]
    assert application.state == "waiting"
    assert application.target.owner_token is None
    assert document.content == "before"
    assert store.inspect(document.pk)["phase"] == "idle"


@pytest.mark.parametrize(
    "change",
    ["inactive", "global", "owner", "versions", "source", "purpose"],
)
def test_untrusted_or_ineligible_admission_creates_no_application(operation, change):
    _, document, user, intent = operation
    if change == "inactive":
        User.objects.filter(pk=user.pk).update(is_active=False)
    elif change == "global":
        user.user_permissions.clear()
    elif change == "owner":
        document.owner = User.objects.create_user(username="other-owner")
        document.save()
    elif change == "versions":
        Document.objects.create(
            root_document=document,
            version_index=1,
            checksum="child",
        )
    elif change == "source":
        document.source_path.write_bytes(b"changed")
    else:
        intent["context"]["purpose"] = "compare"
    with pytest.raises(CoordinationConflict):
        register(operation)
    assert not OcrApplication.objects.exists()


def test_competing_mutation_advances_generation_and_supersedes_waiting_result(
    operation,
):
    store, document, _, _ = operation
    application = register(operation)
    token = store.begin_mutation([document.pk], kind="manual-content")
    application.refresh_from_db()
    assert application.state == "superseded"
    assert OcrMutationTarget.objects.get(pk=document.pk).generation == 2
    with pytest.raises(CoordinationConflict, match="OWNED"):
        store.begin_mutation([document.pk], kind="delete")
    store.finish_mutation(token, success=True)
    assert store.inspect(document.pk)["phase"] == "idle"


def test_ready_and_claim_reuse_durable_receipt_once(operation):
    store, document, _, _ = operation
    application = ready(operation)
    token = store.claim(application.pk)
    application.refresh_from_db()
    assert application.state == "applying"
    assert application.mutation_id == token
    with pytest.raises(CoordinationConflict):
        store.claim(application.pk)
    with pytest.raises(CoordinationConflict, match="OWNED"):
        store.begin_mutation([document.pk], kind="legacy-reprocess")
    completion = {"continuation_finished": True, "parser_cleanup_finished": True}
    store.application_checkpoint(application.pk, token, "effects_started")
    store.application_checkpoint(
        application.pk,
        token,
        "continuation_complete",
        completion,
    )
    store.applied(application.pk, token, completion)
    with pytest.raises(CoordinationConflict):
        store.claim(application.pk)
    assert store.inspect(document.pk)["phase"] == "idle"
    assert OcrApplication.objects.get(pk=application.pk).state == "applied"


@pytest.mark.parametrize("change", ["inactive", "global", "owner", "deleted", "source"])
def test_claim_revalidates_authority_and_source_without_a_canonical_write(
    operation,
    change,
):
    store, document, user, _ = operation
    application = ready(operation)
    if change == "inactive":
        User.objects.filter(pk=user.pk).update(is_active=False)
    elif change == "global":
        user.user_permissions.clear()
    elif change == "owner":
        document.owner = User.objects.create_user(username="new-owner")
        document.save()
    elif change == "deleted":
        document.delete()
    else:
        document.source_path.write_bytes(b"changed after receipt")
    with pytest.raises(CoordinationConflict):
        store.claim(application.pk)
    assert Document.global_objects.get(pk=document.pk).content == "before"
    assert OcrApplication.objects.get(pk=application.pk).state in {
        "authorization_denied",
        "superseded",
    }


def test_interruption_retains_owner_across_new_store_and_cannot_expire_or_reclaim(
    operation,
):
    store, document, _, _ = operation
    application = ready(operation)
    token = store.claim(application.pk)
    store.interrupted(token, reason="WORKER_INTERRUPTED")
    restarted = CoordinationStore()
    state = restarted.inspect(document.pk)
    assert state["phase"] == "recovery_required"
    assert state["owner_token"] == str(token)
    assert OcrApplication.objects.get(pk=application.pk).state == "recovery_required"
    with pytest.raises(CoordinationConflict, match="OWNED"):
        restarted.begin_mutation([document.pk], kind="legacy-after-rollback")
    with pytest.raises(CoordinationConflict):
        restarted.claim(application.pk)
    assert OcrMutation.objects.get(pk=token).state == "recovery_required"


def test_unknown_or_wrong_completion_token_cannot_release_owner(operation):
    store, document, _, _ = operation
    application = ready(operation)
    token = store.claim(application.pk)
    with pytest.raises(CoordinationConflict):
        store.applied(application.pk, uuid4(), {"continuation_finished": True})
    with pytest.raises(CoordinationConflict):
        store.applied(application.pk, token, {})
    assert store.inspect(document.pk)["owner_token"] == str(token)


def test_new_ownership_cannot_start_inside_existing_document_transaction(operation):
    store, document, _, _ = operation
    with transaction.atomic(), pytest.raises(CoordinationConflict, match="TRANSACTION"):
        store.begin_mutation([document.pk], kind="late-signal")


def test_multi_family_mutation_locks_sorted_unique_roots(operation):
    store, document, _, _ = operation
    other = Document.objects.create(title="other", checksum="other")
    token = store.begin_mutation([other.pk, document.pk, other.pk], kind="merge")
    assert OcrMutation.objects.get(pk=token).roots == sorted([document.pk, other.pk])
    store.finish_mutation(token, success=False, evidence={"reason": "UNKNOWN_EFFECTS"})
    assert all(
        store.inspect(pk)["phase"] == "recovery_required"
        for pk in (document.pk, other.pk)
    )
