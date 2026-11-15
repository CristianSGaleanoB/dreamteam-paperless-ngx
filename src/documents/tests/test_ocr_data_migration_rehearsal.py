"""
Lab 7, Activity 2: rehearsal of the OCR data migration (expand, backfill,
verify, failure, rollback) on disposable data.

What is REAL here
-----------------
* The Django schema migrations 0026 -> 0029 (the "expand" step) applied and
  reversed with Django's MigrationExecutor.
* The Paperless OCR application path: ``register_application``, the receipt
  store, ``stage_materialized_result`` and the real task
  ``tasks.update_document_content_maybe_archive_file(ocr_application_id=...)``
  that writes ``Document.content``, the archive file, its checksum and the
  OCR application state.
* The management command ``ocr_reconcile`` (inspect, freeze, unfreeze).
* The database (SQLite) and the media files (pytest temporary directories).

What is SIMULATED
-----------------
* The OCR service result: each document receives a synthetic text and a
  synthetic archive PDF that stand in for the ``.NET`` service outcome. No OCR
  engine, broker or service runs. This proves the migration mechanics
  (idempotence, verification, failure handling, rollback), not OCR quality.
* The search index, thumbnail generation and parser registry are the doubles
  provided by the shared ``continuation`` fixture.

The cohort is small (5 documents) and entirely synthetic.
"""

import base64
import hashlib
import io
import itertools
import json
from dataclasses import dataclass
from datetime import timedelta
from uuid import uuid4

import pytest
from django.conf import settings
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import override_settings
from django.utils import timezone

from documents import tasks
from documents.models import Document
from documents.ocr_application import stage_materialized_result
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination import source_digest
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_g5_connector import G5ReceiptStore
from documents.tests.test_ocr_delivery import CATALOG
from documents.tests.test_ocr_g5_connector import candidate
from documents.tests.test_ocr_remote_reprocess import continuation

__all__ = ["continuation"]

pytestmark = pytest.mark.django_db(transaction=True)

LEGACY_SCHEMA = "0026_alter_document_archive_checksum_and_more"
EXPANDED_SCHEMA = "0029_ocr_g4_intake"
OCR_TABLES = (
    "documents_ocrdeliveryattempt",
    "documents_ocrdeliveryreceipt",
    "documents_ocrmutation",
    "documents_ocrmutationtarget",
    "documents_ocrapplication",
    "documents_ocrintake",
)
COHORT_SIZE = 5
ENABLED = {"OCR_G1_ENABLED": True, "OCR_I7_APPLICATION_ENABLED": True}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def service_text(document: Document) -> str:
    return f"service OCR text for document {document.pk}"


@dataclass(frozen=True)
class Snapshot:
    """Everything the rollback must be able to restore for one document."""

    content: str
    archive_checksum: str
    archive_filename: str
    original_sha: str
    archive_bytes: bytes
    thumbnail_bytes: bytes


def snapshot(document: Document) -> Snapshot:
    document.refresh_from_db()
    return Snapshot(
        content=document.content,
        archive_checksum=document.archive_checksum,
        archive_filename=document.archive_filename,
        original_sha=sha256(document.source_path.read_bytes()),
        archive_bytes=document.archive_path.read_bytes(),
        thumbnail_bytes=document.thumbnail_path.read_bytes(),
    )


def legacy_row_digest() -> str:
    """Digest of the legacy columns of every document, used as the integrity probe."""
    rows = Document.objects.order_by("pk").values_list(
        "pk",
        "title",
        "content",
        "checksum",
        "archive_checksum",
    )
    return sha256(json.dumps(list(rows)).encode())


def table_names() -> set[str]:
    with connection.cursor() as cursor:
        return set(connection.introspection.table_names(cursor))


@pytest.fixture
def user():
    created = User.objects.create_user(username="lab7-backfill-operator")
    created.user_permissions.add(Permission.objects.get(codename="change_document"))
    return created


@dataclass
class Injection:
    """Makes the Nth thumbnail generation of a batch fail (None disables it)."""

    fail_on_call: int | None = None


@pytest.fixture
def injection():
    return Injection()


@pytest.fixture
def cohort(continuation, monkeypatch, injection):
    """Five legacy documents: the shared fixture's document plus four more."""
    monkeypatch.setattr(
        tasks,
        "generate_unique_filename",
        lambda document, archive_filename=False: f"migrated-{document.pk}.pdf",
    )
    calls = itertools.count(1)

    def thumbnail(path, mime_type):
        number = next(calls)
        if injection.fail_on_call == number:
            raise OSError("synthetic thumbnail failure")
        created = settings.SCRATCH_DIR / f"thumbnail-{number}.webp"
        created.write_bytes(f"synthetic thumbnail {number}".encode())
        return created

    continuation[1].get_thumbnail.side_effect = thumbnail
    documents = [continuation[0]]
    for number in range(2, COHORT_SIZE + 1):
        original = settings.ORIGINALS_DIR / f"legacy-{number}.pdf"
        original.write_bytes(f"synthetic original {number}".encode())
        document = Document.objects.create(
            title=f"Lab7 legacy document {number}",
            content=f"legacy OCR text {number}",
            mime_type="application/pdf",
            filename=str(original),
            checksum=sha256(original.read_bytes()),
            archive_filename=f"legacy-{number}.pdf",
            archive_checksum="legacy-archive-checksum",
        )
        document.archive_path.write_bytes(f"legacy archive {number}".encode())
        document.thumbnail_path.write_bytes(f"legacy thumbnail {number}".encode())
        documents.append(document)
    return documents


