import copy
import json
import os
import socket
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.db import OperationalError
from django.db import close_old_connections
from django.db import connection
from redis.exceptions import NoPermissionError
from redis.exceptions import RedisError

from documents.ocr_bridge_settings import BridgeSettings
from documents.ocr_delivery import DeliveryStore
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_event_bridge import OutcomeConsumer
from documents.ocr_publication import OcrPublisher
from documents.ocr_publication import PublicationOutcome
from documents.ocr_publication import PublicationPolicy
from documents.ocr_transport import ValkeyTransport
from documents.tests.test_ocr_delivery import REQUEST

pytestmark = [pytest.mark.django_db(transaction=True), pytest.mark.live]


@pytest.fixture
def lane():
    options = BridgeSettings.from_environment()
    if options is None or "I5_SERVICE_TOOL" not in os.environ:
        pytest.fail(
            "Required disposable I5 infrastructure is absent; use tests/run_ocr_integration.py",
        )
    suffix = uuid4().hex
    options = replace(
        options,
        request_stream="i5.requests." + suffix,
        outcome_stream="i5.outcomes." + suffix,
        dead_letter_stream="i5.dead." + suffix,
        consumer="acl-" + suffix,
    )
    yield Lane(options)
    from documents.models import Document

    assert Document.objects.count() == 0


