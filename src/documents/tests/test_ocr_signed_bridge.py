"""G3 activation on the ACL bridge: requests are signed at publication and outcomes are
verified before any I3 receipt is recorded (default off)."""

import base64
import hashlib
import json
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from unittest.mock import Mock

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from documents.ocr_delivery import DeliveryStore
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_event_bridge import OutcomeConsumer
from documents.ocr_event_trust import EventSigner
from documents.ocr_event_trust import EventVerifier
from documents.ocr_event_trust import KeyRegistry
from documents.ocr_event_trust import TrustSettings
from documents.ocr_transport import OutcomeDelivery
from documents.ocr_transport import ValkeyTransport
from documents.tests import test_ocr_event_bridge
from documents.tests.test_ocr_delivery import CATALOG
from documents.tests.test_ocr_delivery import COMPLETED
from documents.tests.test_ocr_delivery import REQUEST

options = test_ocr_event_bridge.options
ENV = "local-disposable"
NOW = datetime.now(UTC).replace(microsecond=0)


@pytest.fixture
def trust(tmp_path):
    entries, paths = [], {}
    for key_id, principal, types in [
        ("acl-1", "paperless-acl", ["DocumentReceived"]),
        ("svc-1", "ocr-service", ["OcrCompleted", "OcrFailed"]),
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
        paths[key_id] = path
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
                "environment": ENV,
                "event_types": types,
                "not_before": "2020-01-01T00:00:00Z",
                "not_after": "2099-01-01T00:00:00Z",
                "compromised": False,
            },
        )
    raw = json.dumps({"registry_version": 1, "keys": entries}).encode()
    (tmp_path / "registry.json").write_bytes(raw)
    registry = KeyRegistry.load(
        tmp_path / "registry.json",
        hashlib.sha256(raw).hexdigest(),
    )
    return registry, paths, hashlib.sha256(raw).hexdigest()


def signer(paths, key_id="svc-1", issuer="ocr-service"):
    return EventSigner(paths[key_id], key_id=key_id, issuer=issuer, environment=ENV)


def sign_outcome(paths, body, **kwargs):
    value = json.loads(body)
    return signer(paths, **kwargs).sign(
        body,
        event_type=value["event_type"],
        event_id=value["event_id"],
        request_id=value["request_id"],
        producer=value["producer"],
        intended_consumer="paperless-acl",
        signed_at=NOW,
    )


class FakeStreams:
    def __init__(self, deliveries):
        self.deliveries = deliveries
        self.acked, self.quarantined = [], []

    def read(self):
        deliveries, self.deliveries = self.deliveries, []
        return deliveries

    def ack(self, entry_id):
        self.acked.append(entry_id)

    def quarantine(self, delivery, reason):
        self.quarantined.append((delivery.entry_id, reason))


def consume(registry, options, deliveries):
    store = DeliveryStore(CATALOG)
    store.register(json.dumps(REQUEST), route_revision="synthetic-1")
    streams = FakeStreams(deliveries)
    verifier = EventVerifier(registry, environment=ENV, consumer="paperless-acl")
    OutcomeConsumer(store, streams, options, verifier=verifier).run_once()
    return streams


# Publication -------------------------------------------------------------------------


def fake_client(monkeypatch, streams):
    client = Mock()
    context = Mock()
    context.__enter__ = Mock(return_value=client)
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(streams, "client", lambda timeout: context)
    client.xlen.return_value = 0
    return client


def test_signed_publication_carries_verifiable_sidecar_beside_unchanged_bytes(
    options,
    trust,
    monkeypatch,
):
    registry, paths, _ = trust
    transport = ValkeyTransport(
        options,
        signer=signer(paths, "acl-1", "paperless-acl"),
        admission_window=timedelta(minutes=10),
    )
    client = fake_client(monkeypatch, transport)
    body = json.dumps(REQUEST)
    transport.send(body, timeout=1)
    fields = client.xadd.call_args.args[1]
    assert set(fields) == {"envelope", "trust"}
    assert fields["envelope"] == body
    header = EventVerifier(registry, environment=ENV, consumer="ocr-service").verify(
        body,
        fields["trust"],
        now=datetime.now(UTC),
        expected_principal="paperless-acl",
    )
    expires = datetime.strptime(header["admission_expires_at"], "%Y-%m-%dT%H:%M:%SZ")
    signed = datetime.strptime(header["signed_at"], "%Y-%m-%dT%H:%M:%SZ")
    assert expires - signed == timedelta(minutes=10)


def test_unsigned_publication_is_unchanged_when_trust_is_disabled(options, monkeypatch):
    transport = ValkeyTransport(options)
    client = fake_client(monkeypatch, transport)
    transport.send(json.dumps(REQUEST), timeout=1)
    assert set(client.xadd.call_args.args[1]) == {"envelope"}


def test_signer_without_admission_window_is_rejected(options, trust):
    _, paths, _ = trust
    with pytest.raises(ValueError, match="TRUST_ADMISSION_WINDOW"):
        ValkeyTransport(options, signer=signer(paths, "acl-1", "paperless-acl"))


@pytest.mark.parametrize(
    ("fields", "body", "sidecar"),
    [
        ([b"envelope", b"E"], "E", None),
        ([b"envelope", b"E", b"trust", b"T"], "E", "T"),
        ([b"trust", b"T", b"envelope", b"E"], "E", "T"),
        ([b"envelope", b"E", b"extra", b"X"], "", None),
        ([b"envelope", b"E", b"trust", b"T", b"trust", b"U"], "", None),
        ([b"trust", b"T"], "", None),
    ],
)
def test_reader_accepts_only_envelope_with_optional_trust(fields, body, sidecar):
    from documents.ocr_transport import stream_fields

    assert stream_fields(fields) == (body, sidecar)


