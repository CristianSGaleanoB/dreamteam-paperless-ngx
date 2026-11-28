"""Fence existing canonical writers while preserving their original implementations.

Thin decorators and querysets bind mutations to current root/generation ownership.
They do not choose OCR providers or move business processing into the ACL. When
coordination is disabled, existing operations follow their original paths.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

from django.conf import settings
from django.core.management.base import CommandError
from django_softdelete.managers import DeletedManager
from django_softdelete.managers import DeletedQuerySet
from django_softdelete.managers import GlobalManager
from django_softdelete.managers import GlobalQuerySet
from django_softdelete.managers import SoftDeleteManager
from django_softdelete.managers import SoftDeleteQuerySet

from documents.ocr_coordination import CoordinationConflict
from documents.ocr_coordination import CoordinationStore
from documents.ocr_coordination import _current
from documents.ocr_coordination import coordination_enabled
from documents.ocr_coordination import mutation_scope
from documents.ocr_coordination_models import OcrMutation
from documents.ocr_coordination_models import OcrMutationTarget

_bulk_roots_resolved = ContextVar("ocr_bulk_roots_resolved", default=False)


@contextmanager
def writer_scope(document_ids, *, kind):
    """Fence selected canonical roots when coordination is enabled and relevant rows exist.

    Args:
        document_ids: Selected canonical document IDs resolved to their root targets.
        kind: Original writer/mutation classification.
    """
    if not coordination_enabled():
        yield
        return
    from documents.models import Document

    ids = tuple(document_ids)
    if (
        not Document.global_objects.filter(pk__in=ids).exists()
        and not OcrMutationTarget.objects.filter(pk__in=ids).exists()
    ):
        yield
        return
    with mutation_scope(ids, kind=kind):
        yield


def document_method(function):
    """Wrap a document method with current row/root writer ownership.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(instance, *args, **kwargs):
        """Wrap a document method with current row/root writer ownership. The original callable's result and exceptions propagate.

        Args:
            instance: Original document/model instance being fenced.
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        if not coordination_enabled():
            return function(instance, *args, **kwargs)
        if (
            settings.SEARCH_PROJECTION_ENABLED
            and function.__name__ == "save"
            and instance.pk is None
            and instance.root_document_id is None
            and _current.get() is None
        ):
            # Reserve OCR ownership before the creation transaction; relocation
            # binds its newly assigned identity using the existing intake protocol.
            with legacy_intake_scope():
                return function(instance, *args, **kwargs)
        ids = [pk for pk in (instance.pk, instance.root_document_id) if pk is not None]
        with writer_scope(ids, kind="document-" + function.__name__):
            return function(instance, *args, **kwargs)

    return guarded


def bulk_writer(function):
    """Materialize the selected IDs and include any explicit root before invoking the original bulk writer.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(doc_ids, *args, **kwargs):
        """Materialize the selected IDs and include any explicit root before invoking the original bulk writer. The original callable's result and exceptions propagate.

        Args:
            doc_ids: Selected original document IDs; None retains the original all-deleted behavior.
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        if not coordination_enabled():
            return function(doc_ids, *args, **kwargs)
        selected = doc_ids if isinstance(doc_ids, (list, tuple)) else list(doc_ids)
        ids = list(selected)
        root = kwargs.get("root_document_id")
        if root is not None:
            ids.append(root)
        with writer_scope(ids, kind="bulk-" + function.__name__):
            return function(selected, *args, **kwargs)

    return guarded


def document_view(function):
    """Fence the view's selected canonical document around the original API operation.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(view, request, *args, **kwargs):
        """Fence the view's selected canonical document around the original API operation. The original callable's result and exceptions propagate.

        Args:
            view: Original view whose selected object supplies the fenced root.
            request: Original authenticated request; existing permission handling is preserved.
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        if not coordination_enabled():
            return function(view, request, *args, **kwargs)
        document = view.get_object()
        with writer_scope([document.pk], kind="api-" + function.__name__):
            return function(view, request, *args, **kwargs)

    return guarded


def document_id_writer(function):
    """Fence a document-ID worker without changing its original arguments or result.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(document_id, *args, **kwargs):
        """Fence a document-ID worker without changing its original arguments or result. The original callable's result and exceptions propagate.

        Args:
            document_id: Selected canonical document primary key.
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        with writer_scope([document_id], kind="document-worker"):
            return function(document_id, *args, **kwargs)

    return guarded


@contextmanager
def _index_task_scope(document_id, *, kind):
    """Fence index effects while preserving retry on proven pre-write lock failure for a newly owned scope.

    Args:
        document_id: Selected canonical document primary key.
        kind: Original writer/mutation classification.
    """
    if not coordination_enabled():
        yield
        return
    from documents.search._backend import SearchIndexLockError

    borrowed_owner = _current.get() is not None
    retry_error = None
    with writer_scope([document_id], kind=kind):
        try:
            yield
        except SearchIndexLockError as error:
            scope = _current.get()
            if borrowed_owner or scope is None or scope.failed:
                raise
            CoordinationStore().finish_mutation(
                scope.token,
                success=True,
                evidence={"index_lock_failed_before_write": True},
            )
            retry_error = error
    if retry_error is not None:
        raise retry_error


def index_document_task_writer(function):
    """Fence the original single-document indexing task under its existing root.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(self, document_id: int):
        """Fence the original single-document indexing task under its existing root. The original callable's result and exceptions propagate.

        Args:
            document_id: Selected canonical document primary key.
        """
        with _index_task_scope(document_id, kind="background-" + function.__name__):
            return function(self, document_id)

    return guarded


