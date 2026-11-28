from uuid import uuid4

from django.apps import apps
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.db.models import QuerySet
from django.db.models.sql import Query
from django.db.models.sql.subqueries import InsertQuery
from django.db.models.sql.subqueries import UpdateQuery
from guardian.models import GroupObjectPermission
from guardian.models import UserObjectPermission

from documents.models import CustomFieldInstance
from documents.models import Document
from documents.models import Note
from documents.search_projection.projection import authoritative_reads
from documents.search_projection.recording import append_event
from documents.search_projection_models import SearchProjectionRoot

# Django field names used by UpdateQuery (FK assignments use field.name).
FIELDS = {
    "documents.document": frozenset(
        [
            "title",
            "content",
            "created",
            "modified",
            "added",
            "original_filename",
            "checksum",
            "page_count",
            "archive_serial_number",
            "correspondent",
            "document_type",
            "storage_path",
            "root_document",
            "version_index",
            "deleted_at",
            "owner",
        ],
    ),
}


# Values are lookup paths from live root documents to changed rows. In
# particular a note or field on a historical version is not root metadata.
MEMBERSHIPS = {
    "documents.correspondent": "correspondent_id",
    "documents.documenttype": "document_type_id",
    "documents.storagepath": "storage_path_id",
    "documents.tag": "tags__pk",
    "documents.note": "notes__pk",
    "auth.user": "notes__user_id",
    "documents.customfield": "custom_fields__field_id",
    "documents.customfieldinstance": "custom_fields__pk",
}
TAG_LINK = Document.tags.through._meta.label_lower
PERMISSION_MODELS = (UserObjectPermission, GroupObjectPermission)
FIELDS.update(
    {
        "documents.correspondent": {"name"},
        "documents.documenttype": {"name"},
        "documents.storagepath": {"name"},
        "documents.tag": {"name"},
        "documents.note": {"created", "note", "user", "document", "deleted_at"},
        "auth.user": {"username"},
        "documents.customfield": {"name", "extra_data", "data_type"},
        "documents.customfieldinstance": {
            "document",
            "field",
            "deleted_at",
            *CustomFieldInstance.TYPE_TO_DATA_STORE_NAME_MAP.values(),
        },
        TAG_LINK: {"document", "tag"},
        "guardian.userobjectpermission": {
            "object_pk",
            "content_type",
            "permission",
            "user",
        },
        "guardian.groupobjectpermission": {
            "object_pk",
            "content_type",
            "permission",
            "group",
        },
    },
)


def tracks(query):
    if query.model._meta.apps is not apps:
        return False  # Historical models used by migrations.
    fields = FIELDS.get(query.model._meta.label_lower)
    if fields is None:
        return False
    if isinstance(query, UpdateQuery):
        if any(field.primary_key for field, _, _ in query.values):
            raise ValueError("Search capture cannot reassign primary keys")
        return any(field.name in fields for field, _, _ in query.values)
    return True


def candidates(model, ids, using):
    """Find affected identities in the current transaction."""
    if not ids:
        return set()
    if model is Document:
        rows = Document.global_objects.using(using).filter(pk__in=ids)
        return {
            parent or pk for pk, parent in rows.values_list("pk", "root_document_id")
        }
    if model in PERMISSION_MODELS:
        document_type = ContentType.objects.db_manager(using).get_for_model(Document)
        values = (
            model.objects.using(using)
            .filter(
                pk__in=ids,
                content_type_id=document_type.pk,
                permission__content_type=document_type,
                permission__codename="view_document",
            )
            .values_list("object_pk", flat=True)
        )
        return {
            int(value)
            for value in values
            if value.isascii() and value.isdigit() and 0 < int(value) <= 2**63 - 1
        }
    roots = Document.objects.using(using).filter(root_document_id=None)
    if model is Document.tags.through:
        document_ids = (
            model.objects.using(using).filter(pk__in=ids).values("document_id")
        )
        roots = roots.filter(pk__in=document_ids)
    else:
        path = MEMBERSHIPS[model._meta.label_lower]
        roots = roots.filter(**{path + "__in": ids})
    return set(roots.values_list("pk", flat=True))


# A metadata writer and a writer attaching a document to that metadata must
# agree on commit order even when they initially discover disjoint roots.
DEPENDENCIES = {
    Document: ("correspondent", "document_type", "storage_path"),
    Document.tags.through: ("tag",),
    Note: ("user",),
    CustomFieldInstance: ("field",),
}
SHARED_ENTITIES = {
    path
    for path in MEMBERSHIPS
    if path
    not in {
        "documents.customfieldinstance",
        "documents.note",
    }
}


def remember_dependencies(connection, model, ids, inserted):
    label = model._meta.label_lower
    if label in SHARED_ENTITIES:
        for pk in ids:
            connection.remember((label, pk), live=True)
    for name in DEPENDENCIES.get(model, ()):
        field = model._meta.get_field(name)
        targets = set(
            model._base_manager.using(connection.alias)
            .filter(pk__in=ids)
            .values_list(field.attname, flat=True),
        )
        targets.update(getattr(obj, field.attname) for obj in inserted)
        for pk in targets - {None}:
            connection.remember((field.related_model._meta.label_lower, pk), live=False)


