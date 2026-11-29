from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta

import pytest
from django.db import connection
from django.db import connections
from django.db import transaction
from django.utils import timezone

from documents.models import Document
from documents.search_projection import delivery
from documents.search_projection.publisher import publish
from documents.search_projection.recording import record_changes
from documents.search_projection.transport import Code
from documents.search_projection.transport import TransportFailure
from documents.search_projection_models import SearchProjectionDelivery as Delivery
from documents.search_projection_models import SearchProjectionEvent
from documents.tests.test_search_lifecycle import (
    capture as capture,  # noqa: PLC0414 -- pytest fixture
)
from paperless.settings.search_publication import configure

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def config(monkeypatch):
    for key, value in {
        "ENABLED": "true",
        "HOST": "localhost",
        "TLS": "false",
        "ALLOW_INSECURE_LOCAL": "true",
    }.items():
        monkeypatch.setenv("PAPERLESS_SEARCH_PUBLISHER_" + key, value)
    return configure("django.db.backends.postgresql")


def produce():
    doc = Document.objects.create(title="original")
    with record_changes(upserts=[doc.pk]):
        Document.objects.filter(pk=doc.pk).update(title="樹")
    return Delivery.objects.get(event__root_id=doc.pk)


def test_atomic_delivery_and_savepoint(monkeypatch):
    doc = Document.objects.create()
    assert not Delivery.objects.exists()
    with transaction.atomic():
        with pytest.raises(ValueError), transaction.atomic():
            produce()
            raise ValueError
    assert not Delivery.objects.exists()

    def fail(*args, **kwargs):
        raise RuntimeError("delivery insert")

    monkeypatch.setattr(Delivery, "save", fail)
    with (
        pytest.raises(RuntimeError, match="delivery insert"),
        record_changes(upserts=[doc.pk]),
    ):
        Document.objects.filter(pk=doc.pk).update(title="changed")
    doc.refresh_from_db()
    assert doc.title == ""
    assert not SearchProjectionEvent.objects.exists()


def test_expiry_and_stale_ownership(config):
    row = produce()
    first = delivery.claim(config)
    assert delivery.claim(config) is None

    def clock():
        return first.claim_expires_at + timedelta(seconds=1)

    second = delivery.claim(config, clock)
    assert second.claim_token != first.claim_token
    delivery.confirm(first, "1-0", clock)
    row.refresh_from_db()
    assert row.claim_token == second.claim_token
    delivery.confirm(second, "2-0", clock)
    delivery.fail(first, Code.UNCERTAIN, config, clock)
    row.refresh_from_db()
    assert row.state == Delivery.State.PUBLISHED
    assert row.stream_entry_id == "2-0"
    assert not delivery.recover(row.pk)


def test_block_and_manual_budget(config):
    config = replace(config, max_attempts=1)
    row = produce()
    reservation = delivery.claim(config)
    assert not delivery.recover(row.pk)
    delivery.claim(config, lambda: reservation.claim_expires_at)
    assert delivery.status()["states"]["blocked"] == 1
    assert delivery.recover(row.pk)
    row.refresh_from_db()
    assert row.attempt_count == 0 and row.prior_attempts == 1
    assert delivery.claim(config).pk == reservation.pk


@pytest.mark.parametrize(
    "interruption",
    ["before_send", "lost_reply", "lost_confirmation"],
)
def test_redelivery_bytes(config, monkeypatch, interruption):
    row = produce()
    original = bytes(row.event.envelope)
    accepted = []
    now = timezone.now()

    def clock():
        return now

    def send(config, payload):
        assert connection.get_autocommit() and not connection.in_atomic_block
        if interruption == "before_send":
            raise RuntimeError("crash")
        accepted.append(payload)
        if interruption == "lost_reply":
            raise TransportFailure(Code.UNCERTAIN)
        return "1-0"

    with monkeypatch.context() as patch:

        def crash(*args):
            raise RuntimeError("crash")

        patch.setattr(delivery, "confirm", crash)
        if interruption == "lost_reply":
            publish(config, send, clock)
            assert delivery.claim(config, clock) is None
        else:
            with pytest.raises(RuntimeError, match="crash"):
                publish(config, send, clock)
    now += timedelta(seconds=config.lease + config.max_backoff)

    def success(config, payload):
        accepted.append(payload)
        return "2-0"

    publish(config, success, clock)
    row.refresh_from_db()
    assert row.stream_entry_id == "2-0"
    assert accepted == [original] * (1 if interruption == "before_send" else 2)


def test_outage_stops_cycle_and_outer_transaction_rejected(config):
    produce()
    produce()

    def down(config, payload):
        raise TransportFailure(Code.UNAVAILABLE)

    with transaction.atomic(), pytest.raises(RuntimeError, match="independent"):
        publish(config, down)
    publish(config, down)
    assert sorted(Delivery.objects.values_list("attempt_count", flat=True)) == [0, 1]


