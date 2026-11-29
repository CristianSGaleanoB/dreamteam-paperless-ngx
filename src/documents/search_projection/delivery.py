"""PostgreSQL ownership of committed outbox deliveries."""

from datetime import timedelta
from random import uniform
from uuid import uuid4

from django.db import transaction
from django.db.models import Count
from django.db.models import Min
from django.db.models import Q
from django.utils import timezone

from documents.search_projection import barrier
from documents.search_projection.projection import authoritative_reads
from documents.search_projection_models import SearchProjectionDelivery as Delivery
from documents.search_projection_models import SearchProjectionEvent

State = Delivery.State


def eligible(now):
    return Q(state__in=[State.PENDING, State.FAILED], next_attempt_at__lte=now) | Q(
        state=State.IN_FLIGHT,
        claim_expires_at__lte=now,
    )


def require_autocommit():
    if not transaction.get_autocommit() or transaction.get_connection().in_atomic_block:
        raise RuntimeError("Search publication requires an independent transaction")


@authoritative_reads()
def claim(config, clock=timezone.now):
    require_autocommit()
    with transaction.atomic():
        barrier.lock_barrier(exclusive=False)
        if barrier.current():
            return None
        row = (
            Delivery.objects.select_for_update(skip_locked=True)
            .filter(eligible(clock()))
            .order_by("created_at", "pk")
            .first()
        )
        if row is None:
            return None
        now = clock()
        due = (
            row.claim_expires_at
            if row.state == State.IN_FLIGHT
            else row.next_attempt_at
        )
        if due > now:
            return None
        if row.attempt_count >= config.max_attempts:
            row.state = State.BLOCKED
            row.last_error_code = "attempts_exhausted"
            row.claim_token = row.claim_expires_at = None
        else:
            row.state = State.IN_FLIGHT
            row.attempt_count += 1
            row.claim_token = uuid4()
            row.claim_expires_at = now + timedelta(seconds=config.lease)
        row.save()
        return row


def locked_owner(reservation, clock):
    row = (
        Delivery.objects.select_for_update()
        .filter(
            pk=reservation.pk,
            state=State.IN_FLIGHT,
            claim_token=reservation.claim_token,
        )
        .first()
    )
    if row and row.claim_expires_at > clock():
        return row
    return None


@transaction.atomic
@authoritative_reads()
def confirm(reservation, entry_id, clock=timezone.now):
    row = locked_owner(reservation, clock)
    if row:
        row.state = State.PUBLISHED
        row.stream_entry_id = entry_id
        row.published_at = clock()
        row.last_error_code = ""
        row.claim_token = row.claim_expires_at = None
        row.save()


@transaction.atomic
@authoritative_reads()
def fail(reservation, error, config, clock=timezone.now):
    row = locked_owner(reservation, clock)
    if row:
        row.state = (
            State.BLOCKED
            if error.permanent or row.attempt_count >= config.max_attempts
            else State.FAILED
        )
        row.last_error_code = error.value
        row.claim_token = row.claim_expires_at = None
        delay = min(
            config.max_backoff,
            config.initial_backoff * 2 ** (row.attempt_count - 1),
        )
        row.next_attempt_at = clock() + timedelta(seconds=delay * uniform(0.8, 1.0))
        row.save()


@transaction.atomic
@authoritative_reads()
def recover(event_id):
    row = (
        Delivery.objects.select_for_update()
        .filter(pk=event_id, state=State.BLOCKED)
        .first()
    )
    if row is None:
        return False
    row.prior_attempts += row.attempt_count
    row.attempt_count = 0
    row.state = State.PENDING
    row.next_attempt_at = timezone.now()
    row.last_error_code = ""
    row.save()
    return True


@authoritative_reads()
def status():
    now = timezone.now()
    rows = Delivery.objects
    oldest = rows.exclude(state=State.PUBLISHED).aggregate(oldest=Min("created_at"))[
        "oldest"
    ]
    counts = dict(rows.values_list("state").annotate(total=Count("pk")))
    engaged = barrier.current()
    return {
        "barrier": str(engaged.boundary) if engaged else None,
        "states": {state.value: counts.get(state.value, 0) for state in State},
        "oldest_unpublished_seconds": max(0, (now - oldest).total_seconds())
        if oldest
        else None,
        "expired_claims": rows.filter(
            state=State.IN_FLIGHT,
            claim_expires_at__lte=now,
        ).count(),
        "errors": dict(
            rows.exclude(last_error_code="")
            .values_list("last_error_code")
            .annotate(total=Count("pk")),
        ),
        "missing_deliveries": SearchProjectionEvent.objects.filter(
            searchprojectiondelivery__isnull=True,
        ).count(),
    }
