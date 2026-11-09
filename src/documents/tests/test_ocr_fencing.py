from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import Mock

import pytest
from django.db import transaction
from django.test import override_settings

from documents import tasks
from documents.models import Document
from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import mutation_scope
from documents.ocr_coordination_models import OcrApplication
from documents.ocr_coordination_models import OcrMutation
from documents.ocr_writer_hooks import consumer_writer
from documents.search._backend import TantivyBackend
from documents.tests.test_ocr_coordination import operation
from documents.tests.test_ocr_coordination import register

__all__ = ["operation"]

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("writer", ["index", "remove"])
def test_background_index_lock_failure_keeps_original_celery_retry_usable(
    operation,
    monkeypatch,
    writer,
    tmp_path,
):
    import filelock
    from celery.exceptions import Retry

    from documents.search import _backend

    store, document, _, _ = operation
    index_path = tmp_path / "retry-index"
    index_path.mkdir()
    backend = TantivyBackend(path=index_path)
    backend.open()
    backend.add_or_update(document)
    monkeypatch.setattr("documents.search.get_backend", lambda: backend)
    task = (
        tasks.index_document if writer == "index" else tasks.remove_document_from_index
    )
    kwargs = {"document_id" if writer == "index" else "doc_id": document.pk}

    def unavailable_lock(*args, **kwargs):
        raise filelock.Timeout("synthetic index lock")

    try:
        with override_settings(OCR_G1_ENABLED=True):
            with monkeypatch.context() as fault:
                fault.setattr(_backend, "_LOCK_RETRY_ATTEMPTS", 1)
                fault.setattr(filelock.FileLock, "acquire", unavailable_lock)
                with pytest.raises(Retry):
                    task.apply(kwargs=kwargs, throw=True)
            assert store.inspect(document.pk)["owner_token"] is None
            mutation = OcrMutation.objects.get(roots=[document.pk])
            assert mutation.state == "complete"
            assert mutation.evidence["index_lock_failed_before_write"] is True
            assert document.pk in backend.search_ids("before", user=None)
            task.apply(kwargs=kwargs, throw=True, retries=1)
            assert store.inspect(document.pk)["phase"] == "idle"
            assert (document.pk in backend.search_ids("before", user=None)) == (
                writer == "index"
            )
    finally:
        backend.close()


def test_background_index_lock_failure_never_releases_a_borrowed_parent_owner(
    operation,
    monkeypatch,
):
    from celery.exceptions import Retry

    from documents.search._backend import SearchIndexLockError

    store, document, _, _ = operation
    backend = Mock()
    backend.batch_update.side_effect = SearchIndexLockError(
        "synthetic prewrite lock failure",
    )
    monkeypatch.setattr("documents.search.get_backend", lambda: backend)
    with (
        override_settings(OCR_G1_ENABLED=True),
        mutation_scope([document.pk], kind="parent") as parent,
    ):
        with pytest.raises(Retry):
            tasks.index_document.apply(kwargs={"document_id": document.pk}, throw=True)
        assert store.inspect(document.pk)["owner_token"] == str(parent.token)
        assert OcrMutation.objects.get(pk=parent.token).state == "owned"


def test_background_index_uncertain_commit_retains_recovery_owner(
    operation,
    monkeypatch,
    tmp_path,
):
    from documents.search._backend import WriteBatch

    store, document, _, _ = operation
    index_path = tmp_path / "uncertain-index"
    index_path.mkdir()
    backend = TantivyBackend(path=index_path)
    backend.open()
    monkeypatch.setattr("documents.search.get_backend", lambda: backend)
    original_exit = WriteBatch.__exit__

    def commit_then_fail(batch, *args):
        original_exit(batch, *args)
        raise OSError("synthetic postcommit uncertainty")

    monkeypatch.setattr(WriteBatch, "__exit__", commit_then_fail)
    try:
        with (
            override_settings(OCR_G1_ENABLED=True),
            pytest.raises(OSError, match="postcommit uncertainty"),
        ):
            tasks.index_document.apply(kwargs={"document_id": document.pk}, throw=True)
        target = store.inspect(document.pk)
        assert target["phase"] == "recovery_required"
        assert target["owner_token"] is not None
        assert document.pk in backend.search_ids("before", user=None)
        assert not OcrMutation.objects.get(pk=target["owner_token"]).evidence.get(
            "index_lock_failed_before_write",
        )
    finally:
        backend.close()


