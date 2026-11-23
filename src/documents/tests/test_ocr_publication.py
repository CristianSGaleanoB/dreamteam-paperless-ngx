import json
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from uuid import UUID

import pytest
from django.db import OperationalError

from documents.ocr_delivery import DeliveryConflict
from documents.ocr_delivery import DeliveryStore
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_publication import ENVIRONMENT
from documents.ocr_publication import AdmissionRefused
from documents.ocr_publication import OcrPublisher
from documents.ocr_publication import PolicyError
from documents.ocr_publication import PublicationOutcome
from documents.ocr_publication import PublicationPolicy
from documents.ocr_publication import PublicationRejected
from documents.ocr_publication import classify
from documents.ocr_publication import configured_publisher
from documents.tests import test_ocr_delivery as vectors

SYNTHETIC = {
    "maximum_sends": 3,
    "send_timeout_seconds": 2.0,
    "deadline_seconds": 30.0,
    "retry_jitter_caps_seconds": (0.5, 1.5),
    "circuit_failure_threshold": 2,
    "circuit_cooldown_seconds": 60.0,
}

SYNTHETIC_ENVIRONMENT = {
    ENVIRONMENT["maximum_sends"]: "3",
    ENVIRONMENT["send_timeout_seconds"]: "2",
    ENVIRONMENT["deadline_seconds"]: "30",
    ENVIRONMENT["retry_jitter_caps_seconds"]: "0.5,1.5",
    ENVIRONMENT["circuit_failure_threshold"]: "2",
    ENVIRONMENT["circuit_cooldown_seconds"]: "60",
}


class Clock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


class Transport:
    def __init__(self, *steps, on_send=None):
        self.steps = list(steps)
        self.calls = []
        self.on_send = on_send

    def send(self, body, *, timeout):
        self.calls.append((body, timeout))
        if self.on_send is not None:
            self.on_send()
        step = self.steps.pop(0) if self.steps else None
        if step is not None:
            raise step


@pytest.fixture
def environment(monkeypatch):
    for variable in ENVIRONMENT.values():
        monkeypatch.delenv(variable, raising=False)

    def apply(values):
        for variable, value in values.items():
            monkeypatch.setenv(variable, value)

    return apply


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def store():
    return DeliveryStore(vectors.CATALOG)


@pytest.fixture
def request_body():
    return json.dumps(vectors.REQUEST)


@pytest.fixture
def make_publisher(store, clock):
    sleeps = []
    jitters = []

    def sleep(seconds):
        sleeps.append(seconds)
        clock.advance(seconds)

    def jitter(low, high):
        jitters.append((low, high))
        return high

    def make(transport, **overrides):
        publisher = OcrPublisher(
            store,
            transport,
            PublicationPolicy(**{**SYNTHETIC, **overrides}),
            clock=clock,
            sleep=sleep,
            jitter=jitter,
        )
        publisher.sleeps = sleeps
        publisher.jitters = jitters
        return publisher

    return make


def second_request():
    body = dict(vectors.REQUEST)
    body["request_id"] = "20000000-0000-4000-8000-000000000002"
    body["event_id"] = "10000000-0000-4000-8000-000000000002"
    return json.dumps(body)


RECOVERY_OPERATION = UUID("70000000-0000-4000-8000-000000000001")


def recovery_authorization(store, attempt, clock, **overrides):
    return store.authorize_recovery(
        attempt.pk,
        revision=attempt.revision,
        operation_id=RECOVERY_OPERATION,
        **{
            "additional_sends": 2,
            "expires_at": clock() + timedelta(seconds=20),
            "send_timeout_seconds": 2.0,
            "retry_jitter_caps_seconds": (0.5,),
            "now": clock(),
            **overrides,
        },
    )


def exhausted_attempt(make_publisher, request_body):
    publisher = make_publisher(
        Transport(TimeoutError()),
        maximum_sends=1,
        retry_jitter_caps_seconds=(),
    )
    attempt = publisher.admit(request_body, route_revision="synthetic-1")
    publisher.publish(attempt.pk)
    return publisher.store.get(attempt.pk)


@pytest.mark.django_db
def test_local_marker_prevents_ordinary_reservation(store, request_body, clock):
    attempt = store.register(request_body, route_revision="synthetic-1")
    OcrDeliveryAttempt.objects.filter(pk=attempt.pk).update(
        publication_state="held",
        hold_reason="LOCAL_SELECTED",
        recovery_metadata={
            "version": 1,
            "local_selection": {"operation_id": str(RECOVERY_OPERATION), "revision": 0},
        },
    )
    with pytest.raises(DeliveryConflict, match="LOCAL_SELECTED"):
        store.reserve_publication(
            attempt.pk,
            revision=0,
            publisher_token=vectors.TOKEN,
            now=clock(),
        )


