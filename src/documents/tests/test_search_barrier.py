from concurrent.futures import ThreadPoolExecutor
from io import StringIO

import pytest
from django.core.management import CommandError
from django.core.management import call_command
from django.db import connection
from django.db import connections
from django.db import transaction

from documents.search_projection import barrier
from documents.search_projection import delivery
from documents.search_projection.publisher import publish
from documents.tests.test_search_lifecycle import (
    capture as capture,  # noqa: PLC0414 -- pytest fixture
)
from documents.tests.test_search_publication import (
    config as config,  # noqa: PLC0414 -- pytest fixture
)
from documents.tests.test_search_publication import produce

pytestmark = pytest.mark.django_db(transaction=True)


def test_engaged_barrier_pauses_publication_without_losing_events(config):
    produce()
    first = barrier.engage()
    sent = []

    publish(config, send=lambda _, envelope: sent.append(envelope) or "1-0")

    assert sent == []
    assert delivery.status()["states"]["pending"] == 1
    assert delivery.status()["barrier"] == str(first.boundary)
    # A second operation must not take over, and later release, this pause.
    with pytest.raises(barrier.BarrierEngaged):
        barrier.engage()
    assert barrier.current().boundary == first.boundary

    assert barrier.release()
    publish(config, send=lambda _, envelope: sent.append(envelope) or "1-0")

    assert len(sent) == 1
    assert delivery.status()["states"]["published"] == 1
    assert delivery.status()["barrier"] is None
    assert not barrier.release()


def test_command_engages_reports_and_releases():
    def run(action):
        output = StringIO()
        call_command("search_publication_barrier", action, stdout=output)
        return output.getvalue().strip()

    assert run("status") == "released"
    engaged = run("engage")
    assert engaged == f"engaged boundary={barrier.current().boundary}"
    assert run("status") == engaged
    with pytest.raises(CommandError, match="already paused"):
        run("engage")
    assert run("status") == engaged
    assert run("release") == "released"
    assert barrier.current() is None


def test_postgresql_engaging_waits_for_a_claim_in_progress(config):
    if connection.vendor != "postgresql":
        pytest.skip("Requires PostgreSQL advisory locks")

    def run():
        try:
            return barrier.engage()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            barrier.lock_barrier(exclusive=False)  # What a claim holds.
            pending = pool.submit(run)
            with pytest.raises(TimeoutError):
                pending.result(timeout=1)
        assert pending.result(timeout=30).boundary