def test_pg_skip_locked(config):
    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL locking required")
    first, second = produce(), produce()

    def worker():
        try:
            return delivery.claim(config).pk
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            Delivery.objects.select_for_update().get(pk=first.pk)
            assert pool.submit(worker).result(timeout=5) == second.pk
        assert delivery.claim(config).pk == first.pk


def test_migration_backfills_historical_events():
    from uuid import uuid4

    from django.db.migrations.executor import MigrationExecutor

    previous = [("documents", "0030_search_projection_events")]
    executor = MigrationExecutor(connection)
    executor.migrate(previous)
    try:
        apps = executor.loader.project_state(previous).apps
        root = apps.get_model("documents", "SearchProjectionRoot").objects.create(pk=99)
        pk = uuid4()
        apps.get_model("documents", "SearchProjectionEvent").objects.create(
            event_id=pk,
            root=root,
            revision=1,
            deleted=True,
            envelope=b"historical bytes",
        )
    finally:
        # Restore later migrations too, for the rest of the session.
        restore = MigrationExecutor(connection)
        restore.migrate(restore.loader.graph.leaf_nodes("documents"))
    row = Delivery.objects.get(pk=pk)
    assert row.state == Delivery.State.PENDING and row.attempt_count == 0
    assert bytes(row.event.envelope) == b"historical bytes"


def test_capture_noop_has_no_new_delivery(capture):
    doc = Document.objects.create(title="same")
    Document.objects.filter(pk=doc.pk).update(title="same")
    assert Delivery.objects.count() == SearchProjectionEvent.objects.count() == 1


def test_concurrent_pg_claim(config):
    from threading import Barrier

    if connection.vendor != "postgresql":
        pytest.skip("PostgreSQL locking required")
    row = produce()
    ready = Barrier(2)

    def worker():
        try:
            ready.wait(timeout=5)
            reservation = delivery.claim(config)
            return reservation.pk if reservation else None
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(worker) for _ in range(2)]
        assert {job.result(timeout=5) for job in jobs} == {None, row.pk}


def test_capture_delivery_failure_rolls_back_source(capture, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("delivery insert")

    monkeypatch.setattr(Delivery, "save", fail)
    with pytest.raises(RuntimeError, match="delivery insert"):
        Document.objects.create(title="must roll back")
    assert not Document.objects.exists()
    assert not Delivery.objects.exists()
    assert not SearchProjectionEvent.objects.exists()


def test_event_block_does_not_stop_other_events(config):
    large = produce()
    other = produce()

    def send(config, payload):
        if payload == bytes(large.event.envelope):
            raise TransportFailure(Code.LARGE)
        return "2-0"

    publish(config, send)
    large.refresh_from_db()
    other.refresh_from_db()
    assert large.state == "blocked" and large.last_error_code == "envelope_too_large"
    assert other.state == "published"


def test_cycle_deadline(config):
    row = produce()
    ticks = iter([0, 0, config.cycle])

    def forbidden(*args):
        pytest.fail("Cycle deadline already passed")

    publish(config, forbidden, elapsed=lambda: next(ticks))
    row.refresh_from_db()
    assert row.state == "in_flight"


def test_commands_report_integrity_and_recover_only_blocked(config):
    import json
    from io import StringIO

    from django.core.management import call_command
    from django.core.management.base import CommandError

    row = produce()

    def denied(config, payload):
        raise TransportFailure(Code.AUTH)

    publish(replace(config, max_attempts=1), denied)
    output = StringIO()
    call_command("search_publication_status", stdout=output)
    report = json.loads(output.getvalue())
    assert report["states"]["blocked"] == 1 and report["expired_claims"] == 0
    assert report["errors"] == {"credentials_rejected": 1}
    assert report["missing_deliveries"] == 0 and "樹" not in output.getvalue()
    call_command(
        "search_publication_retry",
        "--event-id",
        str(row.pk),
        stdout=StringIO(),
    )
    with pytest.raises(CommandError):
        call_command("search_publication_retry", "--event-id", str(row.pk))
    row.refresh_from_db()
    assert row.prior_attempts == 1 and row.state == "pending"


def test_expired_owner_cannot_finish_even_before_reclaim(config):
    row = produce()
    reserved = delivery.claim(config)

    def expired():
        return reserved.claim_expires_at

    delivery.confirm(reserved, "1-0", expired)
    delivery.fail(reserved, Code.INVALID, config, expired)
    row.refresh_from_db()
    assert row.state == "in_flight" and row.claim_token == reserved.claim_token
