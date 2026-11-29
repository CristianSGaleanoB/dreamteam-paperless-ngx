from dataclasses import replace
from unittest.mock import MagicMock

import pytest
import redis
from django.core.exceptions import ImproperlyConfigured

from documents.search_projection import transport
from paperless.settings.search_publication import configure


@pytest.fixture
def config(monkeypatch):
    for key, value in {
        "ENABLED": "true",
        "HOST": "127.0.0.1",
        "TLS": "false",
        "ALLOW_INSECURE_LOCAL": "true",
    }.items():
        monkeypatch.setenv("PAPERLESS_SEARCH_PUBLISHER_" + key, value)
    return configure("django.db.backends.postgresql")


def test_xadd_exact_bytes(config, monkeypatch):
    payload = "樹".encode()
    config = replace(config, max_payload_bytes=len(payload))
    broker = MagicMock()
    factory = MagicMock()
    factory.return_value.__enter__.return_value = broker
    monkeypatch.setattr(transport, "client", factory)
    broker.xadd.return_value = b"123-0"
    assert transport.send(config, memoryview(payload)) == "123-0"
    with pytest.raises(transport.TransportFailure, match="envelope_too_large"):
        transport.send(config, payload + b"1")
    with pytest.raises(transport.TransportFailure, match="invalid_envelope"):
        transport.send(config, b"\xff")
    broker.xadd.assert_called_once_with("search.indexing.v1", {"envelope": payload})


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (redis.AuthenticationError, "credentials_rejected"),
        (redis.TimeoutError, "acceptance_uncertain"),
        (redis.ResponseError, "broker_rejection"),
    ],
)
def test_safe_errors(config, monkeypatch, error, code):
    factory = MagicMock(side_effect=error("private"))
    monkeypatch.setattr(transport, "client", factory)
    with pytest.raises(transport.TransportFailure) as failure:
        transport.send(config, b"{}")
    assert str(failure.value) == code


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("HOST", "example.org"),
        ("HOST", "bad/host"),
        ("ALLOW_INSECURE_LOCAL", "false"),
        ("PASSWORD_FILE", "private"),
        ("USERNAME", "default"),
        ("TLS", "true"),
        ("PORT", "65536"),
        ("POLL_SECONDS", "NaN"),
        ("LEASE_SECONDS", "5"),
        ("CYCLE_SECONDS", "1"),
        ("MAX_PAYLOAD_BYTES", "16777217"),
        ("STREAM", "other"),
    ],
)
def test_invalid_config(config, monkeypatch, key, value):
    monkeypatch.setenv("PAPERLESS_SEARCH_PUBLISHER_" + key, value)
    with pytest.raises(ImproperlyConfigured):
        configure("django.db.backends.postgresql")


def test_disabled_task_no_io(monkeypatch, settings):
    from documents.tasks import publish_pending_search_events

    monkeypatch.setenv("PAPERLESS_SEARCH_PUBLISHER_ENABLED", "false")
    monkeypatch.setenv("PAPERLESS_SEARCH_PUBLISHER_PASSWORD_FILE", "/missing")
    assert configure("django.db.backends.sqlite3") is None
    settings.SEARCH_PUBLICATION = None
    assert (
        publish_pending_search_events.name
        == "documents.tasks.publish_pending_search_events"
    )
    assert "search-event-publication" not in settings.CELERY_BEAT_SCHEDULE
    publish_pending_search_events.run()


def test_tls_client_uses_dedicated_verified_credentials(config, tmp_path, monkeypatch):
    import ssl
    from pathlib import Path

    import certifi

    password = tmp_path / "test-password"
    password.write_bytes(b"synthetic\n")
    # Standalone Python builds have no default CA file.
    ca = Path(ssl.get_default_verify_paths().cafile or certifi.where())
    for key, value in {
        "USERNAME": "publisher",
        "PASSWORD_FILE": str(password),
        "CA_FILE": str(ca),
        "TLS": "true",
    }.items():
        monkeypatch.setenv("PAPERLESS_SEARCH_PUBLISHER_" + key, value)
    secure = configure("documents.search_projection.postgresql")
    with transport.client(secure) as broker:
        options = broker.connection_pool.connection_kwargs
        assert (
            options["username"] == "publisher" and options["password"] == b"synthetic"
        )
        assert options["ssl_ca_certs"] == str(ca)
        assert options["ssl_cert_reqs"] == "required" and options["ssl_check_hostname"]
        assert options["lib_name"] is None and options["lib_version"] is None
