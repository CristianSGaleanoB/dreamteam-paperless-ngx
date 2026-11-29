import json
from collections.abc import Iterable
from contextlib import contextmanager
from uuid import UUID
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from documents.models import Document
from documents.search_projection.contracts import build_envelope
from documents.search_projection.contracts import positive_int64
from documents.search_projection.projection import authoritative_reads
from documents.search_projection.projection import build_projection
from documents.search_projection_models import SearchProjectionDelivery
from documents.search_projection_models import SearchProjectionEvent
from documents.search_projection_models import SearchProjectionRoot


def stored_envelope(root_id: int, revision: int, *, using: str = "default") -> bytes:
    with authoritative_reads():
        value = (
            SearchProjectionEvent.objects.using(using)
            .values_list("envelope", flat=True)
            .get(root_id=positive_int64(root_id), revision=positive_int64(revision))
        )
    return bytes(value)


@contextmanager
def record_changes(
    *,
    upserts: Iterable[int] = (),
    deletes: Iterable[int] = (),
    using: str = "default",
    correlation_id: UUID | None = None,
):
    """Lock all affected identities, yield to the mutation, then append final events."""
    if settings.SEARCH_PROJECTION_ENABLED:
        raise RuntimeError(
            "Explicit recording requires automatic capture to be disabled",
        )
    upserts = {positive_int64(pk) for pk in upserts}
    deletes = {positive_int64(pk) for pk in deletes}
    if upserts & deletes or not (upserts or deletes):
        raise ValueError("Expected one operation per affected root")
    correlation = uuid4() if correlation_id is None else correlation_id
    roots = sorted(upserts | deletes)
    with transaction.atomic(using=using), authoritative_reads():
        ledger = SearchProjectionRoot.objects.using(using).select_for_update()
        events = SearchProjectionEvent.objects.using(using)
        known_roots = Document.global_objects.using(using).filter(root_document_id=None)
        eligible = Document.objects.using(using).filter(root_document_id=None)
        for pk in roots:
            # Unique PK serializes competing inserts. On conflict get_or_create
            # retries its SELECT FOR UPDATE after the inner savepoint rolls back.
            ledger.get_or_create(root_id=pk)
            if (
                pk in deletes
                and not known_roots.filter(pk=pk).exists()
                and not events.filter(root_id=pk).exists()
            ):
                raise ValueError("Unknown Search root for deletion")
        yield
        for pk in roots:
            deleted = pk in deletes
            if deleted and eligible.filter(pk=pk).exists():
                raise ValueError("Search root is still eligible")
            append_event(pk, deleted=deleted, using=using, correlation=correlation)


def append_event(pk, *, deleted, using, correlation, skip_unchanged=False):
    """Caller owns the ledger row lock and the authoritative transaction.

    Returns whether an event was appended.
    """
    events = SearchProjectionEvent.objects.using(using)
    head = events.filter(root_id=pk).order_by("-revision").first()
    if skip_unchanged and deleted and head and head.deleted:
        return False
    revision = positive_int64((head.revision if head else 0) + 1)
    payload = None if deleted else build_projection(pk, revision, using=using)
    if skip_unchanged and payload is not None and head and not head.deleted:
        previous = json.loads(bytes(head.envelope))["payload"]
        previous["revision"] = revision
        if previous == payload:
            return False
    event_id = uuid4()
    envelope = build_envelope(
        pk,
        revision,
        payload=payload,
        event_id=event_id,
        correlation_id=correlation,
        occurred_at=timezone.now(),
    )
    event = events.create(
        root_id=pk,
        revision=revision,
        deleted=deleted,
        event_id=event_id,
        envelope=envelope,
    )
    SearchProjectionDelivery.objects.using(using).create(event=event)
    return True