def stage_outcome(document: Document, operator: User) -> OcrApplication:
    """Register the intent and stage the (synthetic) service outcome for one document."""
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
    application = CoordinationStore().register_application(
        intent,
        user_id=operator.pk,
        origin_reference=uuid4(),
        route_revision="i7-reprocess-v2",
    )
    outcome = candidate()
    # Each stream delivery has its own identity (stream, group, entry id).
    outcome["entry_id"] = f"{document.pk}-0"
    receipt = G5ReceiptStore(CATALOG).commit_candidate(application.attempt, outcome)
    result = {
        "request_id": str(request_id),
        "generation": 1,
        "receipt_id": receipt.pk,
        "receipt_digest": receipt.body_digest,
        "input_digest": application.source_sha256,
        "options_digest": "opaque C#-checked digest",
        "text": service_text(document),
        "working_archive": base64.b64encode(
            f"%PDF-synthetic working archive {document.pk}".encode(),
        ).decode(),
    }
    with override_settings(**ENABLED):
        stage_materialized_result(
            request_id,
            result,
            maximum_text_bytes=1024,
            maximum_pdf_bytes=1024,
        )
    return application


def backfill(applications: list[OcrApplication]) -> dict[str, str]:
    """
    Apply each staged outcome through the real application task, one document
    at a time. A document that cannot be applied is recorded and skipped, so
    one failure does not stop the batch. Returns {request_id: error code}.
    """
    failures: dict[str, str] = {}
    with override_settings(**ENABLED):
        for application in applications:
            try:
                tasks.update_document_content_maybe_archive_file(
                    application.selected_pk,
                    ocr_application_id=str(application.pk),
                )
            except CoordinationConflict as error:
                failures[str(application.pk)] = str(error)
    return failures


def verify(documents: list[Document], before: dict[int, Snapshot]) -> list[str]:
    """
    Consistency checks of the runbook, for documents that must be migrated.
    Returns the violations (empty means consistent). Checks: original files
    untouched, new text and archive checksum coherent with the file on disk.
    """
    problems: list[str] = []
    for document in documents:
        after = snapshot(document)
        if after.original_sha != before[document.pk].original_sha:
            problems.append(f"{document.pk}: original file changed")
        if after.archive_checksum != sha256(after.archive_bytes):
            problems.append(f"{document.pk}: archive checksum does not match file")
        if after.content != service_text(document):
            problems.append(f"{document.pk}: content is not the service text")
    return problems


def states() -> dict[str, int]:
    counts: dict[str, int] = {}
    for state in OcrApplication.objects.values_list("state", flat=True):
        counts[state] = counts.get(state, 0) + 1
    return counts


# --------------------------------------------------------------------------
# Step 1: expand (schema) and its rollback
# --------------------------------------------------------------------------


def test_expand_is_additive_and_its_rollback_restores_the_legacy_schema(
    continuation,
):
    try:
        MigrationExecutor(connection).migrate([("documents", LEGACY_SCHEMA)])
        assert not set(OCR_TABLES) & table_names(), "OCR tables must not exist yet"
        legacy_apps = (
            MigrationExecutor(connection)
            .loader.project_state([("documents", LEGACY_SCHEMA)])
            .apps
        )
        legacy_document = legacy_apps.get_model("documents", "Document")
        legacy_document.objects.all().delete()
        for number in range(1, 4):
            legacy_document.objects.create(
                title=f"legacy {number}",
                content=f"legacy OCR text {number}",
                checksum=sha256(f"original {number}".encode()),
                archive_checksum=sha256(f"archive {number}".encode()),
                mime_type="application/pdf",
            )
        legacy_before = legacy_row_digest()

        # EXPAND: apply the additive OCR migrations.
        MigrationExecutor(connection).migrate([("documents", EXPANDED_SCHEMA)])
        assert set(OCR_TABLES) <= table_names()
        assert legacy_row_digest() == legacy_before, "expand must not touch legacy rows"
        assert Document.objects.count() == 3

        # ROLLBACK of the expand: reverse the migrations.
        MigrationExecutor(connection).migrate([("documents", LEGACY_SCHEMA)])
        assert not set(OCR_TABLES) & table_names()
        assert legacy_row_digest() == legacy_before, "rollback must keep legacy rows"

        # Re-apply: the expand is repeatable.
        MigrationExecutor(connection).migrate([("documents", EXPANDED_SCHEMA)])
        assert set(OCR_TABLES) <= table_names()
        assert legacy_row_digest() == legacy_before
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())


# --------------------------------------------------------------------------
# Steps 2 to 4: dry run, backfill, idempotence, verification
# --------------------------------------------------------------------------