# Receipt-side verification ---------------------------------------------------------------


@pytest.mark.django_db(transaction=True)
def test_signed_outcome_becomes_the_terminal_receipt(trust, options):
    registry, paths, _ = trust
    body = json.dumps(COMPLETED)
    streams = consume(
        registry,
        options,
        [OutcomeDelivery("1-0", body, 1, sign_outcome(paths, body))],
    )
    receipt = OcrDeliveryReceipt.objects.get()
    assert (receipt.disposition, streams.quarantined, streams.acked) == (
        "received",
        [],
        ["1-0"],
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("case", ["missing", "tampered", "forged", "wrong_consumer"])
def test_unverified_outcomes_are_quarantined_payload_free(trust, options, case):
    registry, paths, _ = trust
    body = json.dumps(COMPLETED)
    sidecar = {
        "missing": None,
        "tampered": sign_outcome(paths, body.replace("}", " }", 1)),
        "forged": sign_outcome(paths, body, key_id="acl-1", issuer="ocr-service"),
        "wrong_consumer": signer(paths).sign(
            body,
            event_type="OcrCompleted",
            event_id=COMPLETED["event_id"],
            request_id=COMPLETED["request_id"],
            producer="ocr-service",
            intended_consumer="ocr-service",
            signed_at=NOW,
        ),
    }[case]
    expected = {
        "missing": "TRUST_MISSING",
        "tampered": "TRUST_DIGEST",
        "forged": "TRUST_PRINCIPAL",
        "wrong_consumer": "TRUST_CONSUMER",
    }[case]
    streams = consume(registry, options, [OutcomeDelivery("1-0", body, 1, sidecar)])
    receipt = OcrDeliveryReceipt.objects.get()
    assert (receipt.disposition, receipt.reason, receipt.body) == (
        "quarantined",
        expected,
        None,
    )
    assert streams.quarantined == [("1-0", expected)]
    assert streams.acked == ["1-0"]


@pytest.mark.django_db(transaction=True)
def test_duplicate_signed_outcome_keeps_one_receipt(trust, options):
    registry, paths, _ = trust
    body = json.dumps(COMPLETED)
    deliveries = [
        OutcomeDelivery("1-0", body, 1, sign_outcome(paths, body)),
        OutcomeDelivery("2-0", body, 1, sign_outcome(paths, body)),
    ]
    consume(registry, options, deliveries)
    assert list(OcrDeliveryReceipt.objects.values_list("disposition", flat=True)) == [
        "received",
    ]


@pytest.mark.django_db(transaction=True)
def test_valid_signature_cannot_bypass_stale_generation(trust, options):
    registry, paths, _ = trust
    store = DeliveryStore(CATALOG)
    store.register(
        json.dumps({**REQUEST, "attempt_generation": 2}),
        route_revision="synthetic-1",
    )
    body = json.dumps(COMPLETED)
    streams = FakeStreams([OutcomeDelivery("1-0", body, 1, sign_outcome(paths, body))])
    verifier = EventVerifier(registry, environment=ENV, consumer="paperless-acl")
    OutcomeConsumer(store, streams, options, verifier=verifier).run_once()
    assert OcrDeliveryReceipt.objects.get().reason == "STALE_GENERATION"


# Configuration ----------------------------------------------------------------------------


def test_trust_settings_default_off(monkeypatch):
    monkeypatch.delenv("PAPERLESS_OCR_TRUST_ENABLED", raising=False)
    assert TrustSettings.from_environment() is None


def test_trust_settings_fail_closed(monkeypatch, trust, tmp_path):
    _, paths, digest = trust
    environ = {
        "PAPERLESS_OCR_TRUST_ENABLED": "true",
        "PAPERLESS_OCR_TRUST_ENVIRONMENT": ENV,
        "PAPERLESS_OCR_TRUST_REGISTRY_PATH": str(tmp_path / "registry.json"),
        "PAPERLESS_OCR_TRUST_REGISTRY_SHA256": digest,
        "PAPERLESS_OCR_TRUST_SIGNING_KEY_PATH": str(paths["acl-1"]),
        "PAPERLESS_OCR_TRUST_KEY_ID": "acl-1",
        "PAPERLESS_OCR_TRUST_ADMISSION_SECONDS": "600",
    }
    for key, value in environ.items():
        monkeypatch.setenv(key, value)
    settings = TrustSettings.from_environment()
    assert settings.signer().issuer == "paperless-acl"
    assert settings.verifier().consumer == "paperless-acl"
    assert settings.admission_window == timedelta(minutes=10)
    for key, bad in [
        ("PAPERLESS_OCR_TRUST_REGISTRY_SHA256", "0" * 64),
        ("PAPERLESS_OCR_TRUST_ADMISSION_SECONDS", "0"),
        ("PAPERLESS_OCR_TRUST_SIGNING_KEY_PATH", str(tmp_path / "missing.pem")),
    ]:
        monkeypatch.setenv(key, bad)
        with pytest.raises(ValueError, match="TRUST_CONFIGURATION"):
            TrustSettings.from_environment()
        monkeypatch.setenv(key, environ[key])
    monkeypatch.delenv("PAPERLESS_OCR_TRUST_KEY_ID")
    with pytest.raises(ValueError, match="TRUST_CONFIGURATION"):
        TrustSettings.from_environment()
