from contextlib import ExitStack
from contextlib import closing
from contextlib import contextmanager

from cachalot.api import cachalot_disabled
from django.contrib.contenttypes.models import ContentType
from guardian.models import GroupObjectPermission
from guardian.models import UserObjectPermission

from documents.models import Document
from documents.search_projection.contracts import positive_int64
from documents.search_projection.contracts import utc_instant
from documents.search_projection.contracts import validate_projection
from documents.versioning import versions_newest_first


@contextmanager
def authoritative_reads():
    # Unwind cachalot normally even on exceptions: its context manager restores
    # thread-local cache settings after yield, outside a finally block.
    with closing(ExitStack()) as stack:
        stack.enter_context(cachalot_disabled())
        yield


@authoritative_reads()
def build_projection(root_id: int, revision: int, *, using: str = "default") -> dict:
    """Read fresh state. The caller coordinates all writers for a committed snapshot."""
    positive_int64(root_id)
    positive_int64(revision)
    documents = Document.objects.using(using)
    root = documents.select_related(
        "correspondent",
        "storage_path",
        "document_type",
    ).get(pk=root_id, root_document_id=None)
    latest = (
        versions_newest_first(documents.filter(root_document_id=root_id))
        .values("id", "version_index", "content")
        .first()
    )
    if latest is not None and latest["content"] is None:
        latest = None

    notes = [
        {"text": text, "user": user}
        for text, user in root.notes.using(using)
        .order_by("created", "pk")
        .values_list("note", "user__username")
    ]
    custom_fields = []
    for instance in (
        root.custom_fields.using(using)
        .select_related("field")
        .order_by("field_id", "pk")
    ):
        value = instance.value_for_search
        if value is not None:
            custom_fields.append({"name": instance.field.name, "value": value})
    content_type = ContentType.objects.db_manager(using).get_for_model(Document)
    grants = {
        "content_type_id": content_type.pk,
        "permission__content_type_id": content_type.pk,
        "permission__codename": "view_document",
        "object_pk": str(root.pk),
    }
    payload = {
        "rootDocumentId": root.pk,
        "revision": revision,
        "ownerId": root.owner_id,
        "viewerUserIds": sorted(
            set(
                UserObjectPermission.objects.using(using)
                .filter(**grants)
                .values_list("user_id", flat=True),
            ),
        ),
        "viewerGroupIds": sorted(
            set(
                GroupObjectPermission.objects.using(using)
                .filter(**grants)
                .values_list("group_id", flat=True),
            ),
        ),
        "effectiveContentVersionId": latest["id"] if latest else None,
        "effectiveContentVersionIndex": latest["version_index"] if latest else None,
        "effectiveContent": latest["content"] if latest else root.content,
        "title": root.title,
        "originalFilename": root.original_filename,
        "checksum": root.checksum,
        "correspondent": root.correspondent.name if root.correspondent_id else None,
        "documentType": root.document_type.name if root.document_type_id else None,
        "storagePath": root.storage_path.name if root.storage_path_id else None,
        "tags": list(
            root.tags.using(using).order_by("pk").values_list("name", flat=True),
        ),
        "notes": notes,
        "numNotes": len(notes),
        "customFields": custom_fields,
        "archiveSerialNumber": root.archive_serial_number,
        "pageCount": root.page_count,
        "created": root.created.isoformat(),
        "modified": utc_instant(root.modified),
        "added": utc_instant(root.added),
    }
    validate_projection(payload)
    return payload