class Lane:
    def __init__(self, options, *, trust=None):
        """``trust`` (G3): dict with ACL ``signer``/``verifier``, ``admission_window`` and the
        ``service_env`` (``Trust__*``) used to start a trusted .NET service step."""
        self.options = options
        self.trust = trust or {}
        self.store = DeliveryStore(options.catalog)
        self.streams = ValkeyTransport(
            options,
            signer=self.trust.get("signer"),
            admission_window=self.trust.get("admission_window"),
        )
        self.consumer = OutcomeConsumer(
            self.store,
            self.streams,
            options,
            verifier=self.trust.get("verifier"),
        )
        self.publisher = OcrPublisher(
            self.store,
            self.streams,
            PublicationPolicy.from_environment(),
        )

    def request(self):
        request = copy.deepcopy(REQUEST)
        for key in ("request_id", "event_id", "correlation_id"):
            request[key] = str(uuid4())
        return request

    def publish(self, request=None):
        request = request or self.request()
        attempt = self.publisher.admit(
            json.dumps(request),
            route_revision="i5-synthetic",
        )
        assert self.publisher.publish(attempt.pk) == PublicationOutcome.CONFIRMED
        return attempt

    def service(self, *args):
        environment = {
            key: value
            for key, value in os.environ.items()
            if key in {"PATH", "HOME", "DOTNET_ROOT", "TMPDIR", "LANG"}
            or key.startswith(
                (
                    "Broker__",
                    "Database__",
                    "ConnectionStrings__",
                    "Delivery__",
                    "Synthetic__",
                ),
            )
        }
        environment.update(
            {
                "Broker__RequestStream": self.options.request_stream,
                "Broker__OutcomeStream": self.options.outcome_stream,
                "Broker__DeadLetterStream": "i5.worker-dead." + self.options.consumer,
                "Broker__ConsumerName": "worker-" + uuid4().hex,
                **self.trust.get("service_env", {}),
            },
        )
        result = subprocess.run(
            [os.environ["I5_DOTNET"], os.environ["I5_SERVICE_TOOL"], *args],
            env=environment,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, (
            "Synthetic service step failed: " + result.stdout + result.stderr
        )

    def admin(self):
        return ValkeyTransport(
            replace(
                self.options,
                username="admin",
                password_file=Path(os.environ["I5_ADMIN_PASSWORD_FILE"]),
            ),
        ).client(5)


def test_python_publication_dotnet_processing_durable_receipt(lane):
    attempt = lane.publish()
    lane.service("step")
    assert lane.consumer.run_once() == 1
    receipt = OcrDeliveryReceipt.objects.get(
        attempt_id=attempt.pk,
        disposition="received",
    )
    outcome = lane.store.catalog.read_event(receipt.body)
    assert outcome["causation_id"] == str(attempt.request_event_id)
    assert outcome["correlation_id"] == str(attempt.correlation_id)
    assert outcome["payload"]["processor_kind"] == "synthetic"
    assert outcome["payload"]["archive"] == {"present": False}
    assert lane.consumer.run_once() == 0


def test_duplicate_request_and_stored_replay_keep_one_logical_receipt(lane):
    attempt = lane.publish()
    lane.streams.send(attempt.request_body, timeout=2)
    lane.service("step")
    assert lane.consumer.run_once() == 1
    original = OcrDeliveryReceipt.objects.get(attempt_id=attempt.pk).body
    lane.service("replay", str(attempt.pk), str(attempt.generation), str(uuid4()))
    assert lane.consumer.run_once() == 1
    assert OcrDeliveryReceipt.objects.filter(attempt_id=attempt.pk).count() == 1
    with lane.admin() as admin:
        entries = admin.xrange(lane.options.outcome_stream)
        assert len(entries) == 2
        assert [fields[b"envelope"].decode() for _, fields in entries] == [
            original,
            original,
        ]


def test_missing_outcome_is_replayed_without_reexecuting_job(lane):
    attempt = lane.publish()
    lane.service("step")
    with lane.admin() as admin:
        [(entry, fields)] = admin.xrange(lane.options.outcome_stream)
        original = fields[b"envelope"]
        assert admin.xdel(lane.options.outcome_stream, entry) == 1
    lane.service("replay", str(attempt.pk), str(attempt.generation), str(uuid4()))
    assert lane.consumer.run_once() == 1
    assert (
        OcrDeliveryReceipt.objects.get(attempt_id=attempt.pk).body.encode() == original
    )
    lane.streams.send(attempt.request_body, timeout=2)
    lane.service("step")
    with lane.admin() as admin:
        assert admin.xlen(lane.options.outcome_stream) == 1


def test_database_failure_keeps_pending_then_new_consumer_reclaims(lane):
    attempt = lane.publish()
    lane.service("step")
    broken = Mock(wraps=lane.store)
    broken.using = "default"
    broken.record_receipt.side_effect = OperationalError("synthetic commit failure")
    with pytest.raises(OperationalError):
        OutcomeConsumer(broken, lane.streams, lane.options).run_once()
    with lane.admin() as admin:
        assert (
            admin.xpending(lane.options.outcome_stream, lane.options.group)["pending"]
            == 1
        )
    time.sleep(lane.options.reclaim_after_ms / 1000 + 0.05)
    other = ValkeyTransport(replace(lane.options, consumer="recovered-" + uuid4().hex))
    assert OutcomeConsumer(lane.store, other, lane.options).run_once() == 1
    assert OcrDeliveryReceipt.objects.filter(attempt_id=attempt.pk).count() == 1


def test_process_death_after_receipt_commit_recovers_without_duplicate(lane):
    attempt = lane.publish()
    lane.service("step")
    environment = dict(os.environ)
    for key in ("request_stream", "outcome_stream", "dead_letter_stream", "consumer"):
        environment["PAPERLESS_OCR_BRIDGE_" + key.upper()] = getattr(lane.options, key)
    environment["I5_DB_NAME"] = connection.settings_dict["NAME"]
    code = """import os, django
django.setup()
from documents.ocr_bridge_settings import BridgeSettings
from documents.ocr_delivery import DeliveryStore
from documents.ocr_event_bridge import OutcomeConsumer
from documents.ocr_transport import ValkeyTransport
options = BridgeSettings.from_environment()
streams = ValkeyTransport(options)
streams.ack = lambda _: os._exit(23)
OutcomeConsumer(DeliveryStore(options.catalog), streams, options).run_once()
"""
    result = subprocess.run(
        [sys.executable, "-B", "-c", code],
        env=environment,
        timeout=30,
        check=False,
    )
    assert result.returncode == 23
    assert OcrDeliveryReceipt.objects.filter(attempt_id=attempt.pk).count() == 1
    time.sleep(lane.options.reclaim_after_ms / 1000 + 0.05)
    command = subprocess.run(
        [sys.executable, "-B", "manage.py", "ocr_event_bridge", "--once"],
        env=environment,
        timeout=30,
        check=False,
    )
    assert command.returncode == 0
    assert OcrDeliveryReceipt.objects.filter(attempt_id=attempt.pk).count() == 1
    with lane.admin() as admin:
        assert (
            admin.xpending(lane.options.outcome_stream, lane.options.group)["pending"]
            == 0
        )


def test_lost_publication_confirmation_retains_immutable_identity(lane):
    transport = Mock(wraps=lane.streams)

    def send(body, *, timeout):
        lane.streams.send(body, timeout=timeout)
        raise TimeoutError

    transport.send.side_effect = send
    publisher = OcrPublisher(
        lane.store,
        transport,
        PublicationPolicy.from_environment(),
    )
    attempt = publisher.admit(json.dumps(lane.request()), route_revision="i5-synthetic")
    assert publisher.publish(attempt.pk) == PublicationOutcome.EXHAUSTED
    lane.service("step")
    assert lane.consumer.run_once() == 1
    assert lane.store.get(attempt.pk).ever_unknown
    assert lane.store.get(attempt.pk).publication_state == "held"
    with lane.admin() as admin:
        bodies = [
            fields[b"envelope"].decode()
            for _, fields in admin.xrange(lane.options.request_stream)
        ]
        assert bodies == [attempt.request_body] * len(bodies)


def test_poison_and_unknown_request_are_payload_free_quarantines(lane):
    with lane.admin() as admin:
        admin.xadd(lane.options.outcome_stream, {"envelope": "{"})
    assert lane.consumer.run_once() == 1
    assert OcrDeliveryReceipt.objects.get(disposition="quarantined").body is None
    with lane.admin() as admin:
        [(_, fields)] = admin.xrange(lane.options.dead_letter_stream)
        assert set(fields) == {b"source_id", b"event_id", b"reason", b"delivery_count"}
        assert (
            admin.xpending(lane.options.outcome_stream, lane.options.group)["pending"]
            == 0
        )


def test_acl_role_cannot_publish_outcomes_or_read_requests(lane):
    with lane.streams.client(2) as client:
        assert client.ping()
        with pytest.raises(NoPermissionError):
            client.xadd(lane.options.outcome_stream, {"envelope": "denied"})
        with pytest.raises(NoPermissionError):
            client.xrange(lane.options.request_stream)


def test_wrong_credentials_and_untrusted_tls_fail_closed(lane, tmp_path):
    bad_password = tmp_path / "password"
    bad_password.write_text("synthetic-invalid-password")
    for options in (
        replace(lane.options, password_file=bad_password),
        replace(lane.options, ca_file=Path(os.environ["I5_UNTRUSTED_CA"])),
    ):
        with pytest.raises(RedisError):
            with ValkeyTransport(options).client(2) as client:
                client.ping()


def test_concurrent_consumers_commit_one_receipt_per_outcome(lane):
    attempts = [lane.publish() for _ in range(4)]
    lane.service("step")

    def consume(_):
        close_old_connections()
        try:
            options = replace(
                lane.options,
                consumer="parallel-" + uuid4().hex,
                reclaim_after_ms=5000,
            )
            return OutcomeConsumer(
                DeliveryStore(options.catalog),
                ValkeyTransport(options),
                options,
            ).run_once()
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sum(executor.map(consume, range(2))) == 4
    assert (
        OcrDeliveryReceipt.objects.filter(
            attempt_id__in=[a.pk for a in attempts],
            disposition="received",
        ).count()
        == 4
    )


def test_conflicting_outcome_is_quarantined_without_replacing_receipt(lane):
    attempt = lane.publish()
    lane.service("step")
    assert lane.consumer.run_once() == 1
    original = OcrDeliveryReceipt.objects.get(attempt_id=attempt.pk).body
    changed = json.loads(original)
    changed["payload"]["text"]["value"] = "conflicting synthetic text"
    with lane.admin() as admin:
        admin.xadd(lane.options.outcome_stream, {"envelope": json.dumps(changed)})
    assert lane.consumer.run_once() == 1
    received = OcrDeliveryReceipt.objects.get(
        attempt_id=attempt.pk,
        disposition="received",
    )
    assert received.body == original
    quarantined = OcrDeliveryReceipt.objects.get(
        attempt_id=attempt.pk,
        disposition="quarantined",
    )
    assert quarantined.reason == "EVENT_CONFLICT"
    assert quarantined.body is None
    with lane.admin() as admin:
        [(_, fields)] = admin.xrange(lane.options.dead_letter_stream)
        assert fields[b"reason"] == b"EVENT_CONFLICT"
        assert (
            admin.xpending(lane.options.outcome_stream, lane.options.group)["pending"]
            == 0
        )


def test_worker_role_cannot_publish_requests_or_read_outcomes(lane):
    worker = replace(
        lane.options,
        username="worker",
        password_file=Path(os.environ["I5_WORKER_PASSWORD_FILE"]),
    )
    with ValkeyTransport(worker).client(2) as client:
        assert client.ping()
        with pytest.raises(NoPermissionError):
            client.xadd(lane.options.request_stream, {"envelope": "denied"})
        with pytest.raises(NoPermissionError):
            client.xrange(lane.options.outcome_stream)
        with pytest.raises(NoPermissionError):
            client.xadd(lane.options.dead_letter_stream, {"reason": "DENIED"})


def test_plaintext_connection_receives_no_protocol_reply(lane):
    # Any RESP reply (+PONG, -NOAUTH, -ERR) would prove a plaintext listener exists.
    with socket.create_connection((lane.options.host, lane.options.port), 2) as plain:
        plain.settimeout(2)
        plain.sendall(b"PING\r\n")
        try:
            reply = plain.recv(64)
        except (ConnectionResetError, TimeoutError):
            reply = b""
    assert not reply.startswith((b"+", b"-"))


# G3 signed transport across the real processes (Python bridge, TLS Valkey, .NET host, PostgreSQL)


def _trust_material(tmp_path):
    import base64
    import hashlib
    from datetime import timedelta

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from documents.ocr_event_trust import EventSigner
    from documents.ocr_event_trust import EventVerifier
    from documents.ocr_event_trust import KeyRegistry

    entries, keys = [], {}
    for key_id, principal, types in [
        ("acl-live", "paperless-acl", ["DocumentReceived"]),
        ("svc-live", "ocr-service", ["OcrCompleted", "OcrFailed"]),
    ]:
        key = ec.generate_private_key(ec.SECP256R1())
        path = tmp_path / f"{key_id}.pem"
        path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
        )
        path.chmod(0o600)
        keys[key_id] = path
        spki = key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        entries.append(
            {
                "key_id": key_id,
                "principal": principal,
                "alg": "ES256",
                "public_key": base64.b64encode(spki).decode(),
                "environment": "i5-live",
                "event_types": types,
                "not_before": "2020-01-01T00:00:00Z",
                "not_after": "2099-01-01T00:00:00Z",
                "compromised": False,
            },
        )
    registry = tmp_path / "registry.json"
    raw = json.dumps({"registry_version": 1, "keys": entries}).encode()
    registry.write_bytes(raw)
    digest = hashlib.sha256(raw).hexdigest()
    return {
        "signer": EventSigner(
            keys["acl-live"],
            key_id="acl-live",
            issuer="paperless-acl",
            environment="i5-live",
        ),
        "verifier": EventVerifier(
            KeyRegistry.load(registry, digest),
            environment="i5-live",
            consumer="paperless-acl",
        ),
        "admission_window": timedelta(minutes=10),
        "service_env": {
            "Trust__Enabled": "true",
            "Trust__Environment": "i5-live",
            "Trust__RegistryPath": str(registry),
            "Trust__RegistrySha256": digest,
            "Trust__SigningKeyPath": str(keys["svc-live"]),
            "Trust__KeyId": "svc-live",
        },
    }


