from dataclasses import replace
from unittest.mock import Mock

import pytest
from django.core.management import call_command
from redis.exceptions import ResponseError

from documents.ocr_publication import PublicationRejected
from documents.ocr_transport import DeadlineSocket
from documents.ocr_transport import OutcomeDelivery
from documents.ocr_transport import ValkeyTransport
from documents.tests import test_ocr_event_bridge

options = test_ocr_event_bridge.options


def fake_client(monkeypatch, streams):
    client = Mock()
    context = Mock()
    context.__enter__ = Mock(return_value=client)
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(streams, "client", lambda timeout: context)
    return client


def test_capacity_rejects_before_append_without_trimming(options, monkeypatch):
    streams = ValkeyTransport(options)
    client = fake_client(monkeypatch, streams)
    client.xlen.return_value = options.maximum_stream_entries
    with pytest.raises(PublicationRejected, match="BRIDGE_CAPACITY"):
        streams.send("{}", timeout=1)
    client.xadd.assert_not_called()


def test_oversize_send_is_rejected_without_connection(options, monkeypatch):
    streams = ValkeyTransport(options)
    client = fake_client(monkeypatch, streams)
    with pytest.raises(PublicationRejected, match="EVENT_TOO_LARGE"):
        streams.send("x" * 65537, timeout=1)
    client.xadd.assert_not_called()


def test_definitive_broker_rejection_is_classified(options, monkeypatch):
    streams = ValkeyTransport(options)
    client = fake_client(monkeypatch, streams)
    client.xlen.return_value = 0
    client.xadd.side_effect = ResponseError("NOPERM")
    with pytest.raises(PublicationRejected, match="BROKER_REJECTED"):
        streams.send("{}", timeout=1)


def test_socket_budget_shrinks_across_io_and_stops_at_deadline(monkeypatch):
    socket = Mock()
    clock = iter([3, 6])
    monkeypatch.setattr("documents.ocr_transport.time.monotonic", lambda: next(clock))
    bounded = DeadlineSocket(socket, 5)
    bounded.sendall(b"first")
    socket.settimeout.assert_called_once_with(2)
    with pytest.raises(TimeoutError, match="BRIDGE_DEADLINE"):
        bounded.recv_into(bytearray(5))
    socket.recv_into.assert_not_called()


@pytest.mark.parametrize(
    ("caller_timeout", "effective"),
    [(0, 0), (0.5, 0.5), (None, 2), (7, 2)],
)
def test_deadline_caps_but_never_extends_caller_socket_timeout(
    monkeypatch,
    caller_timeout,
    effective,
):
    # redis-py probes pooled connections with a non-blocking read (timeout 0);
    # replacing it with the remaining deadline would block that probe.
    socket = Mock()
    monkeypatch.setattr("documents.ocr_transport.time.monotonic", lambda: 3)
    bounded = DeadlineSocket(socket, 5)
    bounded.settimeout(caller_timeout)
    bounded.recv_into(bytearray(5))
    assert socket.settimeout.call_args.args == (effective,)
    assert bounded.gettimeout() == caller_timeout


@pytest.mark.parametrize(
    "fields",
    [
        [],
        [b"envelope", b"first", b"envelope", b"second"],
        [b"other", b"{}"],
        [b"envelope", b"\xff"],
    ],
)
def test_malformed_stream_fields_are_never_reinterpreted(options, monkeypatch, fields):
    streams = ValkeyTransport(options)
    client = fake_client(monkeypatch, streams)
    client.xautoclaim.return_value = [b"0-0", [[b"1-0", fields]], []]
    client.xpending_range.return_value = [{"times_delivered": 1}]
    assert streams.read() == [OutcomeDelivery("1-0", "", 1)]


def test_empty_claim_reads_group_from_beginning_and_keeps_claim_cursor(
    options,
    monkeypatch,
):
    streams = ValkeyTransport(options)
    client = fake_client(monkeypatch, streams)
    client.xgroup_create.side_effect = ResponseError("BUSYGROUP already exists")
    client.xautoclaim.return_value = [b"4-0", [], []]
    client.xreadgroup.return_value = [[b"outcomes", [[b"1-0", [b"envelope", b"{}"]]]]]
    client.xpending_range.return_value = [{"times_delivered": 2}]
    assert streams.read() == [OutcomeDelivery("1-0", "{}", 2)]
    assert streams.cursor == "4-0"
    assert client.xgroup_create.call_args.kwargs["id"] == "0-0"
    assert client.xreadgroup.call_args.args[2] == {options.outcome_stream: ">"}


def test_quarantine_capacity_leaves_original_pending(options, monkeypatch):
    streams = ValkeyTransport(options)
    client = fake_client(monkeypatch, streams)
    client.xlen.return_value = options.maximum_stream_entries
    with pytest.raises(RuntimeError, match="BRIDGE_CAPACITY"):
        streams.quarantine(
            OutcomeDelivery("1-0", "secret test body", 3),
            "MALFORMED_JSON",
        )
    client.xadd.assert_not_called()
    client.xack.assert_not_called()


def test_disabled_command_never_constructs_transport(monkeypatch):
    monkeypatch.delenv("PAPERLESS_OCR_BRIDGE_ENABLED", raising=False)
    transport = Mock(side_effect=AssertionError("Disabled bridge must not connect"))
    monkeypatch.setattr(
        "documents.management.commands.ocr_event_bridge.ValkeyTransport",
        transport,
    )
    call_command("ocr_event_bridge", once=True)
    transport.assert_not_called()


def test_client_uses_strict_tls_and_disables_hidden_retries(options):
    with ValkeyTransport(options).client(1) as client:
        config = client.connection_pool.connection_kwargs
        assert config["ssl_check_hostname"] is True
        assert config["ssl_cert_reqs"] == "required"
        assert config["retry"].get_retries() == 0


def test_enabled_configuration_cannot_select_unisolated_lane(monkeypatch):
    from documents.ocr_bridge_settings import BridgeSettings

    monkeypatch.setenv("PAPERLESS_OCR_BRIDGE_ENABLED", "true")
    monkeypatch.delenv("PAPERLESS_OCR_BRIDGE_ISOLATED_SYNTHETIC", raising=False)
    with pytest.raises(ValueError, match="BRIDGE_ISOLATION_REQUIRED"):
        BridgeSettings.from_environment()


def test_numeric_endpoint_avoids_unbounded_dns_resolution(options):
    with pytest.raises(ValueError, match="BRIDGE_CONFIGURATION"):
        replace(options, host="unresolved.synthetic.invalid").validate()
