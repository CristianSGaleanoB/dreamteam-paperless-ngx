# ruff: noqa: INP001, T201 - standalone development script
"""DEV ONLY: stand-in for the US-047 publisher, which does not exist yet.

Publishes canonical Search events (search-service/docs/interfaces/search) for
current Paperless documents. It is a manual snapshot: no outbox, no retries, no
document versions, and nothing is published when a document changes.

    seed_search_events.py                 upsert every document
    seed_search_events.py --delete 3 4    delete those IDs from the Search index
"""

# Models can only be imported after django.setup().
# ruff: noqa: E402

import argparse
import json
import os
import time
import uuid

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "paperless.settings")
django.setup()

import redis
from django.utils import timezone

from documents.models import Document
from documents.search._backend import _DocumentViewerStream

_BROKER_URL = "redis://search:6379"
_STREAM = "search.indexing.v1"


def publish_upserts(documents) -> int:
    # The viewers a Tantivy rebuild indexes, so that both indexes agree on them
    stream = _DocumentViewerStream(documents, chunk_size=1000)
    return _publish(_envelope("upsert", doc.pk, doc, grant) for doc, grant in stream)


def publish_deletes(document_ids) -> int:
    return _publish(_envelope("delete", doc_id) for doc_id in document_ids)


def _publish(envelopes) -> int:
    count = 0
    with redis.Redis.from_url(_BROKER_URL) as broker:
        for envelope in envelopes:
            broker.xadd(_STREAM, {"envelope": json.dumps(envelope)})
            count += 1
    return count


def _envelope(operation: str, document_id: int, payload_of=None, grant=None) -> dict:
    # A later publication must always win, so the clock is the revision.
    revision = time.time_ns() // 1000
    envelope = {
        "eventId": str(uuid.uuid4()),
        "eventType": f"search.document-{operation}.v1",
        "schemaVersion": "1.0",
        "rootDocumentId": document_id,
        "revision": revision,
        "occurredAt": timezone.now().isoformat(),
        "correlationId": str(uuid.uuid4()),
    }
    if payload_of is not None:
        envelope["payload"] = _projection(payload_of, grant, revision)
    return envelope


def _projection(doc: Document, grant, revision: int) -> dict:
    def name_of(related):
        return None if related is None else related.name

    notes = [
        {"text": note.note, "user": note.user.username if note.user else None}
        for note in doc.notes.all()
    ]
    return {
        "rootDocumentId": doc.pk,
        "revision": revision,
        "ownerId": doc.owner_id,
        "viewerUserIds": grant.viewer_ids,
        "viewerGroupIds": grant.viewer_group_ids,
        "effectiveContentVersionId": None,
        "effectiveContentVersionIndex": None,
        "title": doc.title,
        "effectiveContent": doc.content,
        "originalFilename": doc.original_filename,
        "checksum": doc.checksum,
        "correspondent": name_of(doc.correspondent),
        "documentType": name_of(doc.document_type),
        "storagePath": name_of(doc.storage_path),
        "tags": [tag.name for tag in doc.tags.all()],
        "notes": notes,
        "customFields": [
            {"name": item.field.name, "value": item.value_for_search or ""}
            for item in doc.custom_fields.all()
        ],
        "archiveSerialNumber": doc.archive_serial_number,
        "pageCount": doc.page_count,
        "numNotes": len(notes),
        "created": doc.created.isoformat(),
        "modified": doc.modified.isoformat(),
        "added": doc.added.isoformat(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delete", type=int, nargs="+", metavar="ID")
    args = parser.parse_args()
    if args.delete:
        count = publish_deletes(args.delete)
    else:
        count = publish_upserts(Document.objects.filter(root_document__isnull=True))
    print(f"Published {count} event(s) to {_STREAM}. Indexing is asynchronous.")


if __name__ == "__main__":
    main()