def remove_index_task_writer(function):
    """Fence the original document-index removal task.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(self, doc_id: int):
        """Fence the original document-index removal task. The original callable's result and exceptions propagate.

        Args:
            doc_id: Original canonical document primary key.
        """
        with _index_task_scope(doc_id, kind="background-" + function.__name__):
            return function(self, doc_id)

    return guarded


def bulk_document_task_writer(function):
    """Fence the materialized document-ID set around the original background bulk operation.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(document_ids):
        """Fence the materialized document-ID set around the original background bulk operation. The original callable's result and exceptions propagate.

        Args:
            document_ids: Selected canonical document IDs resolved to their root targets.
        """
        if not coordination_enabled():
            return function(document_ids)
        ids = list(document_ids)
        with writer_scope(ids, kind="background-" + function.__name__):
            return function(ids)

    return guarded


@contextmanager
def admin_object_scope(admin, request, object_id, *, delete=False):
    """Enter a writer fence only for an existing object with the original administrator permission check.

    Args:
        admin: Original administrator object whose permission/selection logic remains authoritative.
        request: Original authenticated request; existing permission handling is preserved.
        object_id: Original admin document identity.
        delete: Whether to use the original delete rather than change permission predicate.
    """
    if not coordination_enabled():
        yield
        return
    document = admin.get_object(request, object_id)
    permission = admin.has_delete_permission if delete else admin.has_change_permission
    if document is None or not permission(request, document):
        yield
        return
    with writer_scope([document.pk], kind="admin-document"):
        yield


def admin_object_writer(function):
    """Fence the selected admin document while preserving the original operation.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(admin, request, document, *args, **kwargs):
        """Fence the selected admin document while preserving the original operation. The original callable's result and exceptions propagate.

        Args:
            admin: Original administrator object whose permission/selection logic remains authoritative.
            request: Original authenticated request; existing permission handling is preserved.
            document: Canonical Django document whose current identity or effects are checked.
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        with writer_scope([document.pk], kind="admin-" + function.__name__):
            return function(admin, request, document, *args, **kwargs)

    return guarded


def admin_queryset_writer(function):
    """Fence the original selected admin queryset before deletion effects.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(admin, request, queryset, *args, **kwargs):
        """Fence the original selected admin queryset before deletion effects. The original callable's result and exceptions propagate.

        Args:
            admin: Original administrator object whose permission/selection logic remains authoritative.
            request: Original authenticated request; existing permission handling is preserved.
            queryset: Original selected document queryset.
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        if not coordination_enabled():
            return function(admin, request, queryset, *args, **kwargs)
        with writer_scope(
            list(queryset.values_list("pk", flat=True)),
            kind="admin-delete-selection",
        ):
            return function(admin, request, queryset, *args, **kwargs)

    return guarded


