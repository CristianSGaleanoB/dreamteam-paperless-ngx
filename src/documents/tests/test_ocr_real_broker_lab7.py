"""
Lab 7, Activity 1.2: Paperless OCR bridge against a REAL broker.

What is REAL here
-----------------
* A real Valkey 9 server in a disposable Docker container, TLS only, with an ACL
  user (certificates and passwords are generated for every run, kept in a
  temporary directory and never committed).
* The real Paperless publisher (``OcrPublisher``), transport (``ValkeyTransport``)
  and consumer (``OutcomeConsumer``) over that TLS connection, and the real
  Django database receipts (``DeliveryStore``), validated against the real
  contract catalog and vectors.
* Real broker failures: the container is stopped and restarted.

What is SIMULATED
-----------------
* The OCR service. The ``.NET`` ACL and OCR service are NOT started: the test
  plays the service role by writing a valid contract outcome (the catalog's
  ``ocr-completed-valid`` vector) into the outcome stream with an admin
  connection. This proves the Python side against a real broker. It does NOT
  prove the .NET side or the full upload-to-OCR flow.

Requirements: a running Docker daemon and the ``valkey/valkey:9-alpine`` image
(pulled if missing). The module is skipped when Docker is unavailable.
"""

import ipaddress
import json
import secrets
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass
from dataclasses import replace
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from documents.ocr_bridge_settings import BridgeSettings
from documents.ocr_delivery import DeliveryStore
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_event_bridge import OutcomeConsumer
from documents.ocr_publication import OcrPublisher
from documents.ocr_publication import PublicationOutcome
from documents.ocr_publication import PublicationPolicy
from documents.ocr_transport import ValkeyTransport
from documents.tests.test_ocr_delivery import CATALOG
from documents.tests.test_ocr_delivery import COMPLETED
from documents.tests.test_ocr_delivery import REQUEST

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.live]