@pytest.mark.parametrize(
    "name",
    ["index_document", "remove_document_from_index", "bulk_update_documents"],
)
def test_background_task_preserves_original_celery_argument_validation(name):
    task = getattr(tasks, name)
    with pytest.raises(TypeError):
        task.__header__()
    with pytest.raises(TypeError):
        task.__header__(1, unexpected=True)


@pytest.mark.parametrize("writer", ["index", "remove", "bulk"])
def test_background_continuation_rejects_owner_before_any_downstream_effect(
    operation,
    monkeypatch,
    writer,
    tmp_path,
):
    store, document, _, _ = operation
    index_path = tmp_path / "index"
    index_path.mkdir()
    backend = TantivyBackend(path=index_path)
    backend.open()
    backend.add_or_update(document)
    assert document.pk in backend.search_ids("before", user=None)
    token = store.begin_mutation([document.pk], kind="remote-owner")
    obtain_backend = Mock(return_value=backend)
    cache = Mock()
    monkeypatch.setattr("documents.search.get_backend", obtain_backend)
    monkeypatch.setattr(tasks, "clear_document_caches", cache)
    try:
        with (
            override_settings(OCR_G1_ENABLED=True),
            pytest.raises(CoordinationConflict, match="OWNED"),
        ):
            if writer == "index":
                tasks.index_document(document_id=document.pk)
            elif writer == "remove":
                tasks.remove_document_from_index(doc_id=document.pk)
            else:
                tasks.bulk_update_documents(document_ids=[document.pk])
        obtain_backend.assert_not_called()
        cache.assert_not_called()
        assert document.pk in backend.search_ids("before", user=None)
        assert store.inspect(document.pk)["owner_token"] == str(token)
    finally:
        backend.close()


@pytest.mark.parametrize("writer", ["index", "remove", "bulk"])
@pytest.mark.parametrize("enabled", [False, True])
def test_background_continuation_preserves_original_body_and_default_off_path(
    operation,
    monkeypatch,
    writer,
    enabled,
):
    store, document, _, _ = operation
    backend = MagicMock()
    cache = Mock()
    monkeypatch.setattr("documents.search.get_backend", lambda: backend)
    monkeypatch.setattr(tasks, "clear_document_caches", cache)
    monkeypatch.setattr(tasks.document_updated, "send", Mock())
    monkeypatch.setattr(tasks.post_save, "send", Mock())
    monkeypatch.setattr(
        tasks,
        "AIConfig",
        lambda: SimpleNamespace(llm_index_enabled=False),
    )
    if not enabled:
        monkeypatch.setattr(
            type(store),
            "begin_mutation",
            lambda *args, **kwargs: pytest.fail("default-off coordination used"),
        )
    with override_settings(OCR_G1_ENABLED=enabled):
        if writer == "index":
            tasks.index_document(document_id=document.pk)
        elif writer == "remove":
            tasks.remove_document_from_index(doc_id=document.pk)
        else:
            tasks.bulk_update_documents(document_ids=[document.pk])
    backend.batch_update.assert_called_once()
    batch = backend.batch_update.return_value.__enter__.return_value
    if writer == "index":
        assert batch.add_or_update.call_args.args[0].pk == document.pk
    elif writer == "remove":
        batch.remove.assert_called_once_with(document.pk)
    else:
        batch.add_or_update_ids.assert_called_once_with([document.pk])
        cache.assert_called_once_with(document.pk)
        tasks.document_updated.send.assert_called_once()
        document_signals = [
            call
            for call in tasks.post_save.send.call_args_list
            if (call.args and call.args[0] is Document)
            or call.kwargs.get("sender") is Document
        ]
        assert len(document_signals) == 1
    if enabled:
        assert store.inspect(document.pk)["phase"] == "idle"


@pytest.mark.parametrize("writer", ["queryset", "model", "delete", "purge", "bulk"])
def test_competing_canonical_writer_cannot_cross_a_durable_owner(operation, writer):
    store, document, _, _ = operation
    token = store.begin_mutation([document.pk], kind="remote-owner")
    with override_settings(OCR_G1_ENABLED=True):
        with pytest.raises(CoordinationConflict, match="OWNED"):
            if writer == "queryset":
                Document.objects.filter(pk=document.pk).update(content="conflicting")
            elif writer == "model":
                document.content = "conflicting"
                document.save()
            elif writer == "delete":
                document.delete()
            elif writer == "purge":
                Document.global_objects.filter(pk=document.pk).hard_delete()
            else:
                document.content = "conflicting"
                Document.objects.bulk_update([document], ["content"])
    assert Document.objects.get(pk=document.pk).content == "before"
    assert store.inspect(document.pk)["owner_token"] == str(token)