def maintenance_guard(function):
    """Require drained coordination before invoking the original importer/maintenance callable.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(*args, **kwargs):
        """Require drained coordination before invoking the original importer/maintenance callable. The original callable's result and exceptions propagate.

        Args:
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        if coordination_enabled():
            raise CommandError("G1_IMPORT_REQUIRES_DRAINED_MAINTENANCE")
        return function(*args, **kwargs)

    return guarded


def relocation(function):
    """Bind a newly created root when required and fence original file-relocation effects.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(sender, instance, **kwargs):
        """Bind a newly created root when required and fence original file-relocation effects. The original callable's result and exceptions propagate.

        Args:
            sender: Original Django/Celery signal sender.
            instance: Original document/model instance being fenced.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        if not coordination_enabled():
            return function(sender, instance, **kwargs)
        from documents.models import Document

        document = instance if isinstance(instance, Document) else instance.document
        current = _current.get()
        if (
            coordination_enabled()
            and kwargs.get("created")
            and isinstance(instance, Document)
            and instance.root_document_id is None
            and current is not None
        ):
            mutation = OcrMutation.objects.get(pk=current.token)
            if mutation.kind == "legacy-intake" and not mutation.roots:
                CoordinationStore().bind_created_root(current.token, document.pk)
        with writer_scope([document.pk], kind="file-relocation"):
            return function(sender, instance, **kwargs)

    return guarded


@contextmanager
def legacy_intake_scope():
    """Own one original new-document mutation and release it only when its continuation did not fail."""
    if _current.get() is not None:
        raise CoordinationConflict("G1_NESTED_INTAKE")
    store = CoordinationStore()
    token = store.begin_intake()
    with mutation_scope([], kind="legacy-intake", token=token) as scope:
        yield scope
        if not scope.failed:
            store.finish_mutation(token, success=True)


def consumer_writer(function):
    """Preserve active remote-intake ownership or fence the original legacy/version ingestion route.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(consumer, *args, **kwargs):
        """Preserve active remote-intake ownership or fence the original legacy/version ingestion route. The original callable's result and exceptions propagate.

        Args:
            consumer: Current connector/continuation or intended trust consumer, as required by the containing operation.
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        if not coordination_enabled():
            return function(consumer, *args, **kwargs)
        from documents.ocr_intake import active

        if active():
            if _current.get() is not None:
                raise CoordinationConflict("G1_NESTED_INTAKE")
            return function(consumer, *args, **kwargs)
        root = consumer.input_doc.root_document_id
        if root is not None:
            with writer_scope([root], kind="legacy-version-intake"):
                return function(consumer, *args, **kwargs)
        with legacy_intake_scope():
            return function(consumer, *args, **kwargs)

    return guarded


def trash_writer(function):
    """Fence explicit or currently deleted document roots before the original trash purge.

    Args:
        function: Original callable whose arguments, result and exceptions remain in force.
    """

    @wraps(function)
    def guarded(doc_ids=None):
        """Fence explicit or currently deleted document roots before the original trash purge. The original callable's result and exceptions propagate.

        Args:
            doc_ids: Selected original document IDs; None retains the original all-deleted behavior.
        """
        if not coordination_enabled():
            return function(doc_ids)
        from documents.models import Document

        ids = (
            list(Document.deleted_objects.values_list("pk", flat=True))
            if doc_ids is None
            else doc_ids
        )
        with writer_scope(ids, kind="trash-purge"):
            return function(doc_ids)

    return guarded


