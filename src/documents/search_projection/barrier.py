"""Durable pause of publication while Search rebuilds an index generation.

Documents stay writable: new events wait in the delivery store and reach the new
generation after the release.
"""

from uuid import uuid4

from django.db import connection
from django.db import transaction

from documents.search_projection.projection import authoritative_reads
from documents.search_projection_models import SearchPublicationBarrier

LOCK = "paperless.search:publication-barrier"


class BarrierEngaged(Exception):
    pass


def lock_barrier(*, exclusive: bool) -> None:
    """Order claims against engagement until the current transaction ends."""
    if connection.vendor != "postgresql":
        return  # Publication requires PostgreSQL; SQLite only runs tests.
    function = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {function}(hashtextextended(%s, 0))", [LOCK])


@authoritative_reads()
def current() -> SearchPublicationBarrier | None:
    return SearchPublicationBarrier.objects.first()


@transaction.atomic
@authoritative_reads()
def engage() -> SearchPublicationBarrier:
    """Return once no claim can still hand out an event newer than this point.

    The caller owns the pause. An existing one belongs to another operation,
    which may be unresolved, so it is never taken over.
    """
    lock_barrier(exclusive=True)
    if current():
        raise BarrierEngaged("Publication is already paused by another operation")
    return SearchPublicationBarrier.objects.create(id=1, boundary=uuid4())


@transaction.atomic
@authoritative_reads()
def release() -> bool:
    lock_barrier(exclusive=True)
    deleted, _ = SearchPublicationBarrier.objects.all().delete()
    return bool(deleted)