def test_backfill_applies_the_outcome_once_and_a_rerun_changes_nothing(cohort, user):
    before = {document.pk: snapshot(document) for document in cohort}
    applications = [stage_outcome(document, user) for document in cohort]

    # Dry run: staging the outcomes must not change any document yet.
    assert {d.pk: snapshot(d) for d in cohort} == before
    assert states() == {"ready": COHORT_SIZE}

    assert backfill(applications) == {}
    assert verify(cohort, before) == []
    assert states() == {"applied": COHORT_SIZE}
    assert Document.objects.count() == COHORT_SIZE
    assert all(snapshot(d).content != before[d.pk].content for d in cohort)

    # Idempotence: the same backfill again is a no-op.
    after_first = {document.pk: snapshot(document) for document in cohort}
    assert backfill(applications) == {}
    assert {d.pk: snapshot(d) for d in cohort} == after_first
    assert OcrApplication.objects.count() == COHORT_SIZE
    assert states() == {"applied": COHORT_SIZE}


# --------------------------------------------------------------------------
# Step 5: failure in the middle of the batch
# --------------------------------------------------------------------------


def test_failure_mid_batch_is_isolated_held_for_the_operator_and_not_retried_blindly(
    cohort,
    user,
    injection,
):
    before = {document.pk: snapshot(document) for document in cohort}
    applications = [stage_outcome(document, user) for document in cohort]
    failing_index = 2
    injection.fail_on_call = failing_index + 1  # the third document

    # The failing document does not stop the batch: the other four are applied.
    backfill(applications)
    failing = cohort[failing_index]
    healthy = [d for d in cohort if d != failing]
    assert verify(healthy, before) == []
    assert snapshot(failing) == before[failing.pk], "failed document is untouched"
    assert states() == {"applied": COHORT_SIZE - 1, "recovery_required": 1}

    # Re-running the batch (the operator forgot to fix anything) is safe: the
    # applied documents are no-ops and the failed one is refused, not retried.
    injection.fail_on_call = None
    rerun = backfill(applications)
    assert list(rerun.values()) == ["I7_APPLICATION_NOT_READY"]
    assert snapshot(failing) == before[failing.pk]
    assert verify(healthy, before) == []

    # The held application is visible to the operator with the real command.
    output = io.StringIO()
    call_command(
        "ocr_reconcile",
        "application-inspect",
        str(failing.pk),
        stdout=output,
    )
    inspected = json.loads(output.getvalue())["applications"]
    assert [a["request_id"] for a in inspected] == [str(applications[failing_index].pk)]


# --------------------------------------------------------------------------
# Step 6: pause (stop new work) and data rollback from a snapshot
# --------------------------------------------------------------------------


def test_freeze_stops_new_admission_and_unfreeze_restores_it(cohort, user):
    document = cohort[0]
    with override_settings(**ENABLED):
        call_command(
            "ocr_reconcile",
            "application-freeze",
            str(document.pk),
            stdout=io.StringIO(),
        )
        assert CoordinationStore().inspect(document.pk)["admission_frozen"]
        with pytest.raises(CoordinationConflict, match="G1_ADMISSION_FROZEN"):
            stage_outcome(document, user)
        call_command(
            "ocr_reconcile",
            "application-unfreeze",
            str(document.pk),
            operator_user=user.pk,
            reference="lab7-rehearsal",
            stdout=io.StringIO(),
        )
        assert not CoordinationStore().inspect(document.pk)["admission_frozen"]
        # After unfreezing, a new request is admitted again.
        admitted = stage_outcome(document, user)
        assert OcrApplication.objects.get(pk=admitted.pk).state == "ready"


def test_rollback_restores_content_and_archive_and_a_rerun_does_not_reapply(
    cohort,
    user,
):
    before = {document.pk: snapshot(document) for document in cohort}
    legacy_before = legacy_row_digest()
    applications = [stage_outcome(document, user) for document in cohort]
    assert backfill(applications) == {}
    assert verify(cohort, before) == []
    assert legacy_row_digest() != legacy_before
    # The files really changed, so restoring them below is not a no-op.
    assert all(
        snapshot(d).archive_bytes != before[d.pk].archive_bytes
        and snapshot(d).thumbnail_bytes != before[d.pk].thumbnail_bytes
        for d in cohort
    )

    # ROLLBACK: restore the snapshot taken before the backfill (rows and files).
    for document in cohort:
        saved = before[document.pk]
        Document.objects.filter(pk=document.pk).update(
            content=saved.content,
            archive_checksum=saved.archive_checksum,
            archive_filename=saved.archive_filename,
        )
        migrated = settings.ARCHIVE_DIR / f"migrated-{document.pk}.pdf"
        migrated.unlink(missing_ok=True)
        restored = Document.objects.get(pk=document.pk)
        restored.archive_path.write_bytes(saved.archive_bytes)
        restored.thumbnail_path.write_bytes(saved.thumbnail_bytes)

    assert {d.pk: snapshot(d) for d in cohort} == before
    assert legacy_row_digest() == legacy_before

    # Late or repeated results must not overwrite the restored data.
    assert backfill(applications) == {}
    assert {d.pk: snapshot(d) for d in cohort} == before
