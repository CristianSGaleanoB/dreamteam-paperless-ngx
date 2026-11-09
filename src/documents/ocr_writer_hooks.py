from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps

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
    @wraps(function)
    def guarded(instance, *args, **kwargs):
        if not coordination_enabled():
            return function(instance, *args, **kwargs)
        ids = [pk for pk in (instance.pk, instance.root_document_id) if pk is not None]
        with writer_scope(ids, kind="document-" + function.__name__):
            return function(instance, *args, **kwargs)

    return guarded


def bulk_writer(function):
    @wraps(function)
    def guarded(doc_ids, *args, **kwargs):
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
    @wraps(function)
    def guarded(view, request, *args, **kwargs):
        if not coordination_enabled():
            return function(view, request, *args, **kwargs)
        document = view.get_object()
        with writer_scope([document.pk], kind="api-" + function.__name__):
            return function(view, request, *args, **kwargs)

    return guarded


def document_id_writer(function):
    @wraps(function)
    def guarded(document_id, *args, **kwargs):
        with writer_scope([document_id], kind="document-worker"):
            return function(document_id, *args, **kwargs)

    return guarded


@contextmanager
def _index_task_scope(document_id, *, kind):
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
    @wraps(function)
    def guarded(self, document_id: int):
        with _index_task_scope(document_id, kind="background-" + function.__name__):
            return function(self, document_id)

    return guarded


def remove_index_task_writer(function):
    @wraps(function)
    def guarded(self, doc_id: int):
        with _index_task_scope(doc_id, kind="background-" + function.__name__):
            return function(self, doc_id)

    return guarded


def bulk_document_task_writer(function):
    @wraps(function)
    def guarded(document_ids):
        if not coordination_enabled():
            return function(document_ids)
        ids = list(document_ids)
        with writer_scope(ids, kind="background-" + function.__name__):
            return function(ids)

    return guarded


@contextmanager
def admin_object_scope(admin, request, object_id, *, delete=False):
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
    @wraps(function)
    def guarded(admin, request, document, *args, **kwargs):
        with writer_scope([document.pk], kind="admin-" + function.__name__):
            return function(admin, request, document, *args, **kwargs)

    return guarded


def admin_queryset_writer(function):
    @wraps(function)
    def guarded(admin, request, queryset, *args, **kwargs):
        if not coordination_enabled():
            return function(admin, request, queryset, *args, **kwargs)
        with writer_scope(
            list(queryset.values_list("pk", flat=True)),
            kind="admin-delete-selection",
        ):
            return function(admin, request, queryset, *args, **kwargs)

    return guarded


def maintenance_guard(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        if coordination_enabled():
            raise CommandError("G1_IMPORT_REQUIRES_DRAINED_MAINTENANCE")
        return function(*args, **kwargs)

    return guarded


def relocation(function):
    @wraps(function)
    def guarded(sender, instance, **kwargs):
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
    if _current.get() is not None:
        raise CoordinationConflict("G1_NESTED_INTAKE")
    store = CoordinationStore()
    token = store.begin_intake()
    with mutation_scope([], kind="legacy-intake", token=token) as scope:
        yield scope
        if not scope.failed:
            store.finish_mutation(token, success=True)


def consumer_writer(function):
    @wraps(function)
    def guarded(consumer, *args, **kwargs):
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
    @wraps(function)
    def guarded(doc_ids=None):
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
    def update(self, **kwargs):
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
        if not coordination_enabled():
            return super().delete(*args, **kwargs)
        with writer_scope(
            list(self.values_list("pk", flat=True)),
            kind="queryset-delete",
        ):
            return super().delete(*args, **kwargs)

    def hard_delete(self, *args, **kwargs):
        if not coordination_enabled():
            return super().hard_delete(*args, **kwargs)
        with writer_scope(
            list(self.values_list("pk", flat=True)),
            kind="queryset-purge",
        ):
            return super().hard_delete(*args, **kwargs)

    def _raw_delete(self, using):
        if not coordination_enabled():
            return super()._raw_delete(using)
        with writer_scope(
            list(self.values_list("pk", flat=True)),
            kind="queryset-raw-delete",
        ):
            return super()._raw_delete(using)

    def bulk_update(self, objs, fields, batch_size=None):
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
    pass


class FencedDeletedQuerySet(FencedQuerySet, DeletedQuerySet):
    pass


class FencedGlobalQuerySet(FencedQuerySet, GlobalQuerySet):
    pass


class DocumentManager(SoftDeleteManager.from_queryset(FencedSoftDeleteQuerySet)):
    def get_queryset(self):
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
    def get_queryset(self):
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
    def get_queryset(self):
        original = super().get_queryset()
        if not coordination_enabled():
            return original
        return FencedGlobalQuerySet(
            self.model,
            query=original.query,
            using=self._db,
            hints=self._hints,
        )
