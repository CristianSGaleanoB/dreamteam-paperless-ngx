"""Retained isolated Python Valkey transport with role/TLS and absolute deadlines.

Used by synthetic bridge/publication qualification, not active C# event mapping.
Pending deliveries are reclaimed through consumer groups; ACK and quarantine are
explicit caller decisions. No exactly-once delivery is implied.
"""

import json
import time
from dataclasses import dataclass
from datetime import UTC
from datetime import datetime

from redis import Redis
from redis.backoff import NoBackoff
from redis.connection import ConnectionPool
from redis.connection import SSLConnection
from redis.exceptions import ResponseError
from redis.retry import Retry

from documents.ocr_event_trust import SERVICE_PRINCIPAL
from documents.ocr_publication import PublicationRejected


@dataclass(frozen=True)
class OutcomeDelivery:
    """Observed synthetic bridge entry with envelope, delivery count and optional detached signature."""

    entry_id: str
    body: str
    delivery_count: int
    trust: str | None = None


def stream_fields(fields):
    """Accepts exactly ``envelope`` or ``envelope`` + ``trust`` (G3 sidecar); else malformed.

    Args:
        fields: Original field selection or non-sensitive event metadata, as required by this operation.
    """
    names = fields[0::2]
    if (
        names.count(b"envelope") != 1
        or names.count(b"trust") > 1
        or len(fields) != 2 * len(set(names))
    ):
        return "", None
    if not set(names) <= {b"envelope", b"trust"}:
        return "", None
    values = dict(zip(names, fields[1::2], strict=True))
    try:
        trust = values[b"trust"].decode("utf-8") if b"trust" in values else None
        return values[b"envelope"].decode("utf-8"), trust
    except UnicodeError:
        return "", None