class FencedQuerySet:
    """Wrap existing queryset writes in canonical generation ownership without altering underlying SQL semantics."""

    def update(self, **kwargs):
        """Resolve selected/current/new roots and reject unresolved root expressions before the original update.

        Args:
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        if not coordination_enabled():
            return super().update(**kwargs)
        ids = list(self.values_list("pk", flat=True))
        root = kwargs.get("root_document_id", kwargs.get("root_document"))
        if root is not None:
            if hasattr(root, "pk"):
                root = root.pk
            if isinstance(root, (int, str)):
                ids.append(int(root))
            elif not _bulk_roots_resolved.get():
                raise CoordinationConflict("G1_UNRESOLVED_ROOT_EXPRESSION")
        with writer_scope(ids, kind="queryset-update"):
            return super().update(**kwargs)

    def delete(self, *args, **kwargs):
        """Fence selected roots around the original queryset delete.

        Args:
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        if not coordination_enabled():
            return super().delete(*args, **kwargs)
        with writer_scope(
            list(self.values_list("pk", flat=True)),
            kind="queryset-delete",
        ):
            return super().delete(*args, **kwargs)

    def hard_delete(self, *args, **kwargs):
        """Fence selected roots around the original hard-delete implementation.

        Args:
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        if not coordination_enabled():
            return super().hard_delete(*args, **kwargs)
        with writer_scope(
            list(self.values_list("pk", flat=True)),
            kind="queryset-purge",
        ):
            return super().hard_delete(*args, **kwargs)

    def _raw_delete(self, using):
        """Fence selected roots around the original raw-delete operation and database alias.

        Args:
            using: Django database alias shared by the related coordination transactions.
        """
        if not coordination_enabled():
            return super()._raw_delete(using)
        with writer_scope(
            list(self.values_list("pk", flat=True)),
            kind="queryset-raw-delete",
        ):
            return super()._raw_delete(using)

    def bulk_update(self, objs, fields, batch_size=None):
        """Resolve object/root identities before the original bulk update and mark nested root expressions resolved.

        Args:
            objs: Original objects whose row/root identities are fenced.
            fields: Original field selection or non-sensitive event metadata, as required by this operation.
            batch_size: Original database bulk-operation batch bound.
        """
        if not coordination_enabled():
            return super().bulk_update(objs, fields, batch_size=batch_size)
        objs = tuple(objs)
        ids = [obj.pk for obj in objs]
        ids.extend(
            obj.root_document_id for obj in objs if obj.root_document_id is not None
        )
        with writer_scope(ids, kind="queryset-bulk-update"):
            state = _bulk_roots_resolved.set(True)
            try:
                return super().bulk_update(objs, fields, batch_size=batch_size)
            finally:
                _bulk_roots_resolved.reset(state)

    def bulk_create(self, objs, *args, **kwargs):
        """Fence existing row/root identities before the original bulk create.

        Args:
            objs: Original objects whose row/root identities are fenced.
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        if not coordination_enabled():
            return super().bulk_create(objs, *args, **kwargs)
        objs = tuple(objs)
        ids = [
            pk
            for obj in objs
            for pk in (obj.pk, obj.root_document_id)
            if pk is not None
        ]
        with writer_scope(ids, kind="queryset-bulk-create"):
            return super().bulk_create(objs, *args, **kwargs)


class FencedSoftDeleteQuerySet(FencedQuerySet, SoftDeleteQuerySet):
    """Combine canonical writer fencing with the existing soft-delete queryset."""


class FencedDeletedQuerySet(FencedQuerySet, DeletedQuerySet):
    """Combine canonical writer fencing with the deleted-document queryset."""


class FencedGlobalQuerySet(FencedQuerySet, GlobalQuerySet):
    """Combine canonical writer fencing with the all-document queryset."""


class DocumentManager(SoftDeleteManager.from_queryset(FencedSoftDeleteQuerySet)):
    """Preserve the original visible-document query while supplying fenced writes when enabled."""

    def get_queryset(self):
        """Reuse the original selection and database hints, replacing only the queryset write-fencing class when enabled."""
        original = super().get_queryset()
        if not coordination_enabled():
            return original
        return FencedSoftDeleteQuerySet(
            self.model,
            query=original.query,
            using=self._db,
            hints=self._hints,
        )


class DeletedDocumentManager(DeletedManager.from_queryset(FencedDeletedQuerySet)):
    """Preserve deleted-document selection while supplying fenced writes when enabled."""

    def get_queryset(self):
        """Reuse the original selection and database hints, replacing only the queryset write-fencing class when enabled."""
        original = super().get_queryset()
        if not coordination_enabled():
            return original
        return FencedDeletedQuerySet(
            self.model,
            query=original.query,
            using=self._db,
            hints=self._hints,
        )


class GlobalDocumentManager(GlobalManager.from_queryset(FencedGlobalQuerySet)):
    """Preserve global document selection while supplying fenced writes when enabled."""

    def get_queryset(self):
        """Reuse the original selection and database hints, replacing only the queryset write-fencing class when enabled."""
        original = super().get_queryset()
        if not coordination_enabled():
            return original
        return FencedGlobalQuerySet(
            self.model,
            query=original.query,
            using=self._db,
            hints=self._hints,
        )