@pytest.mark.django_db
def test_recovery_authorization_is_durable_idempotent_and_immutable(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    original_deadline = attempt.publication_deadline
    authorized = recovery_authorization(store, attempt, clock)
    assert authorized.publication_state == "held"
    repeated = recovery_authorization(DeliveryStore(vectors.CATALOG), attempt, clock)
    assert repeated.revision == authorized.revision
    assert repeated.recovery_metadata == authorized.recovery_metadata
    assert repeated.send_count == attempt.send_count
    assert repeated.publication_deadline == original_deadline
    assert repeated.request_body == request_body
    assert repeated.ever_unknown
    with pytest.raises(DeliveryConflict, match="RECOVERY_CONFLICT"):
        recovery_authorization(
            store,
            authorized,
            clock,
            additional_sends=3,
            retry_jitter_caps_seconds=(0.5, 1.0),
        )


@pytest.mark.django_db
def test_recovery_reuses_publisher_and_lifetime_counter(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    authorized = recovery_authorization(store, attempt, clock)
    transport = Transport(TimeoutError(), None)
    restarted = make_publisher(transport, maximum_sends=1, retry_jitter_caps_seconds=())
    assert restarted.resume(limit=10) == {}
    assert (
        restarted.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
        is PublicationOutcome.CONFIRMED
    )
    stored = store.get(attempt.pk)
    assert stored.send_count == 3
    assert stored.ever_unknown and stored.ever_confirmed
    assert stored.recovery_metadata == authorized.recovery_metadata
    assert [body for body, _ in transport.calls] == [request_body, request_body]


@pytest.mark.django_db
def test_recovery_exhaustion_cannot_be_renewed(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    authorized = recovery_authorization(store, attempt, clock)
    transport = Transport(TimeoutError(), TimeoutError(), None)
    publisher = make_publisher(transport)
    assert (
        publisher.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
        is PublicationOutcome.EXHAUSTED
    )
    assert (
        publisher.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
        is PublicationOutcome.EXHAUSTED
    )
    assert len(transport.calls) == 2
    assert store.get(attempt.pk).send_count == 3
    clock.advance(1)
    with pytest.raises(DeliveryConflict, match="RECOVERY_CONFLICT"):
        recovery_authorization(store, store.get(attempt.pk), clock)
    assert store.get(attempt.pk).recovery_metadata == authorized.recovery_metadata


@pytest.mark.django_db
def test_recovery_expiry_does_not_send(make_publisher, store, request_body, clock):
    attempt = exhausted_attempt(make_publisher, request_body)
    recovery_authorization(store, attempt, clock)
    clock.advance(20)
    transport = Transport(None)
    assert (
        make_publisher(transport).recover(attempt.pk, operation_id=RECOVERY_OPERATION)
        is PublicationOutcome.EXHAUSTED
    )
    assert not transport.calls
    assert store.get(attempt.pk).send_count == 1


@pytest.mark.django_db
def test_recovery_receipt_during_send_stops_more_reservations(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    recovery_authorization(store, attempt, clock)
    transport = Transport(
        TimeoutError(),
        on_send=lambda: vectors.receive(store, json.dumps(vectors.COMPLETED)),
    )
    assert (
        make_publisher(transport).recover(attempt.pk, operation_id=RECOVERY_OPERATION)
        is PublicationOutcome.CONFIRMED
    )
    assert len(transport.calls) == 1
    assert store.get(attempt.pk).send_count == 2


@pytest.mark.django_db
def test_recovery_unknown_then_rejected_never_enables_local_selection(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    recovery_authorization(store, attempt, clock)
    publisher = make_publisher(Transport(PublicationRejected("refused")))
    assert (
        publisher.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
        is PublicationOutcome.UNKNOWN
    )
    stored = store.get(attempt.pk)
    result = store.select_local(
        stored.pk,
        revision=stored.revision,
        operation_id=UUID(int=8),
    )
    assert not result.selected
    assert stored.ever_unknown


@pytest.mark.django_db
def test_local_selection_is_durable_and_prevents_recovery(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    selected = store.select_local(
        attempt.pk,
        revision=0,
        operation_id=RECOVERY_OPERATION,
    )
    assert selected.selected and selected.reason == "LOCAL_SELECTED"
    assert (
        DeliveryStore(vectors.CATALOG)
        .select_local(attempt.pk, revision=0, operation_id=RECOVERY_OPERATION)
        .selected
    )
    transport = Transport(None)
    with pytest.raises(DeliveryConflict, match="LOCAL_SELECTED"):
        make_publisher(transport).publish(attempt.pk)
    with pytest.raises(DeliveryConflict, match="LOCAL_SELECTED"):
        recovery_authorization(store, store.get(attempt.pk), clock)
    assert not transport.calls
    assert store.get(attempt.pk).send_count == 0


@pytest.mark.django_db
@pytest.mark.parametrize(
    "metadata",
    [None, [], {"version": 99}, {"version": 1, "recovery": {}}, {"unexpected": True}],
)
def test_invalid_metadata_blocks_sends_and_selection(
    make_publisher,
    store,
    request_body,
    metadata,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    if metadata is None:
        metadata = {"version": True}
    OcrDeliveryAttempt.objects.filter(pk=attempt.pk).update(recovery_metadata=metadata)
    transport = Transport(None)
    with pytest.raises(DeliveryConflict, match="RECOVERY_METADATA_INVALID"):
        make_publisher(transport).publish(attempt.pk)
    with pytest.raises(DeliveryConflict, match="RECOVERY_METADATA_INVALID"):
        store.select_local(attempt.pk, revision=0, operation_id=RECOVERY_OPERATION)
    assert not transport.calls


@pytest.mark.django_db
@pytest.mark.parametrize(
    "overrides",
    [
        {"additional_sends": 0},
        {"additional_sends": True},
        {"additional_sends": 1.5},
        {"send_timeout_seconds": 0},
        {"send_timeout_seconds": float("inf")},
        {"send_timeout_seconds": float("nan")},
        {"retry_jitter_caps_seconds": ()},
        {"retry_jitter_caps_seconds": (-1.0,)},
        {"expires_at": datetime(2026, 1, 1)},
    ],
)
def test_recovery_limits_are_required_and_finite(
    make_publisher,
    store,
    request_body,
    clock,
    overrides,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    with pytest.raises((ValueError, TypeError)):
        recovery_authorization(store, attempt, clock, **overrides)
    assert store.get(attempt.pk).recovery_metadata == {}
    with pytest.raises(TypeError):
        store.authorize_recovery(
            attempt.pk,
            revision=attempt.revision,
            operation_id=RECOVERY_OPERATION,
        )


@pytest.mark.django_db
def test_recovery_rejects_unauthorized_and_changed_operations(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    publisher = make_publisher(Transport(None))
    with pytest.raises(DeliveryConflict, match="RECOVERY_NOT_AUTHORIZED"):
        publisher.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
    authorized = recovery_authorization(store, attempt, clock)
    with pytest.raises(DeliveryConflict, match="RECOVERY_CONTEXT_REQUIRED"):
        publisher.publish(attempt.pk)
    with pytest.raises(DeliveryConflict, match="RECOVERY_CONFLICT"):
        store.authorize_recovery(
            attempt.pk,
            revision=authorized.revision,
            operation_id=UUID(int=9),
            additional_sends=2,
            expires_at=clock() + timedelta(seconds=20),
            send_timeout_seconds=2.0,
            retry_jitter_caps_seconds=(0.5,),
            now=clock(),
        )
    with pytest.raises(DeliveryConflict, match="RECOVERY_CONTEXT_REQUIRED"):
        publisher.recover(attempt.pk, operation_id=UUID(int=9))
    with pytest.raises(DeliveryConflict, match="RECOVERY_CONTEXT_REQUIRED"):
        store.reserve_publication(
            attempt.pk,
            revision=authorized.revision,
            publisher_token=vectors.TOKEN,
        )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "reason",
    ["PUBLICATION_REJECTED", "PUBLICATION_EXHAUSTED", "PUBLICATION_DEADLINE"],
)
def test_recovery_accepts_only_publication_holds(store, request_body, clock, reason):
    attempt = store.register(request_body, route_revision="synthetic-1")
    attempt = store.hold(attempt.pk, revision=0, reason=reason)
    assert recovery_authorization(store, attempt, clock).recovery_metadata


@pytest.mark.django_db
def test_recovery_and_local_selection_preserve_operator_holds(
    store,
    request_body,
    clock,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    attempt = store.hold(attempt.pk, revision=0, reason="RECOVERY_REQUIRED")
    with pytest.raises(DeliveryConflict, match="RECOVERY_NOT_ELIGIBLE"):
        recovery_authorization(store, attempt, clock)
    assert not store.select_local(
        attempt.pk,
        revision=attempt.revision,
        operation_id=RECOVERY_OPERATION,
    ).selected


@pytest.mark.django_db
@pytest.mark.parametrize("quarantine", [False, True])
def test_receipt_before_authorization_prevents_recovery(
    make_publisher,
    store,
    request_body,
    clock,
    quarantine,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    outcome = dict(vectors.COMPLETED)
    if quarantine:
        outcome["correlation_id"] = str(UUID(int=9))
    vectors.receive(store, json.dumps(outcome))
    with pytest.raises(DeliveryConflict, match="RECEIPT_OR_CONFIRMATION"):
        recovery_authorization(store, store.get(attempt.pk), clock)


@pytest.mark.django_db
def test_recovery_reservation_enforces_stored_budget_under_lock(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    authorized = recovery_authorization(
        store,
        attempt,
        clock,
        additional_sends=1,
        retry_jitter_caps_seconds=(),
    )
    reserved = store.reserve_publication(
        attempt.pk,
        revision=authorized.revision,
        publisher_token=vectors.TOKEN,
        now=clock(),
        lease_until=clock() + timedelta(seconds=2),
        recovery_operation_id=RECOVERY_OPERATION,
    )
    clock.advance(3)
    with pytest.raises(DeliveryConflict, match="RECOVERY_EXHAUSTED"):
        store.reserve_publication(
            attempt.pk,
            revision=reserved.revision,
            publisher_token=UUID(int=9),
            now=clock(),
            lease_until=clock() + timedelta(seconds=2),
            recovery_operation_id=RECOVERY_OPERATION,
        )
    assert store.get(attempt.pk).send_count == 2


@pytest.mark.django_db
def test_recovery_restart_consumes_abandoned_reservation(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    recovery_authorization(store, attempt, clock)
    with pytest.raises(KeyboardInterrupt):
        make_publisher(Transport(KeyboardInterrupt())).recover(
            attempt.pk,
            operation_id=RECOVERY_OPERATION,
        )
    stored = store.get(attempt.pk)
    assert stored.send_count == 2
    transport = Transport(None)
    restarted = make_publisher(transport)
    assert (
        restarted.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
        is PublicationOutcome.UNKNOWN
    )
    assert not transport.calls
    clock.advance(3)
    assert (
        restarted.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
        is PublicationOutcome.CONFIRMED
    )
    assert store.get(attempt.pk).send_count == 3
    assert store.get(attempt.pk).recovery_metadata == stored.recovery_metadata


@pytest.mark.django_db
@pytest.mark.parametrize(
    "changes",
    [
        {"send_count": 1},
        {"ever_unknown": True},
        {"ever_confirmed": True, "publication_state": "confirmed"},
        {"publisher_token": vectors.TOKEN},
        {"publisher_expires_at": datetime(2020, 1, 1, tzinfo=UTC)},
        {"publication_state": "rejected"},
    ],
)
def test_local_selection_requires_proof_of_no_reservation(store, request_body, changes):
    attempt = store.register(request_body, route_revision="synthetic-1")
    OcrDeliveryAttempt.objects.filter(pk=attempt.pk).update(**changes)
    result = store.select_local(attempt.pk, revision=0, operation_id=RECOVERY_OPERATION)
    assert not result.selected
    assert store.get(attempt.pk).recovery_metadata == {}


@pytest.mark.django_db
def test_local_selection_cannot_follow_recovery_authorization(
    store,
    request_body,
    clock,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    held = store.hold(attempt.pk, revision=0, reason="PUBLICATION_DEADLINE")
    authorized = recovery_authorization(store, held, clock)
    selected = store.select_local(
        attempt.pk,
        revision=authorized.revision,
        operation_id=UUID(int=9),
    )
    assert not selected.selected and selected.reason == "RECOVERY_AUTHORIZED"


@pytest.mark.django_db
def test_selection_has_no_document_effects_and_late_receipt_cannot_release_it(
    store,
    request_body,
):
    from documents.models import Document

    attempt = store.register(request_body, route_revision="synthetic-1")
    assert store.select_local(
        attempt.pk,
        revision=0,
        operation_id=RECOVERY_OPERATION,
    ).selected
    vectors.receive(store, json.dumps(vectors.COMPLETED))
    repeated = store.select_local(
        attempt.pk,
        revision=0,
        operation_id=RECOVERY_OPERATION,
    )
    assert not repeated.selected
    assert store.get(attempt.pk).publication_state == "held"
    assert not Document.objects.exists()


@pytest.mark.django_db
def test_rejected_hold_never_qualifies_for_initial_local_selection(store, request_body):
    attempt = store.register(request_body, route_revision="synthetic-1")
    attempt = store.hold(attempt.pk, revision=0, reason="PUBLICATION_REJECTED")
    assert not store.select_local(
        attempt.pk,
        revision=attempt.revision,
        operation_id=RECOVERY_OPERATION,
    ).selected


@pytest.mark.django_db
def test_publication_cannot_spin_if_recovery_is_authorized_during_reservation(
    make_publisher,
    store,
    request_body,
    clock,
    monkeypatch,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    reserve = store.reserve_publication
    calls = []

    def conflicting(*args, **kwargs):
        calls.append(True)
        assert len(calls) == 1, "ordinary publisher retried a durable recovery conflict"
        held = store.hold(attempt.pk, revision=0, reason="PUBLICATION_DEADLINE")
        recovery_authorization(store, held, clock)
        stored = store.get(attempt.pk)
        reserve(
            attempt.pk,
            revision=stored.revision,
            publisher_token=vectors.TOKEN,
            recovery_operation_id=RECOVERY_OPERATION,
            now=clock(),
            lease_until=clock() + timedelta(seconds=2),
        )
        raise DeliveryConflict("PUBLICATION_CONFLICT")

    monkeypatch.setattr(store, "reserve_publication", conflicting)
    with pytest.raises(DeliveryConflict, match="RECOVERY_CONTEXT_REQUIRED"):
        make_publisher(Transport(None)).publish(attempt.pk)


@pytest.mark.django_db
def test_duplicate_recovery_authorization_after_send_does_not_replenish(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    expiry = clock() + timedelta(seconds=20)
    recovery_authorization(store, attempt, clock, expires_at=expiry)
    publisher = make_publisher(Transport(PublicationRejected("refused")))
    publisher.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
    stored = store.get(attempt.pk)
    clock.advance(3)
    repeated = recovery_authorization(store, attempt, clock, expires_at=expiry)
    assert repeated.recovery_metadata == stored.recovery_metadata
    assert repeated.send_count == 2
    assert repeated.revision == stored.revision


@pytest.mark.django_db
def test_expired_sender_stays_uncertain_and_late_confirmation_is_fenced(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    reserved = store.reserve_publication(
        attempt.pk,
        revision=0,
        publisher_token=vectors.TOKEN,
        now=clock(),
        lease_until=clock() + timedelta(seconds=2),
    )
    held = store.hold(
        attempt.pk,
        revision=reserved.revision,
        reason="PUBLICATION_DEADLINE",
    )
    with pytest.raises(DeliveryConflict, match="PUBLICATION_IN_FLIGHT"):
        recovery_authorization(store, held, clock)
    assert not store.select_local(
        attempt.pk,
        revision=held.revision,
        operation_id=UUID(int=8),
    ).selected
    clock.advance(3)
    authorized = recovery_authorization(store, held, clock)
    assert authorized.ever_unknown
    with pytest.raises(DeliveryConflict, match="PUBLICATION_CONFLICT"):
        store.record_publication(
            attempt.pk,
            revision=reserved.revision,
            publisher_token=vectors.TOKEN,
            outcome="confirmed",
        )
    transport = Transport(None)
    assert (
        make_publisher(transport).recover(attempt.pk, operation_id=RECOVERY_OPERATION)
        is PublicationOutcome.CONFIRMED
    )
    assert transport.calls[0][0] == request_body


@pytest.mark.django_db
@pytest.mark.parametrize("quarantine", [False, True])
def test_receipt_after_authorization_prevents_first_recovery_send(
    make_publisher,
    store,
    request_body,
    clock,
    quarantine,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    recovery_authorization(store, attempt, clock)
    outcome = dict(vectors.COMPLETED)
    if quarantine:
        outcome["correlation_id"] = str(UUID(int=9))
    vectors.receive(store, json.dumps(outcome))
    transport = Transport(None)
    publisher = make_publisher(transport)
    if quarantine:
        with pytest.raises(DeliveryConflict, match="RECEIPT_OR_CONFIRMATION"):
            publisher.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
    else:
        assert (
            publisher.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
            is PublicationOutcome.CONFIRMED
        )
    assert not transport.calls


@pytest.mark.django_db
def test_local_selection_blocks_quarantine_and_conflicting_selection(
    store,
    request_body,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    outcome = dict(vectors.COMPLETED)
    outcome["correlation_id"] = str(UUID(int=9))
    vectors.receive(store, json.dumps(outcome))
    result = store.select_local(attempt.pk, revision=0, operation_id=RECOVERY_OPERATION)
    assert not result.selected and result.reason == "RECEIPT_EXISTS"
    clean = store.register(second_request(), route_revision="synthetic-1")
    result = store.select_local(clean.pk, revision=0, operation_id=RECOVERY_OPERATION)
    other = store.select_local(
        clean.pk,
        revision=result.revision,
        operation_id=UUID(int=9),
    )
    assert not other.selected and other.reason == "LOCAL_ALREADY_SELECTED"
    with pytest.raises(DeliveryConflict, match="LOCAL_SELECTED"):
        store.hold(clean.pk, revision=result.revision, reason="PUBLICATION_DEADLINE")


@pytest.mark.django_db
def test_recovery_expiry_and_lease_are_checked_at_reservation(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    authorized = recovery_authorization(store, attempt, clock)
    with pytest.raises(ValueError, match="RECOVERY_LEASE_INVALID"):
        store.reserve_publication(
            attempt.pk,
            revision=authorized.revision,
            publisher_token=vectors.TOKEN,
            now=clock(),
            lease_until=clock() + timedelta(seconds=3),
            recovery_operation_id=RECOVERY_OPERATION,
        )
    clock.advance(20)
    with pytest.raises(DeliveryConflict, match="RECOVERY_EXPIRED"):
        store.reserve_publication(
            attempt.pk,
            revision=authorized.revision,
            publisher_token=vectors.TOKEN,
            now=clock(),
            lease_until=clock() + timedelta(seconds=2),
            recovery_operation_id=RECOVERY_OPERATION,
        )
    assert store.get(attempt.pk).send_count == 1


@pytest.mark.django_db
def test_operator_hold_is_not_rewritten_when_recovery_budget_is_spent(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    recovery_authorization(
        store,
        attempt,
        clock,
        additional_sends=1,
        retry_jitter_caps_seconds=(),
    )
    publisher = make_publisher(Transport(TimeoutError()))
    publisher.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
    attempt = store.get(attempt.pk)
    held = store.hold(attempt.pk, revision=attempt.revision, reason="RECOVERY_REQUIRED")
    with pytest.raises(DeliveryConflict, match="RECOVERY_NOT_ELIGIBLE"):
        publisher.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
    assert store.get(attempt.pk).revision == held.revision
    assert store.get(attempt.pk).hold_reason == "RECOVERY_REQUIRED"


@pytest.mark.django_db
def test_recovery_receipt_wins_between_read_and_reservation(
    make_publisher,
    store,
    request_body,
    clock,
    monkeypatch,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    recovery_authorization(store, attempt, clock)
    reserve = store.reserve_publication

    def receive_first(*args, **kwargs):
        vectors.receive(store, json.dumps(vectors.COMPLETED))
        return reserve(*args, **kwargs)

    monkeypatch.setattr(store, "reserve_publication", receive_first)
    transport = Transport(None)
    assert (
        make_publisher(transport).recover(attempt.pk, operation_id=RECOVERY_OPERATION)
        is PublicationOutcome.CONFIRMED
    )
    assert not transport.calls


@pytest.mark.django_db
def test_recovery_lost_ownership_after_send_does_not_retry(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    recovery_authorization(store, attempt, clock)

    def operator_hold():
        attempt = store.get(vectors.REQUEST["request_id"])
        store.hold(attempt.pk, revision=attempt.revision, reason="RECOVERY_REQUIRED")

    transport = Transport(None, on_send=operator_hold)
    with pytest.raises(DeliveryConflict, match="PUBLICATION_CONFLICT"):
        make_publisher(transport).recover(attempt.pk, operation_id=RECOVERY_OPERATION)
    stored = store.get(attempt.pk)
    assert stored.send_count == 2 and stored.ever_unknown
    assert stored.hold_reason == "RECOVERY_REQUIRED"
    assert len(transport.calls) == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change",
    [
        {"operation_id": "invalid"},
        {"revision": -1},
        {"revision": 100},
        {"starting_send_count": 100},
        {"additional_sends": 0},
        {"expires_at": "invalid"},
        {"send_timeout_seconds": -1},
        {"retry_jitter_caps_seconds": []},
        {"original_hold": "RECOVERY_REQUIRED"},
    ],
)
def test_corrupted_recovery_authorization_fails_closed(
    make_publisher,
    store,
    request_body,
    clock,
    change,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    authorized = recovery_authorization(store, attempt, clock)
    metadata = authorized.recovery_metadata
    metadata["recovery"].update(change)
    OcrDeliveryAttempt.objects.filter(pk=attempt.pk).update(recovery_metadata=metadata)
    transport = Transport(None)
    with pytest.raises(DeliveryConflict, match="RECOVERY_METADATA_INVALID"):
        make_publisher(transport).recover(attempt.pk, operation_id=RECOVERY_OPERATION)
    assert not transport.calls
    assert store.get(attempt.pk).send_count == 1


@pytest.mark.django_db
@pytest.mark.parametrize(
    "local",
    [
        {"operation_id": "invalid", "revision": 0},
        {"operation_id": str(RECOVERY_OPERATION), "revision": -1},
    ],
)
def test_corrupted_local_selection_fails_closed(store, request_body, local):
    attempt = store.register(request_body, route_revision="synthetic-1")
    OcrDeliveryAttempt.objects.filter(pk=attempt.pk).update(
        recovery_metadata={"version": 1, "local_selection": local},
    )
    with pytest.raises(DeliveryConflict, match="RECOVERY_METADATA_INVALID"):
        store.select_local(attempt.pk, revision=0, operation_id=RECOVERY_OPERATION)


@pytest.mark.django_db
def test_recovery_authorization_rejects_expiry_and_stale_revisions(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = exhausted_attempt(make_publisher, request_body)
    with pytest.raises(ValueError, match="RECOVERY_EXPIRY_INVALID"):
        recovery_authorization(store, attempt, clock, expires_at=clock())
    outdated = store.get(attempt.pk)
    attempt = store.hold(
        attempt.pk,
        revision=attempt.revision,
        reason="PUBLICATION_DEADLINE",
    )
    with pytest.raises(DeliveryConflict, match="PUBLICATION_CONFLICT"):
        recovery_authorization(store, outdated, clock)
    recovery_authorization(store, attempt, clock)
    with pytest.raises(DeliveryConflict, match="PUBLICATION_CONFLICT"):
        recovery_authorization(store, outdated, clock)


@pytest.mark.django_db
def test_local_selection_rejects_stale_revisions(store, request_body):
    attempt = store.register(request_body, route_revision="synthetic-1")
    held = store.hold(attempt.pk, revision=0, reason="PUBLICATION_DEADLINE")
    with pytest.raises(DeliveryConflict, match="PUBLICATION_CONFLICT"):
        store.select_local(attempt.pk, revision=0, operation_id=RECOVERY_OPERATION)
    store.select_local(
        attempt.pk,
        revision=held.revision,
        operation_id=RECOVERY_OPERATION,
    )
    with pytest.raises(DeliveryConflict, match="PUBLICATION_CONFLICT"):
        store.select_local(attempt.pk, revision=0, operation_id=RECOVERY_OPERATION)


@pytest.mark.django_db
@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("delay", ["lock_wait", "expired_after_commit"])
@pytest.mark.parametrize("window_seconds", [2.0, 20.0])
def test_send_uses_only_time_remaining_after_reservation(
    make_publisher,
    store,
    request_body,
    clock,
    monkeypatch,
    recovery,
    delay,
    window_seconds,
):
    if recovery:
        attempt = exhausted_attempt(make_publisher, request_body)
        recovery_authorization(
            store,
            attempt,
            clock,
            expires_at=clock() + timedelta(seconds=window_seconds),
        )
    else:
        attempt = store.register(request_body, route_revision="synthetic-1")
    reserve = store.reserve_publication

    def delayed_reservation(*args, **kwargs):
        if delay == "lock_wait":
            clock.advance(1)
        reserved = reserve(*args, **kwargs)
        if delay == "expired_after_commit":
            clock.advance(3)
        return reserved

    monkeypatch.setattr(store, "reserve_publication", delayed_reservation)
    transport = Transport(None)
    publisher = make_publisher(transport, deadline_seconds=window_seconds)
    result = (
        publisher.recover(attempt.pk, operation_id=RECOVERY_OPERATION)
        if recovery
        else publisher.publish(attempt.pk)
    )
    if delay == "lock_wait":
        assert result is PublicationOutcome.CONFIRMED
        assert transport.calls == [(request_body, 1.0)]
    else:
        assert result is PublicationOutcome.EXHAUSTED
        assert transport.calls == []
        assert store.get(attempt.pk).hold_reason == "PUBLICATION_DEADLINE"
    assert store.get(attempt.pk).send_count == (2 if recovery else 1)


def test_complete_environment_builds_the_exact_policy(environment):
    environment(SYNTHETIC_ENVIRONMENT)
    policy = PublicationPolicy.from_environment()
    assert policy == PublicationPolicy(**SYNTHETIC)
    assert policy.retries == 2


def test_missing_configuration_leaves_publisher_inactive(store, environment, caplog):
    assert configured_publisher(store, Transport()) is None
    assert "PUBLICATION_POLICY_MISSING" in caplog.text


@pytest.mark.parametrize("name", sorted(ENVIRONMENT.values()))
def test_any_missing_setting_leaves_publisher_inactive(
    store,
    environment,
    name,
    caplog,
):
    environment({k: v for k, v in SYNTHETIC_ENVIRONMENT.items() if k != name})
    assert configured_publisher(store, Transport()) is None
    assert "PUBLICATION_POLICY_INCOMPLETE" in caplog.text


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("maximum_sends", "0"),
        ("maximum_sends", "-1"),
        ("maximum_sends", "2.5"),
        ("maximum_sends", "three"),
        ("send_timeout_seconds", "0"),
        ("send_timeout_seconds", "nan"),
        ("send_timeout_seconds", "inf"),
        ("send_timeout_seconds", "31"),
        ("deadline_seconds", "-5"),
        ("retry_jitter_caps_seconds", "0.5"),
        ("retry_jitter_caps_seconds", "0.5,1.5,2.5"),
        ("retry_jitter_caps_seconds", "0.5,-1"),
        ("retry_jitter_caps_seconds", "0.5,"),
        ("circuit_failure_threshold", "0"),
        ("circuit_cooldown_seconds", "0"),
        ("circuit_cooldown_seconds", ""),
    ],
)
def test_invalid_setting_leaves_publisher_inactive(
    store,
    environment,
    field,
    value,
    caplog,
):
    environment({**SYNTHETIC_ENVIRONMENT, ENVIRONMENT[field]: value})
    with pytest.raises(PolicyError, match="PUBLICATION_POLICY_INVALID"):
        PublicationPolicy.from_environment()
    assert configured_publisher(store, Transport()) is None
    assert "PUBLICATION_POLICY_INVALID" in caplog.text


def test_policy_has_no_defaults_and_validates_direct_construction():
    with pytest.raises(TypeError):
        PublicationPolicy()
    with pytest.raises(PolicyError):
        PublicationPolicy(**{**SYNTHETIC, "maximum_sends": True})


def test_single_send_policy_requires_an_explicit_empty_retry_list(environment):
    environment(
        {
            **SYNTHETIC_ENVIRONMENT,
            ENVIRONMENT["maximum_sends"]: "1",
            ENVIRONMENT["retry_jitter_caps_seconds"]: "",
        },
    )
    policy = PublicationPolicy.from_environment()
    assert (policy.maximum_sends, policy.retries) == (1, 0)


def test_complete_configuration_builds_an_inert_publisher(store, environment):
    environment(SYNTHETIC_ENVIRONMENT)
    transport = Transport()
    publisher = configured_publisher(store, transport)
    assert isinstance(publisher, OcrPublisher)
    assert transport.calls == []


@pytest.mark.django_db
def test_confirmed_send_uses_stored_bytes_and_identity(make_publisher, request_body):
    transport = Transport(None)
    publisher = make_publisher(transport)
    attempt = publisher.admit(request_body, route_revision="synthetic-1")
    assert publisher.publish(attempt.pk) is PublicationOutcome.CONFIRMED
    assert transport.calls == [(request_body, 2.0)]
    stored = OcrDeliveryAttempt.objects.get()
    assert str(stored.request_id) == vectors.REQUEST["request_id"]
    assert (stored.publication_state, stored.send_count) == ("confirmed", 1)
    assert stored.publisher_token is None


@pytest.mark.django_db
def test_maximum_sends_counts_total_sends_not_retries(make_publisher, request_body):
    transport = Transport(TimeoutError(), TimeoutError(), TimeoutError(), None)
    publisher = make_publisher(transport)
    attempt = publisher.admit(request_body, route_revision="synthetic-1")
    assert publisher.publish(attempt.pk) is PublicationOutcome.EXHAUSTED
    assert len(transport.calls) == 3
    assert {body for body, _ in transport.calls} == {request_body}
    assert publisher.jitters == [(0, 0.5), (0, 1.5)]
    stored = OcrDeliveryAttempt.objects.get()
    assert (stored.publication_state, stored.hold_reason) == (
        "held",
        "PUBLICATION_EXHAUSTED",
    )
    assert (stored.send_count, stored.ever_unknown) == (3, True)


@pytest.mark.django_db
def test_single_send_policy_never_retries(make_publisher, request_body):
    transport = Transport(ConnectionError())
    publisher = make_publisher(
        transport,
        maximum_sends=1,
        retry_jitter_caps_seconds=(),
    )
    attempt = publisher.admit(request_body, route_revision="synthetic-1")
    assert publisher.publish(attempt.pk) is PublicationOutcome.EXHAUSTED
    assert len(transport.calls) == 1
    assert publisher.sleeps == []


@pytest.mark.django_db
def test_unknown_send_is_retried_with_identical_bytes(make_publisher, request_body):
    transport = Transport(OSError("connection reset"), None)
    publisher = make_publisher(transport)
    attempt = publisher.admit(request_body, route_revision="synthetic-1")
    assert publisher.publish(attempt.pk) is PublicationOutcome.CONFIRMED
    assert [body for body, _ in transport.calls] == [request_body, request_body]
    stored = OcrDeliveryAttempt.objects.get()
    assert (stored.send_count, stored.ever_unknown) == (2, True)


@pytest.mark.django_db
def test_clean_rejection_stops_without_retry(make_publisher, request_body):
    transport = Transport(PublicationRejected("refused"), None)
    publisher = make_publisher(transport)
    attempt = publisher.admit(request_body, route_revision="synthetic-1")
    assert publisher.publish(attempt.pk) is PublicationOutcome.REJECTED
    assert len(transport.calls) == 1
    stored = OcrDeliveryAttempt.objects.get()
    assert (stored.publication_state, stored.hold_reason) == (
        "held",
        "PUBLICATION_REJECTED",
    )
    assert stored.ever_unknown is False


@pytest.mark.django_db
def test_rejection_after_unknown_stays_uncertain(make_publisher, request_body):
    transport = Transport(TimeoutError(), PublicationRejected("refused"))
    publisher = make_publisher(transport)
    attempt = publisher.admit(request_body, route_revision="synthetic-1")
    assert publisher.publish(attempt.pk) is PublicationOutcome.UNKNOWN
    assert len(transport.calls) == 2
    stored = OcrDeliveryAttempt.objects.get()
    assert stored.publication_state == "held"
    assert stored.ever_unknown is True
    assert classify(stored) is PublicationOutcome.UNKNOWN


@pytest.mark.django_db
def test_send_timeout_is_capped_by_the_remaining_deadline(
    make_publisher,
    request_body,
    clock,
):
    def slow():
        clock.advance(5)

    transport = Transport(TimeoutError(), TimeoutError(), on_send=slow)
    publisher = make_publisher(transport, deadline_seconds=7.0)
    attempt = publisher.admit(request_body, route_revision="synthetic-1")
    assert publisher.publish(attempt.pk) is PublicationOutcome.EXHAUSTED
    assert [timeout for _, timeout in transport.calls] == [2.0, 1.5]
    stored = OcrDeliveryAttempt.objects.get()
    assert stored.hold_reason == "PUBLICATION_DEADLINE"
    assert stored.publication_deadline == datetime(2026, 1, 1, 0, 0, 7, tzinfo=UTC)


@pytest.mark.django_db
def test_backoff_never_sleeps_past_the_deadline(make_publisher, request_body, clock):
    def slow():
        clock.advance(6.8)

    transport = Transport(TimeoutError(), on_send=slow)
    publisher = make_publisher(transport, deadline_seconds=7.0)
    attempt = publisher.admit(request_body, route_revision="synthetic-1")
    assert publisher.publish(attempt.pk) is PublicationOutcome.EXHAUSTED
    assert publisher.sleeps == [pytest.approx(0.2)]
    assert len(transport.calls) == 1
    assert OcrDeliveryAttempt.objects.get().hold_reason == "PUBLICATION_DEADLINE"


@pytest.mark.django_db
def test_receipt_racing_a_send_is_not_regressed(
    make_publisher,
    store,
    request_body,
):
    outcome = json.dumps(vectors.COMPLETED)

    def receipt_arrives():
        vectors.receive(store, outcome)

    transport = Transport(TimeoutError(), on_send=receipt_arrives)
    publisher = make_publisher(transport)
    attempt = publisher.admit(request_body, route_revision="synthetic-1")
    assert publisher.publish(attempt.pk) is PublicationOutcome.CONFIRMED
    assert len(transport.calls) == 1
    assert OcrDeliveryAttempt.objects.get().publication_state == "confirmed"


@pytest.mark.django_db
def test_corrupt_intent_is_never_sent(make_publisher, request_body):
    transport = Transport(None)
    publisher = make_publisher(transport)
    attempt = publisher.admit(request_body, route_revision="synthetic-1")
    OcrDeliveryAttempt.objects.filter(pk=attempt.pk).update(
        request_fingerprint="0" * 64,
    )
    with pytest.raises(DeliveryConflict, match="INTENT_CORRUPT"):
        publisher.publish(attempt.pk)
    assert transport.calls == []
    assert OcrDeliveryAttempt.objects.get().send_count == 0


@pytest.mark.django_db
def test_failed_state_write_after_send_stays_conservative(
    make_publisher,
    store,
    request_body,
    monkeypatch,
):
    transport = Transport(None)
    publisher = make_publisher(transport)
    attempt = publisher.admit(request_body, route_revision="synthetic-1")

    def unavailable(*args, **kwargs):
        raise OperationalError("injected database unavailable")

    monkeypatch.setattr(store, "record_publication", unavailable)
    with pytest.raises(OperationalError):
        publisher.publish(attempt.pk)
    stored = OcrDeliveryAttempt.objects.get()
    assert (stored.publication_state, stored.send_count) == ("unknown", 1)


@pytest.mark.django_db
def test_crash_after_reservation_consumes_budget_and_resumes(
    make_publisher,
    request_body,
    clock,
):
    crashing = make_publisher(Transport(KeyboardInterrupt()))
    attempt = crashing.admit(request_body, route_revision="synthetic-1")
    with pytest.raises(KeyboardInterrupt):
        crashing.publish(attempt.pk)
    stored = OcrDeliveryAttempt.objects.get()
    assert (stored.publication_state, stored.send_count) == ("unknown", 1)
    deadline = stored.publication_deadline

    clock.advance(3)
    transport = Transport(None)
    restarted = make_publisher(transport)
    assert restarted.resume(limit=5) == {
        UUID(vectors.REQUEST["request_id"]): PublicationOutcome.CONFIRMED,
    }
    assert transport.calls == [(request_body, 2.0)]
    stored.refresh_from_db()
    assert (stored.send_count, stored.ever_unknown) == (2, True)
    assert stored.publication_deadline == deadline


@pytest.mark.django_db
def test_resume_holds_spent_budget_without_sending(make_publisher, request_body):
    crashing = make_publisher(
        Transport(KeyboardInterrupt()),
        maximum_sends=1,
        retry_jitter_caps_seconds=(),
    )
    attempt = crashing.admit(request_body, route_revision="synthetic-1")
    with pytest.raises(KeyboardInterrupt):
        crashing.publish(attempt.pk)
    transport = Transport(None)
    restarted = make_publisher(
        transport,
        maximum_sends=1,
        retry_jitter_caps_seconds=(),
    )
    assert restarted.resume(limit=5) == {attempt.pk: PublicationOutcome.EXHAUSTED}
    assert transport.calls == []
    assert make_publisher(Transport(None)).resume(limit=5) == {}


@pytest.mark.django_db
def test_resume_holds_a_rejection_left_unheld_by_a_crash(
    make_publisher,
    store,
    request_body,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    store.reserve_publication(attempt.pk, revision=0, publisher_token=vectors.TOKEN)
    store.record_publication(
        attempt.pk,
        revision=1,
        publisher_token=vectors.TOKEN,
        outcome="rejected",
    )
    transport = Transport(None)
    assert make_publisher(transport).resume(limit=5) == {
        attempt.pk: PublicationOutcome.REJECTED,
    }
    assert transport.calls == []


@pytest.mark.django_db
def test_resume_is_bounded_and_skips_settled_attempts(make_publisher, request_body):
    publisher = make_publisher(Transport(None))
    first = publisher.admit(request_body, route_revision="synthetic-1")
    publisher.publish(first.pk)
    second = publisher.admit(second_request(), route_revision="synthetic-1")
    transport = Transport(None, None)
    assert make_publisher(transport).resume(limit=1) == {
        second.pk: PublicationOutcome.CONFIRMED,
    }
    assert len(transport.calls) == 1
    with pytest.raises(ValueError, match="BATCH_LIMIT"):
        publisher.resume(limit=0)


@pytest.mark.django_db
def test_circuit_opens_after_consecutive_failures_and_refuses_admission(
    make_publisher,
    request_body,
):
    publisher = make_publisher(
        Transport(PublicationRejected("x"), PublicationRejected("x")),
    )
    first = publisher.admit(request_body, route_revision="synthetic-1")
    publisher.publish(first.pk)
    second = publisher.admit(second_request(), route_revision="synthetic-1")
    publisher.publish(second.pk)
    third = dict(vectors.REQUEST)
    third["request_id"] = "20000000-0000-4000-8000-000000000003"
    third["event_id"] = "10000000-0000-4000-8000-000000000003"
    with pytest.raises(AdmissionRefused, match="ADMISSION_CIRCUIT_OPEN"):
        publisher.admit(json.dumps(third), route_revision="synthetic-1")
    assert OcrDeliveryAttempt.objects.count() == 2


@pytest.mark.django_db
def test_confirmation_resets_the_failure_count(make_publisher, request_body):
    publisher = make_publisher(Transport(PublicationRejected("x"), None))
    first = publisher.admit(request_body, route_revision="synthetic-1")
    publisher.publish(first.pk)
    second = publisher.admit(second_request(), route_revision="synthetic-1")
    publisher.publish(second.pk)
    publisher.circuit.record(UUID(int=9), PublicationOutcome.REJECTED)
    third = dict(vectors.REQUEST)
    third["request_id"] = "20000000-0000-4000-8000-000000000003"
    third["event_id"] = "10000000-0000-4000-8000-000000000003"
    publisher.admit(json.dumps(third), route_revision="synthetic-1")


@pytest.mark.django_db
def test_open_circuit_still_publishes_outstanding_attempts(
    make_publisher,
    store,
    request_body,
):
    outstanding = store.register(second_request(), route_revision="synthetic-1")
    publisher = make_publisher(Transport(None))
    publisher.circuit.record(UUID(int=1), PublicationOutcome.UNKNOWN)
    publisher.circuit.record(UUID(int=2), PublicationOutcome.UNKNOWN)
    with pytest.raises(AdmissionRefused):
        publisher.admit(request_body, route_revision="synthetic-1")
    assert publisher.publish(outstanding.pk) is PublicationOutcome.CONFIRMED


@pytest.mark.django_db
def test_cooldown_allows_exactly_one_probe(make_publisher, request_body, clock):
    publisher = make_publisher(Transport(None))
    publisher.circuit.record(UUID(int=1), PublicationOutcome.EXHAUSTED)
    publisher.circuit.record(UUID(int=2), PublicationOutcome.EXHAUSTED)
    clock.advance(59)
    with pytest.raises(AdmissionRefused):
        publisher.admit(request_body, route_revision="synthetic-1")
    clock.advance(1)
    probe = publisher.admit(request_body, route_revision="synthetic-1")
    with pytest.raises(AdmissionRefused):
        publisher.admit(second_request(), route_revision="synthetic-1")
    publisher.circuit.record(UUID(int=3), PublicationOutcome.CONFIRMED)
    with pytest.raises(AdmissionRefused):
        publisher.admit(second_request(), route_revision="synthetic-1")
    assert publisher.publish(probe.pk) is PublicationOutcome.CONFIRMED
    publisher.admit(second_request(), route_revision="synthetic-1")


@pytest.mark.django_db
def test_failed_probe_reopens_for_a_full_cooldown(make_publisher, request_body, clock):
    publisher = make_publisher(Transport(PublicationRejected("x")))
    publisher.circuit.record(UUID(int=1), PublicationOutcome.UNKNOWN)
    publisher.circuit.record(UUID(int=2), PublicationOutcome.UNKNOWN)
    clock.advance(60)
    probe = publisher.admit(request_body, route_revision="synthetic-1")
    assert publisher.publish(probe.pk) is PublicationOutcome.REJECTED
    clock.advance(59)
    with pytest.raises(AdmissionRefused):
        publisher.admit(second_request(), route_revision="synthetic-1")
    clock.advance(1)
    publisher.admit(second_request(), route_revision="synthetic-1")


@pytest.mark.django_db
def test_failed_probe_registration_releases_the_probe_slot(
    make_publisher,
    store,
    request_body,
    clock,
):
    store.register(request_body, route_revision="synthetic-1")
    publisher = make_publisher(Transport(None))
    publisher.circuit.record(UUID(int=1), PublicationOutcome.UNKNOWN)
    publisher.circuit.record(UUID(int=2), PublicationOutcome.UNKNOWN)
    clock.advance(60)
    with pytest.raises(DeliveryConflict):
        publisher.admit(request_body, route_revision="other-route")
    publisher.admit(second_request(), route_revision="synthetic-1")


@pytest.mark.django_db
def test_confirmed_probe_does_not_settle_older_uncertain_attempts(
    make_publisher,
    request_body,
    clock,
):
    publisher = make_publisher(
        Transport(TimeoutError(), TimeoutError(), TimeoutError(), None),
        circuit_failure_threshold=1,
    )
    old = publisher.admit(request_body, route_revision="synthetic-1")
    assert publisher.publish(old.pk) is PublicationOutcome.EXHAUSTED
    clock.advance(60)
    probe = publisher.admit(second_request(), route_revision="synthetic-1")
    assert publisher.publish(probe.pk) is PublicationOutcome.CONFIRMED
    old.refresh_from_db()
    assert old.publication_state == "held"
    assert classify(old) is PublicationOutcome.EXHAUSTED


@pytest.mark.django_db
def test_second_publisher_cannot_take_over_a_live_send(make_publisher, request_body):
    competitor_results = []
    competitor_transport = Transport(None)

    def competitor_runs_mid_send():
        competitor = make_publisher(competitor_transport)
        competitor_results.append(competitor.publish(attempt.pk))

    owner_transport = Transport(None, on_send=competitor_runs_mid_send)
    owner = make_publisher(owner_transport)
    attempt = owner.admit(request_body, route_revision="synthetic-1")
    assert owner.publish(attempt.pk) is PublicationOutcome.CONFIRMED
    assert competitor_results == [PublicationOutcome.UNKNOWN]
    assert competitor_transport.calls == []
    stored = OcrDeliveryAttempt.objects.get()
    assert (stored.publication_state, stored.send_count) == ("confirmed", 1)


@pytest.mark.django_db
def test_live_send_is_not_counted_as_a_circuit_failure(make_publisher, request_body):
    competitor = make_publisher(Transport(None), circuit_failure_threshold=1)

    def competitor_runs_mid_send():
        competitor.publish(attempt.pk)

    owner = make_publisher(Transport(None, on_send=competitor_runs_mid_send))
    attempt = owner.admit(request_body, route_revision="synthetic-1")
    owner.publish(attempt.pk)
    competitor.admit(second_request(), route_revision="synthetic-1")


@pytest.mark.django_db
def test_crashed_reservation_is_resumed_only_after_its_lease(
    make_publisher,
    request_body,
    clock,
):
    crashing = make_publisher(Transport(KeyboardInterrupt()))
    attempt = crashing.admit(request_body, route_revision="synthetic-1")
    with pytest.raises(KeyboardInterrupt):
        crashing.publish(attempt.pk)
    stored = OcrDeliveryAttempt.objects.get()
    assert stored.publisher_expires_at == clock.now + timedelta(seconds=2)

    early = Transport(None)
    assert make_publisher(early).resume(limit=5) == {
        attempt.pk: PublicationOutcome.UNKNOWN,
    }
    assert early.calls == []
    clock.advance(2)
    late = Transport(None)
    assert make_publisher(late).resume(limit=5) == {
        attempt.pk: PublicationOutcome.CONFIRMED,
    }
    assert len(late.calls) == 1


@pytest.mark.django_db
def test_store_refuses_reservation_during_a_live_lease(store, request_body, clock):
    attempt = store.register(request_body, route_revision="synthetic-1")
    store.reserve_publication(
        attempt.pk,
        revision=0,
        publisher_token=vectors.TOKEN,
        lease_until=clock.now + timedelta(seconds=2),
        now=clock.now,
    )
    with pytest.raises(DeliveryConflict, match="PUBLICATION_IN_FLIGHT"):
        store.reserve_publication(
            attempt.pk,
            revision=1,
            publisher_token=UUID(int=7),
            lease_until=clock.now + timedelta(seconds=2),
            now=clock.now + timedelta(seconds=1),
        )
    assert store.get(attempt.pk).send_count == 1


@pytest.mark.django_db
def test_classification_reads_each_durable_state(store, request_body):
    attempt = store.register(request_body, route_revision="synthetic-1")
    assert classify(attempt) is PublicationOutcome.PENDING
    attempt = store.reserve_publication(
        attempt.pk,
        revision=0,
        publisher_token=vectors.TOKEN,
    )
    assert classify(attempt) is PublicationOutcome.UNKNOWN
    second = store.register(second_request(), route_revision="synthetic-1")
    store.reserve_publication(second.pk, revision=0, publisher_token=vectors.TOKEN)
    second = store.record_publication(
        second.pk,
        revision=1,
        publisher_token=vectors.TOKEN,
        outcome="rejected",
    )
    assert classify(second) is PublicationOutcome.REJECTED
    held = store.hold(attempt.pk, revision=attempt.revision, reason="OPERATOR_REVIEW")
    assert classify(held) is PublicationOutcome.HELD


@pytest.mark.django_db
def test_operator_hold_is_reported_and_never_sent(make_publisher, store, request_body):
    attempt = store.register(request_body, route_revision="synthetic-1")
    store.hold(attempt.pk, revision=0, reason="OPERATOR_REVIEW")
    transport = Transport(None)
    assert make_publisher(transport).publish(attempt.pk) is PublicationOutcome.HELD
    assert transport.calls == []


@pytest.mark.django_db
def test_hold_racing_a_reservation_wins_without_a_send(
    make_publisher,
    store,
    request_body,
    monkeypatch,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    reserve = store.reserve_publication

    def operator_holds_first(request_id, **kwargs):
        store.hold(request_id, revision=kwargs["revision"], reason="OPERATOR_REVIEW")
        return reserve(request_id, **kwargs)

    monkeypatch.setattr(store, "reserve_publication", operator_holds_first)
    transport = Transport(None)
    assert make_publisher(transport).publish(attempt.pk) is PublicationOutcome.HELD
    assert transport.calls == []
    assert OcrDeliveryAttempt.objects.get().send_count == 0


@pytest.mark.django_db
def test_receipt_racing_a_hold_is_not_regressed(
    make_publisher,
    store,
    request_body,
    monkeypatch,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    store.reserve_publication(attempt.pk, revision=0, publisher_token=vectors.TOKEN)
    store.record_publication(
        attempt.pk,
        revision=1,
        publisher_token=vectors.TOKEN,
        outcome="rejected",
    )
    hold = store.hold

    def receipt_arrives_first(request_id, **kwargs):
        vectors.receive(store, json.dumps(vectors.COMPLETED))
        return hold(request_id, **kwargs)

    monkeypatch.setattr(store, "hold", receipt_arrives_first)
    assert make_publisher(Transport(None)).publish(attempt.pk) is (
        PublicationOutcome.CONFIRMED
    )
    stored = OcrDeliveryAttempt.objects.get()
    assert (stored.publication_state, stored.hold_reason) == ("confirmed", "")


@pytest.mark.django_db
def test_failed_ordinary_admission_leaves_the_circuit_closed(
    make_publisher,
    store,
    request_body,
):
    store.register(request_body, route_revision="synthetic-1")
    publisher = make_publisher(Transport(None))
    with pytest.raises(DeliveryConflict, match="REQUEST_CONFLICT"):
        publisher.admit(request_body, route_revision="other-route")
    assert publisher.admit(second_request(), route_revision="synthetic-1")


@pytest.mark.django_db
def test_reservation_without_a_stored_deadline_gets_one_on_resume(
    make_publisher,
    store,
    request_body,
    clock,
):
    attempt = store.register(request_body, route_revision="synthetic-1")
    store.reserve_publication(attempt.pk, revision=0, publisher_token=vectors.TOKEN)
    transport = Transport(None)
    publisher = make_publisher(transport)
    assert publisher.resume(limit=5) == {attempt.pk: PublicationOutcome.CONFIRMED}
    assert publisher.sleeps == [0.5]
    assert transport.calls == [(request_body, 2.0)]
    stored = OcrDeliveryAttempt.objects.get()
    assert stored.publication_deadline == datetime(
        2026,
        1,
        1,
        0,
        0,
        30,
        500000,
        tzinfo=UTC,
    )