def _worker_dead_letters(lane):
    client = lane.admin()
    return [
        fields[b"reason"].decode()
        for _, fields in client.xrange("i5.worker-dead." + lane.options.consumer)
    ]


def test_signed_request_and_outcome_cross_real_processes(lane, tmp_path):
    signed = Lane(lane.options, trust=_trust_material(tmp_path))
    attempt = signed.publish()
    entries = signed.admin().xrange(signed.options.request_stream)
    assert set(entries[-1][1]) == {b"envelope", b"trust"}
    signed.service("step")
    outcomes = signed.admin().xrange(signed.options.outcome_stream)
    assert set(outcomes[-1][1]) == {b"envelope", b"trust"}
    assert signed.consumer.run_once() == 1
    receipt = OcrDeliveryReceipt.objects.get(attempt_id=attempt.pk)
    assert receipt.disposition == "received"
    assert _worker_dead_letters(signed) == []


def test_trusted_service_rejects_unsigned_request_before_admission(lane, tmp_path):
    material = _trust_material(tmp_path)
    unsigned = Lane(lane.options)
    attempt = unsigned.publish()
    trusted_service = Lane(lane.options, trust=material)
    trusted_service.service("step")
    assert _worker_dead_letters(trusted_service) == ["TRUST_MISSING"]
    assert lane.admin().xlen(lane.options.outcome_stream) == 0
    assert not OcrDeliveryReceipt.objects.filter(attempt_id=attempt.pk).exists()


def test_trusted_acl_quarantines_unsigned_outcome(lane, tmp_path):
    material = _trust_material(tmp_path)
    acl = Lane(lane.options, trust={**material, "service_env": {}})
    attempt = acl.publish()
    # The service step runs without Trust__*: it accepts the (signed) request and
    # publishes an unsigned outcome, which the trusted ACL must not accept.
    acl.service("step")
    assert acl.consumer.run_once() == 1
    receipt = OcrDeliveryReceipt.objects.get()
    assert (receipt.disposition, receipt.reason, receipt.body) == (
        "quarantined",
        "TRUST_MISSING",
        None,
    )
    assert not OcrDeliveryReceipt.objects.filter(
        attempt_id=attempt.pk,
        disposition="received",
    ).exists()
