"""Opt in only on a disposable PostgreSQL database and isolated Search stream."""

import os
from datetime import timedelta
from uuid import uuid4

import pytest
from django.conf import settings
from django.db import connection
from django.utils import timezone

from documents.models import Document
from documents.search_projection import delivery
from documents.search_projection import transport
from documents.search_projection.publisher import publish
from documents.search_projection.recording import record_changes
from documents.search_projection_models import SearchProjectionDelivery
from documents.search_projection_models import SearchProjectionEvent


@pytest.mark.django_db(transaction=True)
@pytest.mark.skipif(
    os.getenv("US047_LIVE_STREAM") != "1",
    reason="Requires isolated Search broker",
)
def test_real_stream_recovers_accepted_upsert_then_delete():
    from dataclasses import replace
    from pathlib import Path

    import redis

    config = settings.SEARCH_PUBLICATION
    assert connection.vendor == "postgresql" and config
    tick = settings.CELERY_BEAT_SCHEDULE["search-event-publication"]
    assert tick["schedule"] == tick["options"]["expires"] == config.poll
    assert not settings.SEARCH_PROJECTION_ENABLED
    root = Document.objects.create(title=f"publisher-test-{uuid4()}")
    with record_changes(upserts=[root.pk]):
        Document.objects.filter(pk=root.pk).update(title="Unicode 樹")
    with record_changes(deletes=[root.pk]):
        root.delete()
    events = list(SearchProjectionEvent.objects.order_by("revision"))
    assert len(events) == 2
    now = timezone.now()
    reserved = delivery.claim(config, lambda: now)
    assert reserved.pk == events[0].pk
    accepted = transport.send(config, events[0].envelope)
    # Simulated process exit after real XADD and before DB acknowledgement.
    publish(config, clock=lambda: now + timedelta(seconds=config.lease + 1))
    receipts = [SearchProjectionDelivery.objects.get(pk=e.pk) for e in events]
    ids = [accepted, *(r.stream_entry_id for r in receipts)]
    assert len(set(ids)) == 3 and all(r.state == "published" for r in receipts)
    reader = config
    if config.tls:
        reader = replace(
            config,
            username=os.environ["US047_LIVE_READER_USERNAME"],
            password_file=Path(os.environ["US047_LIVE_READER_PASSWORD_FILE"]),
        )
        with (
            transport.client(config) as publisher,
            pytest.raises(redis.exceptions.NoPermissionError),
        ):
            publisher.xrange(config.stream, count=1)
        with (
            transport.client(config) as publisher,
            pytest.raises(redis.exceptions.NoPermissionError),
        ):
            publisher.xadd(config.stream + ".unauthorized", {"probe": b"synthetic"})
    with transport.client(reader) as broker:
        for entry_id, event in zip(ids, [events[0], *events], strict=True):
            assert broker.xrange(config.stream, entry_id, entry_id) == [
                (entry_id.encode(), {b"envelope": bytes(event.envelope)}),
            ]