IMAGE = "valkey/valkey:9-alpine"


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=check,
    )


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def make_certificates(directory: Path) -> tuple[str, str, str]:
    """A throwaway CA and a server certificate valid for 127.0.0.1."""
    now = datetime.now(UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "lab7 test CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    certificate = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "valkey")]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))],
            ),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    ca_pem = ca.public_bytes(pem).decode()
    cert_pem = certificate.public_bytes(pem).decode()
    key_pem = key.private_bytes(
        pem,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    (directory / "ca.pem").write_text(ca_pem)
    return ca_pem, cert_pem, key_pem


@dataclass
class Broker:
    name: str
    host: str
    port: int
    ca_file: Path
    admin_password_file: Path
    acl_password_file: Path

    def stop(self) -> None:
        docker("stop", self.name)

    def start(self) -> None:
        docker("start", self.name)


def wait_until_ready(options: BridgeSettings, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with ValkeyTransport(options).client(2) as client:
                client.ping()
                return
        except Exception:
            time.sleep(0.3)
    pytest.fail("The Valkey container did not become ready")


@pytest.fixture(scope="module")
def broker(tmp_path_factory):
    if shutil.which("docker") is None or docker("info", check=False).returncode != 0:
        pytest.skip("Docker daemon is not available")
    directory = tmp_path_factory.mktemp("lab7-valkey")
    ca_pem, cert_pem, key_pem = make_certificates(directory)
    admin_secret, acl_secret = secrets.token_hex(16), secrets.token_hex(16)
    admin_file, acl_file = directory / "admin.pw", directory / "acl.pw"
    admin_file.write_text(admin_secret)
    acl_file.write_text(acl_secret)
    users = (
        "user default off\n"
        f"user admin on >{admin_secret} ~* &* +@all\n"
        f"user paperless_acl on >{acl_secret} ~lab7.* "
        "+ping +hello +auth +client|setinfo +client|setname "
        "+xadd +xlen +xgroup +xautoclaim +xreadgroup +xpending +xack\n"
    )
    port = free_port()
    name = f"lab7-valkey-{uuid4().hex[:8]}"
    script = (
        'printf %s "$CA_PEM" > /tmp/ca.pem; printf %s "$CERT_PEM" > /tmp/cert.pem; '
        'printf %s "$KEY_PEM" > /tmp/key.pem; printf %s "$USERS" > /tmp/users.acl; '
        "exec valkey-server --port 0 --tls-port 6379 --tls-cert-file /tmp/cert.pem "
        "--tls-key-file /tmp/key.pem --tls-ca-cert-file /tmp/ca.pem "
        "--tls-auth-clients no --aclfile /tmp/users.acl --save ''"
    )
    docker(
        "run",
        "-d",
        "--name",
        name,
        "-p",
        f"127.0.0.1:{port}:6379",
        "-e",
        f"CA_PEM={ca_pem}",
        "-e",
        f"CERT_PEM={cert_pem}",
        "-e",
        f"KEY_PEM={key_pem}",
        "-e",
        f"USERS={users}",
        IMAGE,
        "sh",
        "-c",
        script,
    )
    handle = Broker(name, "127.0.0.1", port, directory / "ca.pem", admin_file, acl_file)
    try:
        yield handle
    finally:
        docker("rm", "-f", name, check=False)


class Lane:
    """Real Paperless bridge components over a real broker, with a simulated service."""

    def __init__(
        self,
        broker: Broker,
        *,
        consumer: str = "acl-1",
        policy: PublicationPolicy | None = None,
    ):
        suffix = uuid4().hex[:10]
        self.broker = broker
        self.options = BridgeSettings(
            host=broker.host,
            port=broker.port,
            username="paperless_acl",
            password_file=broker.acl_password_file,
            ca_file=broker.ca_file,
            request_stream=f"lab7.requests.{suffix}",
            outcome_stream=f"lab7.outcomes.{suffix}",
            dead_letter_stream=f"lab7.dead.{suffix}",
            group="acl",
            consumer=consumer,
            operation_timeout=3.0,
            reclaim_after_ms=300,
            batch_size=10,
            maximum_deliveries=3,
            maximum_stream_entries=1000,
            poll_seconds=0.1,
            catalog=CATALOG,
        )
        self.store = DeliveryStore(CATALOG)
        self.streams = ValkeyTransport(self.options)
        self.consumer = OutcomeConsumer(self.store, self.streams, self.options)
        self.publisher = OcrPublisher(
            self.store,
            self.streams,
            policy
            or PublicationPolicy(
                maximum_sends=1,
                send_timeout_seconds=2.0,
                deadline_seconds=5.0,
                retry_jitter_caps_seconds=(),
                circuit_failure_threshold=10,
                circuit_cooldown_seconds=1.0,
            ),
        )

    def admin(self):
        return ValkeyTransport(
            replace(
                self.options,
                username="admin",
                password_file=self.broker.admin_password_file,
            ),
        ).client(5)

    def publish_request(self):
        attempt = self.publisher.admit(json.dumps(REQUEST), route_revision="lab7")
        return attempt, self.publisher.publish(attempt.pk)

    def service_replies(self, body: str | None = None) -> None:
        """Play the OCR service: put an outcome in the outcome stream."""
        with self.admin() as admin:
            admin.xadd(
                self.options.outcome_stream,
                {"envelope": body or json.dumps(COMPLETED)},
            )


@pytest.fixture
def lane(broker):
    wait_until_ready(Lane(broker).options)
    return Lane(broker)


def test_br01_request_is_published_to_the_real_stream_with_the_exact_contract_body(
    lane,
):
    attempt, outcome = lane.publish_request()

    assert outcome == PublicationOutcome.CONFIRMED
    with lane.admin() as admin:
        entries = admin.xrange(lane.options.request_stream)
    assert len(entries) == 1
    published = json.loads(entries[0][1][b"envelope"])
    assert published == REQUEST
    assert published["request_id"] == str(attempt.request_id)


def test_br02_valid_outcome_is_consumed_stored_once_and_acknowledged(lane):
    attempt, _ = lane.publish_request()
    lane.service_replies()

    assert lane.consumer.run_once() == 1

    receipt = OcrDeliveryReceipt.objects.get(
        attempt_id=attempt.pk,
        disposition="received",
    )
    stored = lane.store.catalog.read_event(receipt.body)
    assert stored["request_id"] == str(attempt.request_id)
    assert stored["causation_id"] == str(attempt.request_event_id)
    with lane.admin() as admin:
        summary = admin.xpending(lane.options.outcome_stream, lane.options.group)
    assert summary["pending"] == 0, "the delivery must be acknowledged"
    assert lane.consumer.run_once() == 0


def test_br03_duplicate_outcome_keeps_one_logical_receipt(lane):
    attempt, _ = lane.publish_request()
    lane.service_replies()
    lane.service_replies()

    assert lane.consumer.run_once() == 2

    assert OcrDeliveryReceipt.objects.filter(attempt_id=attempt.pk).count() == 1
    with lane.admin() as admin:
        assert admin.xlen(lane.options.outcome_stream) == 2
        assert (
            admin.xpending(lane.options.outcome_stream, lane.options.group)["pending"]
            == 0
        )


def test_br04_malformed_outcome_is_quarantined_to_the_real_dead_letter_stream(lane):
    lane.publish_request()
    lane.service_replies('{"untrusted": "lab7-private-marker"')

    assert lane.consumer.run_once() == 1

    with lane.admin() as admin:
        dead = admin.xrange(lane.options.dead_letter_stream)
        pending = admin.xpending(lane.options.outcome_stream, lane.options.group)
    assert len(dead) == 1
    assert dead[0][1][b"reason"] == b"MALFORMED_JSON"
    assert b"lab7-private-marker" not in b"".join(dead[0][1].values())
    assert pending["pending"] == 0
    quarantined = OcrDeliveryReceipt.objects.get(disposition="quarantined")
    assert quarantined.body is None


def test_br05_unacknowledged_delivery_is_reclaimed_by_another_consumer(lane):
    attempt, _ = lane.publish_request()
    lane.service_replies()
    # A first consumer receives the entry and "dies" before storing or acknowledging it.
    first = lane.streams.read()
    assert len(first) == 1 and first[0].delivery_count == 1
    with lane.admin() as admin:
        assert (
            admin.xpending(lane.options.outcome_stream, lane.options.group)["pending"]
            == 1
        )

    time.sleep(lane.options.reclaim_after_ms / 1000 + 0.2)
    other = Lane(lane.broker, consumer="acl-2")
    other.options = replace(lane.options, consumer="acl-2")
    recovered = OutcomeConsumer(
        lane.store,
        ValkeyTransport(other.options),
        other.options,
    )
    assert recovered.run_once() == 1

    assert OcrDeliveryReceipt.objects.filter(attempt_id=attempt.pk).count() == 1
    with lane.admin() as admin:
        assert (
            admin.xpending(lane.options.outcome_stream, lane.options.group)["pending"]
            == 0
        )


def test_br06_outage_exhausts_a_single_send_and_is_never_resent_blindly(lane, broker):
    attempt = lane.publisher.admit(json.dumps(REQUEST), route_revision="lab7")
    broker.stop()
    try:
        during_outage = lane.publisher.publish(attempt.pk)
    finally:
        broker.start()
    wait_until_ready(lane.options)

    # The send failed with an unknown outcome and the budget was one send: the
    # attempt is closed. Restarting the broker must not make it send again.
    assert during_outage == PublicationOutcome.EXHAUSTED
    assert lane.publisher.publish(attempt.pk) == PublicationOutcome.EXHAUSTED
    with lane.admin() as admin:
        assert admin.xlen(lane.options.request_stream) == 0


def test_br07_retry_policy_publishes_once_the_broker_comes_back(broker):
    retrying = PublicationPolicy(
        maximum_sends=8,
        send_timeout_seconds=2.0,
        deadline_seconds=40.0,
        retry_jitter_caps_seconds=(1.0,) * 7,
        circuit_failure_threshold=20,
        circuit_cooldown_seconds=1.0,
    )
    wait_until_ready(Lane(broker).options)
    lane = Lane(broker, policy=retrying)
    attempt = lane.publisher.admit(json.dumps(REQUEST), route_revision="lab7")
    broker.stop()
    restart = threading.Timer(1.5, broker.start)
    restart.start()
    try:
        outcome = lane.publisher.publish(attempt.pk)
    finally:
        restart.join()
    assert outcome == PublicationOutcome.CONFIRMED
    wait_until_ready(lane.options)
    with lane.admin() as admin:
        entries = admin.xrange(lane.options.request_stream)
    assert len(entries) == 1
    assert json.loads(entries[0][1][b"envelope"]) == REQUEST
    lane.store.get(attempt.pk).refresh_from_db()
    assert lane.store.get(attempt.pk).send_count >= 2, "it needed at least one retry"