def coordinate(connection, dependencies):
    if dependencies:
        # Sorted physical keys also order the unlikely hash collisions.
        with connection.cursor() as cursor:
            keys = [f"paperless.search:{label}:{pk}" for label, pk in dependencies]
            cursor.execute(
                "SELECT hashtextextended(k, 0) AS id, bool_or(changed) "
                "FROM unnest(%s::text[], %s::boolean[]) deps(k, changed) "
                "GROUP BY id ORDER BY id",
                [keys, list(dependencies.values())],
            )
            for key, changed in cursor.fetchall():
                if changed:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s::bigint)", [key])
                else:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock_shared(%s::bigint)",
                        [key],
                    )


@authoritative_reads()
def capture_write(compiler, execute, args, kwargs):
    query = compiler.query
    model = query.model
    using = compiler.using
    if isinstance(query, InsertQuery):
        ids = {obj.pk for obj in query.objs if obj.pk is not None}
        if (
            model not in (Document.tags.through, *PERMISSION_MODELS)
            and query.on_conflict
            and any(obj.pk is None for obj in query.objs)
        ):
            raise ValueError("Search capture requires identifiable conflict inserts")
    else:
        selection = QuerySet(model=model, query=query.chain(klass=Query), using=using)
        # Lock the actual target rows before reading their former relationships.
        selection = selection.select_for_update(of=("self",), no_key=True)
        ids = set(selection.order_by("pk").values_list("pk", flat=True))
        query.add_q(Q(pk__in=ids))
    before = candidates(model, ids, using)
    # Through inserts commonly use ON CONFLICT DO NOTHING without RETURNING.
    # Membership is still identifiable by its document FK.
    destinations = set()
    if isinstance(query, InsertQuery):
        if model is Document:
            destinations = {obj.root_document_id for obj in query.objs}
        elif model in (Document.tags.through, CustomFieldInstance, Note):
            destinations = {obj.document_id for obj in query.objs}
        elif model in PERMISSION_MODELS:
            document_type = ContentType.objects.db_manager(using).get_for_model(
                Document,
            )
            view_permission = (
                Permission.objects.using(using)
                .filter(content_type=document_type, codename="view_document")
                .values_list("pk", flat=True)
                .first()
            )
            destinations = {
                int(obj.object_pk)
                for obj in query.objs
                if obj.permission_id == view_permission
                and obj.content_type_id == document_type.pk
                and str(obj.object_pk).isascii()
                and str(obj.object_pk).isdigit()
                and 0 < int(obj.object_pk) <= 2**63 - 1
            }
    elif isinstance(query, UpdateQuery):
        for field, _, value in query.values:
            if field.name in ("root_document", "document") and isinstance(value, int):
                destinations.add(value)
    destinations.discard(None)

    # Remember former root identities, including an already trashed root being
    # purged for the first time. A version cannot supply this evidence.
    former = set()
    if model is Document and ids:
        former = set(
            Document.global_objects.using(using)
            .filter(pk__in=ids, root_document_id=None)
            .values_list("pk", flat=True),
        )
    result = execute(*args, **kwargs)
    if isinstance(query, InsertQuery) and compiler.returning_fields:
        for i, field in enumerate(compiler.returning_fields):
            if field.primary_key:
                ids.update(row[i] for row in result)
    after = candidates(model, ids, using)
    remember_dependencies(
        compiler.connection,
        model,
        ids,
        query.objs if isinstance(query, InsertQuery) else (),
    )
    for pk in before | after | destinations:
        compiler.connection.remember(pk, pk in former)
    return result


@authoritative_reads()
def flush(connection):
    pending = connection.capture_frames[None].copy()
    if not pending:
        return
    alias = connection.alias
    dependencies = {
        key: pending.pop(key) for key in list(pending) if isinstance(key, tuple)
    }
    if connection.vendor == "postgresql":
        # Complete deferred source FK checks before taking outbox locks.
        with connection.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    coordinate(connection, dependencies)
    for (label, pk), changed in dependencies.items():
        if changed:
            for root in candidates(apps.get_model(label), {pk}, alias):
                pending.setdefault(root, False)
    ledger = SearchProjectionRoot.objects.using(alias).select_for_update()
    for pk in sorted(pending):
        ledger.get_or_create(pk=pk)
    live = set(
        Document.objects.using(alias)
        .filter(pk__in=pending, root_document_id=None)
        .values_list("pk", flat=True),
    )
    correlation = uuid4()
    for pk in sorted(pending):
        if pk in live or pending[pk]:
            append_event(
                pk,
                deleted=pk not in live,
                using=alias,
                correlation=correlation,
                skip_unchanged=True,
            )
