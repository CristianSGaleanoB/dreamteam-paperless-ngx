from time import monotonic

from django.utils import timezone

from documents.search_projection import delivery
from documents.search_projection import transport
from documents.search_projection.projection import authoritative_reads
from documents.search_projection_models import SearchProjectionEvent


def publish(config, send=transport.send, clock=timezone.now, elapsed=monotonic):
    if config is None:
        return
    delivery.require_autocommit()
    deadline = elapsed() + config.cycle
    for _ in range(config.batch_size):
        if elapsed() >= deadline:
            break
        row = delivery.claim(config, clock)
        if row is None:
            break
        if row.state == delivery.State.BLOCKED:
            continue
        with authoritative_reads():
            envelope = SearchProjectionEvent.objects.values_list(
                "envelope",
                flat=True,
            ).get(pk=row.pk)
        if elapsed() >= deadline or clock() >= row.claim_expires_at:
            # The durable reservation can be reclaimed after expiry.
            break
        try:
            entry_id = send(config, bytes(envelope))
        except transport.TransportFailure as exc:
            delivery.fail(row, exc.code, config, clock)
            if not exc.code.permanent:
                break
        else:
            delivery.confirm(row, entry_id, clock)
