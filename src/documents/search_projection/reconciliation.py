"""Bring the revision ledger up to date with every authoritative root."""

from dataclasses import dataclass
from dataclasses import field
from uuid import uuid4

from django.conf import settings
from django.db import transaction

from documents.models import Document
from documents.search_projection.projection import authoritative_reads
from documents.search_projection.recording import append_event
from documents.search_projection_models import SearchProjectionEvent
from documents.search_projection_models import SearchProjectionRoot


@dataclass
class Reconciliation:
    recorded: int = 0
    deleted: int = 0
    unchanged: int = 0
    failed: dict[int, str] = field(default_factory=dict)


def eligible_roots():
    return Document.objects.filter(root_document_id=None)


@authoritative_reads()
def next_roots(after: int, size: int) -> list[int]:
    """The next identities known to Paperless documents or to the ledger."""
    live = eligible_roots().filter(pk__gt=after).order_by("pk")
    known = SearchProjectionRoot.objects.filter(pk__gt=after).order_by("pk")
    return sorted(
        {
            *live.values_list("pk", flat=True)[:size],
            *known.values_list("pk", flat=True)[:size],
        },
    )[:size]


@authoritative_reads()
def reconcile_batch(roots: list[int], result: Reconciliation) -> None:
    """One transaction, locking ledger rows in the same order as lifecycle capture.

    A writer cannot commit a change to a locked root until this batch commits,
    and this batch reads a root only after earlier writers have committed it.
    """
    with transaction.atomic():
        ledger = SearchProjectionRoot.objects.select_for_update()
        for pk in roots:
            ledger.get_or_create(pk=pk)
        live = set(eligible_roots().filter(pk__in=roots).values_list("pk", flat=True))
        known = set(
            SearchProjectionEvent.objects.filter(root_id__in=roots).values_list(
                "root_id",
                flat=True,
            ),
        )
        correlation = uuid4()
        for pk in roots:
            deleted = pk not in live
            if deleted and pk not in known:
                continue  # Search has never heard of this root.
            try:
                with transaction.atomic():
                    appended = append_event(
                        pk,
                        deleted=deleted,
                        using="default",
                        correlation=correlation,
                        skip_unchanged=True,
                    )
            except Exception as error:
                # Only the category: validation messages can quote document data.
                result.failed[pk] = type(error).__name__
                continue
            if not appended:
                result.unchanged += 1
            elif deleted:
                result.deleted += 1
            else:
                result.recorded += 1


def reconcile(batch_size: int = 200) -> Reconciliation:
    """Idempotent and resumable: committed batches stay and unchanged roots add nothing."""
    if not settings.SEARCH_PROJECTION_ENABLED:
        raise RuntimeError("Search reconciliation requires automatic capture")
    if batch_size < 1:
        raise ValueError("The batch size must be positive")
    result = Reconciliation()
    after = 0
    while roots := next_roots(after, batch_size):
        reconcile_batch(roots, result)
        after = roots[-1]
    return result