class DeadlineSocket:
    """Cap every delegated socket read/write by one monotonic operation deadline."""

    def __init__(self, sock, deadline):
        """Bind the existing socket and absolute monotonic deadline without extending it.

        Args:
            sock: Existing connected socket whose deadline must be retained.
            deadline: Retained absolute publication deadline.
        """
        self.socket = sock
        self.deadline = deadline
        # Caller-requested timeout (None = blocking); the deadline only caps it.
        self.timeout = None

    def __getattr__(self, name):
        """Delegate unwrapped socket behavior to the owned underlying socket.

        Args:
            name: Safe field/event name selected by the containing operation.
        """
        return getattr(self.socket, name)

    def settimeout(self, value):
        """Retain the caller's timeout while the absolute deadline continues to cap I/O.

        Args:
            value: Value whose exact supported shape is checked or serialized.
        """
        self.timeout = value
        self.socket.settimeout(value)

    def gettimeout(self):
        """Return the caller-requested timeout independently of the deadline cap."""
        return self.timeout

    def remaining(self):
        """Reject expiry and apply the smaller caller/deadline socket timeout."""
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("BRIDGE_DEADLINE")
        self.socket.settimeout(
            remaining if self.timeout is None else min(self.timeout, remaining),
        )

    def recv_into(self, *args, **kwargs):
        """Recompute remaining time before the delegated receive-into operation.

        Args:
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        self.remaining()
        return self.socket.recv_into(*args, **kwargs)

    def recv(self, *args, **kwargs):
        """Recompute remaining time before the delegated receive operation.

        Args:
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        self.remaining()
        return self.socket.recv(*args, **kwargs)

    def sendall(self, *args, **kwargs):
        """Recompute remaining time before the delegated full send.

        Args:
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        self.remaining()
        return self.socket.sendall(*args, **kwargs)


class DeadlineConnection(SSLConnection):
    """TLS Redis connection whose establishment and socket operations share one absolute deadline."""

    def __init__(self, *args, deadline, **kwargs):
        """Retain the monotonic deadline while preserving Redis connection arguments.

        Args:
            deadline: Retained absolute publication deadline.
            args: Original positional arguments forwarded unchanged by this wrapper.
            kwargs: Original keyword arguments forwarded unchanged by this wrapper.
        """
        self.deadline = deadline
        super().__init__(*args, **kwargs)

    def _wrap_socket_with_ssl(self, sock):
        """Cap the TLS handshake by the remaining operation budget.

        Args:
            sock: Existing connected socket whose deadline must be retained.
        """
        DeadlineSocket(sock, self.deadline).remaining()
        return super()._wrap_socket_with_ssl(sock)

    def _connect(self):
        """Cap connection setup and return a deadline-enforcing socket wrapper."""
        self.socket_connect_timeout = max(self.deadline - time.monotonic(), 0.000001)
        return DeadlineSocket(super()._connect(), self.deadline)


class ValkeyTransport:
    """Retained synthetic role/TLS transport with explicit reclaim, bounded capacity and no hidden Redis retries."""

    def __init__(self, options, *, signer=None, admission_window=None, clock=None):
        """With ``signer`` (G3, default off) each request carries a ``trust`` sidecar whose
        admission deadline is the signing time plus ``admission_window``.

        Args:
            options: Existing validated runtime/command options without changing defaults.
            signer: Optional local detached request signer for isolated bridge use.
            admission_window: Finite signed first-admission interval.
            clock: Injected current time source; does not reset retained deadlines.
        """
        self.options = options.validate()
        self.cursor = "0-0"
        if signer is not None and admission_window is None:
            raise ValueError("TRUST_ADMISSION_WINDOW")
        self.signer, self.admission_window = signer, admission_window
        self.clock = clock or (lambda: datetime.now(UTC))

    def _fields(self, body):
        """Add an optional detached request signature without changing envelope bytes.

        Args:
            body: Unchanged serialized event bytes whose identity is signed or checked.
        """
        if self.signer is None:
            return {"envelope": body}
        value = json.loads(body)
        now = self.clock()
        sidecar = self.signer.sign(
            body,
            event_type=value["event_type"],
            event_id=value["event_id"],
            request_id=value["request_id"],
            producer=value["producer"],
            intended_consumer=SERVICE_PRINCIPAL,
            signed_at=now,
            admission_expires_at=now + self.admission_window,
        )
        return {"envelope": body, "trust": sidecar}

    def client(self, timeout):
        """Create a one-connection CA/hostname-verified client with the caller's finite absolute deadline.

        Args:
            timeout: Finite attempt or transport wait bound.
        """
        pool = ConnectionPool(
            connection_class=DeadlineConnection,
            deadline=time.monotonic() + timeout,
            host=self.options.host,
            port=self.options.port,
            username=self.options.username,
            password=self.options.password_file.read_text().strip(),
            ssl_ca_certs=str(self.options.ca_file),
            ssl_cert_reqs="required",
            ssl_check_hostname=True,
            socket_connect_timeout=timeout,
            socket_timeout=timeout,
            retry=Retry(NoBackoff(), 0),
            decode_responses=False,
            max_connections=1,
        )
        client = Redis.from_pool(pool)
        client.set_response_callback("XREADGROUP", lambda response: response)
        client.set_response_callback("XAUTOCLAIM", lambda response: response)
        return client

    def send(self, body, *, timeout):
        """Check finite event/stream capacity and append a request, distinguishing definite broker rejection.

        Args:
            body: Unchanged serialized event bytes whose identity is signed or checked.
            timeout: Finite attempt or transport wait bound.
        """
        if len(body.encode("utf-8")) > 65536:
            raise PublicationRejected("EVENT_TOO_LARGE")
        with self.client(timeout) as client:
            try:
                if (
                    client.xlen(self.options.request_stream)
                    >= self.options.maximum_stream_entries
                ):
                    raise PublicationRejected("BRIDGE_CAPACITY")
                client.xadd(self.options.request_stream, self._fields(body))
            except ResponseError as error:
                raise PublicationRejected("BROKER_REJECTED") from error

    def read(self):
        """Reclaim bounded pending outcomes before reading new entries and attach observed delivery counts."""
        options = self.options
        with self.client(options.operation_timeout) as client:
            try:
                client.xgroup_create(
                    options.outcome_stream,
                    options.group,
                    id="0-0",
                    mkstream=True,
                )
            except ResponseError as error:
                if not str(error).startswith("BUSYGROUP"):
                    raise
            claimed = client.xautoclaim(
                options.outcome_stream,
                options.group,
                options.consumer,
                options.reclaim_after_ms,
                self.cursor,
                count=options.batch_size,
            )
            self.cursor = claimed[0].decode("ascii")
            entries = claimed[1]
            if not entries:
                fresh = client.xreadgroup(
                    options.group,
                    options.consumer,
                    {options.outcome_stream: ">"},
                    count=options.batch_size,
                )
                entries = fresh[0][1] if fresh else []
            result = []
            for entry, fields in entries:
                entry_id = entry.decode("ascii")
                pending = client.xpending_range(
                    options.outcome_stream,
                    options.group,
                    min=entry_id,
                    max=entry_id,
                    count=1,
                )
                count = (
                    pending[0]["times_delivered"]
                    if pending
                    else options.maximum_deliveries + 1
                )
                body, trust = stream_fields(fields)
                result.append(OutcomeDelivery(entry_id, body, count, trust))
            return result

    def ack(self, entry_id):
        """Acknowledge the exact outcome entry only when the caller's durable receipt policy permits it.

        Args:
            entry_id: Exact broker delivery identity.
        """
        with self.client(self.options.operation_timeout) as client:
            client.xack(self.options.outcome_stream, self.options.group, entry_id)

    def quarantine(self, delivery, reason):
        """Append safe rejection metadata within the finite dead-letter capacity bound.

        Args:
            delivery: Observed broker outcome entry to verify or quarantine.
            reason: Bounded safe hold/rejection classification.
        """
        if (
            not reason
            or len(reason) > 80
            or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789" for c in reason)
        ):
            raise ValueError("QUARANTINE_REASON")
        with self.client(self.options.operation_timeout) as client:
            if (
                client.xlen(self.options.dead_letter_stream)
                >= self.options.maximum_stream_entries
            ):
                raise RuntimeError("BRIDGE_CAPACITY")
            client.xadd(
                self.options.dead_letter_stream,
                {
                    "source_id": delivery.entry_id,
                    "event_id": "",
                    "reason": reason,
                    "delivery_count": delivery.delivery_count,
                },
            )