def test_manual_content_write_supersedes_a_waiting_application(operation):
    store, document, _, _ = operation
    application = register(operation)
    with override_settings(OCR_G1_ENABLED=True):
        Document.objects.filter(pk=document.pk).update(content="manual edit")
    assert Document.objects.get(pk=document.pk).content == "manual edit"
    assert OcrApplication.objects.get(pk=application.pk).state == "superseded"
    assert store.inspect(document.pk)["phase"] == "idle"


def test_nested_owned_writer_does_not_reacquire_or_increment_generation(operation):
    store, document, _, _ = operation
    with override_settings(OCR_G1_ENABLED=True):
        with mutation_scope([document.pk], kind="outer"):
            generation = store.inspect(document.pk)["generation"]
            Document.objects.filter(pk=document.pk).update(content="owned write")
            assert store.inspect(document.pk)["generation"] == generation
    assert store.inspect(document.pk)["phase"] == "idle"


def test_unowned_late_writer_inside_an_existing_transaction_fails_before_effects(
    operation,
):
    _, document, _, _ = operation
    with override_settings(OCR_G1_ENABLED=True):
        with (
            transaction.atomic(),
            pytest.raises(CoordinationConflict, match="TRANSACTION"),
        ):
            Document.objects.filter(pk=document.pk).update(content="late write")
    assert Document.objects.get(pk=document.pk).content == "before"


def test_route_rollback_does_not_disable_an_enabled_ownership_gate(operation):
    store, document, _, _ = operation
    token = store.begin_mutation([document.pk], kind="interrupted-app")
    store.interrupted(token, reason="PROCESS_STOPPED")
    with override_settings(OCR_G1_ENABLED=True, OCR_I7_APPLICATION_ENABLED=False):
        with pytest.raises(CoordinationConflict, match="OWNED"):
            Document.objects.filter(pk=document.pk).update(content="unsafe fallback")


def test_disabled_coordination_uses_original_manager_without_journal_access(
    operation,
    monkeypatch,
):
    store, document, _, _ = operation
    monkeypatch.setattr(
        type(store),
        "begin_mutation",
        lambda *args, **kw: pytest.fail("journal used"),
    )
    with override_settings(OCR_G1_ENABLED=False):
        Document.objects.filter(pk=document.pk).update(content="legacy")
    assert Document.objects.get(pk=document.pk).content == "legacy"


def test_legacy_new_root_is_bound_inside_its_creation_transaction(operation):
    store = operation[0]

    @consumer_writer
    def consume(consumer):
        with transaction.atomic():
            created = Document.objects.create(
                title="synthetic new root",
                checksum="new-root",
            )
            assert store.inspect(created.pk)["phase"] == "mutation"
        return created

    with override_settings(OCR_G1_ENABLED=True):
        created = consume(
            SimpleNamespace(input_doc=SimpleNamespace(root_document_id=None)),
        )
    assert store.inspect(created.pk)["phase"] == "idle"


def test_legacy_version_intake_supersedes_pending_remote_root_before_creation(
    operation,
):
    store, document, _, _ = operation
    application = register(operation)

    @consumer_writer
    def consume(consumer):
        with transaction.atomic():
            return Document.objects.create(
                root_document=document,
                version_index=1,
                checksum="new-version",
            )

    with override_settings(OCR_G1_ENABLED=True):
        consume(
            SimpleNamespace(input_doc=SimpleNamespace(root_document_id=document.pk)),
        )
    assert OcrApplication.objects.get(pk=application.pk).state == "superseded"
    assert store.inspect(document.pk)["phase"] == "idle"


def test_bulk_family_reassignment_fences_both_old_and_new_roots(operation):
    _, document, _, _ = operation
    app = register(operation)
    other = Document.objects.create(title="other root", checksum="other-root")
    document.root_document = other
    document.version_index = 1
    with override_settings(OCR_G1_ENABLED=True):
        Document.objects.bulk_update([document], ["root_document", "version_index"])
    document.refresh_from_db()
    assert document.root_document_id == other.pk
    assert OcrApplication.objects.get(pk=app.pk).state == "superseded"
