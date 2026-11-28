"""Opt-in Paperless-to-Search indexing integration against isolated services."""

import json
import os
from time import monotonic
from time import sleep
from urllib.error import HTTPError
from urllib.request import urlopen

import pytest
from django.conf import settings
from django.db import connection

from documents.models import Document
from documents.search_projection import transport
from documents.search_projection.publisher import publish
from documents.search_projection_models import SearchProjectionDelivery
from documents.search_projection_models import SearchProjectionEvent

pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        os.getenv("US047_LIVE_INDEXING") != "1",
        reason="Requires isolated Valkey, Search consumer and Elasticsearch",
    ),
]


def engine_get(path):
    base = "http://127.0.0.1:19200"

    try:
        with urlopen(f"{base}/{path}", timeout=5) as response:
            return json.load(response)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise


def wait_for_revision(alias, root_id, revision, *, deleted):
    deadline = monotonic() + 30
    last = None

    while monotonic() < deadline:
        result = engine_get(f"{alias}/_doc/{root_id}")

        if result and result.get("found"):
            last = result["_source"]

            if last["revision"] == revision and last["search_deleted"] is deleted:
                return last

        sleep(0.25)

    observed = last.get("revision") if last else None

    pytest.fail(
        f"Expected revision={revision}, deleted={deleted}; "
        f"last observed revision={observed}",
    )


def wait_for_ack(config, group, entry_id):
    deadline = monotonic() + 30
    expected = entry_id.encode()

    with transport.client(config) as broker:
        while monotonic() < deadline:
            groups = broker.xinfo_groups(config.stream)

            metadata = next(
                (item for item in groups if item["name"] == group.encode()),
                None,
            )

            if metadata:
                last_delivered = metadata["last-delivered-id"]

                current = tuple(map(int, last_delivered.split(b"-")))
                target = tuple(map(int, expected.split(b"-")))

                if current >= target:
                    pending = broker.xpending_range(
                        config.stream,
                        group,
                        min=entry_id,
                        max=entry_id,
                        count=1,
                    )

                    if not pending:
                        return

            sleep(0.25)

    pytest.fail(f"Consumer did not ACK entry {entry_id}")


def test_automatic_projection_to_elasticsearch():
    assert connection.vendor == "postgresql"
    assert settings.SEARCH_PROJECTION_ENABLED

    config = settings.SEARCH_PUBLICATION

    assert config is not None
    assert config.stream.startswith("search.indexing.v1.test.")
    assert not config.tls
    assert config.host == "127.0.0.1"

    alias = os.environ["US047_LIVE_WRITE_ALIAS"]
    read_alias = os.environ["US047_LIVE_READ_ALIAS"]
    group = os.environ["US047_LIVE_CONSUMER_GROUP"]

    assert alias.startswith("us047-write-")
    assert read_alias.startswith("us047-read-")
    assert group.startswith("us047-group-")

    def publish_revision(root_id, revision):
        event = SearchProjectionEvent.objects.get(
            root_id=root_id,
            revision=revision,
        )

        publish(config)

        receipt = SearchProjectionDelivery.objects.get(pk=event.pk)

        assert receipt.state == "published"

        wait_for_ack(config, group, receipt.stream_entry_id)

        return event

    def resend(event):
        entry_id = transport.send(config, bytes(event.envelope))
        wait_for_ack(config, group, entry_id)

    # Revision 1: authoritative creation, automatic capture.
    root = Document.objects.create(
        title="US047 original",
        content="Original content",
    )
    root_id = root.pk

    first = publish_revision(root_id, 1)
    source = wait_for_revision(
        alias,
        root_id,
        1,
        deleted=False,
    )

    assert source["title"] == "US047 original"
    assert source["search_event_id"] == str(first.pk)

    # Revision 2: authoritative update.
    Document.objects.filter(pk=root_id).update(
        title="US047 updated",
        content="Updated content",
    )

    second = publish_revision(root_id, 2)
    source = wait_for_revision(
        alias,
        root_id,
        2,
        deleted=False,
    )

    assert source["title"] == "US047 updated"
    assert source["effectiveContent"] == "Updated content"
    assert source["search_event_id"] == str(second.pk)

    # Duplicate must not modify the stored document.
    before = engine_get(f"{alias}/_doc/{root_id}")

    resend(second)

    assert engine_get(f"{alias}/_doc/{root_id}") == before

    # Older revision must not overwrite the newer revision.
    resend(first)

    assert engine_get(f"{alias}/_doc/{root_id}") == before

    # Revision 3: authoritative deletion.
    root.refresh_from_db()
    root.delete()

    third = publish_revision(root_id, 3)
    source = wait_for_revision(
        alias,
        root_id,
        3,
        deleted=True,
    )

    assert source["search_event_id"] == str(third.pk)

    tombstone = engine_get(f"{alias}/_doc/{root_id}")

    # Old UPSERT must not resurrect a deleted document.
    resend(second)

    assert engine_get(f"{alias}/_doc/{root_id}") == tombstone

    # Verify that the filtered read alias excludes the tombstone.
    deadline = monotonic() + 15

    while monotonic() < deadline:
        result = engine_get(
            f"{read_alias}/_count?q=rootDocumentId:{root_id}",
        )

        if result is not None and result["count"] == 0:
            break

        sleep(0.25)
    else:
        pytest.fail("Tombstone remains visible through read alias")

    assert (
        SearchProjectionEvent.objects.filter(
            root_id=root_id,
        ).count()
        == 3
    )

    assert (
        SearchProjectionDelivery.objects.filter(
            event__root_id=root_id,
            state="published",
        ).count()
        == 3
    )

    # No event should have been quarantined by the consumer.
    with transport.client(config) as broker:
        assert (
            broker.hlen(
                f"{config.stream}:{group}:dead",
            )
            == 0
        )
