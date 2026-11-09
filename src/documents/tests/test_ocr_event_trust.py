"""G3 event-origin authenticity (Critical-review draft): signing and verification rules."""

import base64
import hashlib
import json
import uuid
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from documents.ocr_event_trust import EventSigner
from documents.ocr_event_trust import EventVerifier
from documents.ocr_event_trust import KeyRegistry
from documents.ocr_event_trust import TrustError

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
ENV = "local-disposable"


def _stamp(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def event(event_type="DocumentReceived", producer="paperless-acl"):
    return json.dumps(
        {
            "event_type": event_type,
            "event_id": str(uuid.uuid4()),
            "request_id": str(uuid.uuid4()),
            "producer": producer,
            "payload": {"x": "synthetic"},
        },
    )


class Keys:
    """Test-only keys generated per test; nothing is written to the repository."""

    def __init__(self, tmp_path):
        self.tmp_path = tmp_path
        self.entries = []
        self.private = {}

    def add(self, key_id, principal, event_types, **overrides):
        key = ec.generate_private_key(ec.SECP256R1())
        path = self.tmp_path / f"{key_id}.pem"
        path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ),
        )
        path.chmod(0o600)
        spki = key.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        entry = {
            "key_id": key_id,
            "principal": principal,
            "alg": "ES256",
            "public_key": base64.b64encode(spki).decode(),
            "environment": ENV,
            "event_types": event_types,
            "not_before": _stamp(NOW - timedelta(days=30)),
            "not_after": _stamp(NOW + timedelta(days=30)),
            "compromised": False,
            **overrides,
        }
        self.entries.append(entry)
        self.private[key_id] = path
        return path

    def registry(self):
        path = self.tmp_path / "registry.json"
        raw = json.dumps({"registry_version": 1, "keys": self.entries}).encode()
        path.write_bytes(raw)
        return KeyRegistry.load(path, hashlib.sha256(raw).hexdigest())


@pytest.fixture
def keys(tmp_path):
    k = Keys(tmp_path)
    k.add("acl-1", "paperless-acl", ["DocumentReceived"])
    k.add("svc-1", "ocr-service", ["OcrCompleted", "OcrFailed"])
    return k


def acl_signer(keys, key_id="acl-1", issuer="paperless-acl", environment=ENV):
    return EventSigner(
        keys.private[key_id],
        key_id=key_id,
        issuer=issuer,
        environment=environment,
    )


def sign_request(signer, body, **overrides):
    value = json.loads(body)
    arguments = {
        "intended_consumer": "ocr-service",
        "signed_at": NOW,
        "admission_expires_at": NOW + timedelta(hours=1),
        **overrides,
    }
    return signer.sign(
        body,
        event_type=value["event_type"],
        event_id=value["event_id"],
        request_id=value["request_id"],
        producer=value["producer"],
        **arguments,
    )


def service_verifier(keys, **overrides):
    return EventVerifier(
        keys.registry(),
        environment=overrides.get("environment", ENV),
        consumer=overrides.get("consumer", "ocr-service"),
    )


def code(callable_):
    with pytest.raises(TrustError) as error:
        callable_()
    return error.value.code


# Round trip ---------------------------------------------------------------------


def test_request_round_trip_returns_protected_header(keys):
    body = event()
    sidecar = sign_request(acl_signer(keys), body)
    header = service_verifier(keys).verify(
        body,
        sidecar,
        now=NOW,
        expected_principal="paperless-acl",
    )
    assert header["issuer"] == "paperless-acl"
    assert header["admission_expires_at"] == _stamp(NOW + timedelta(hours=1))
    assert header["event_sha256"] == hashlib.sha256(body.encode()).hexdigest()


def test_outcome_round_trip_without_admission_deadline(keys):
    body = event("OcrCompleted", "ocr-service")
    value = json.loads(body)
    signer = EventSigner(
        keys.private["svc-1"],
        key_id="svc-1",
        issuer="ocr-service",
        environment=ENV,
    )
    sidecar = signer.sign(
        body,
        event_type="OcrCompleted",
        event_id=value["event_id"],
        request_id=value["request_id"],
        producer="ocr-service",
        intended_consumer="paperless-acl",
        signed_at=NOW,
    )
    verifier = EventVerifier(keys.registry(), environment=ENV, consumer="paperless-acl")
    assert "admission_expires_at" not in verifier.verify(body, sidecar, now=NOW)


def test_signing_is_stable_for_replay_of_same_bytes(keys):
    body = event()
    signer = acl_signer(keys)
    first, second = sign_request(signer, body), sign_request(signer, body)
    # ECDSA signatures are randomized; the protected content is identical.
    assert json.loads(first)["protected"] == json.loads(second)["protected"]
    verifier = service_verifier(keys)
    assert verifier.verify(body, first, now=NOW) == verifier.verify(
        body,
        second,
        now=NOW,
    )


# Rejections ---------------------------------------------------------------------


def _tamper_protected(sidecar, **changes):
    value = json.loads(sidecar)
    header = json.loads(base64.urlsafe_b64decode(value["protected"] + "=="))
    header.update(changes)
    raw = json.dumps(header, sort_keys=True, separators=(",", ":")).encode()
    value["protected"] = base64.urlsafe_b64encode(raw).rstrip(b"=").decode()
    return json.dumps(value)


def test_missing_and_malformed_sidecars(keys):
    body = event()
    verifier = service_verifier(keys)
    assert code(lambda: verifier.verify(body, None, now=NOW)) == "TRUST_MISSING"
    for bad in [
        "{",
        "[]",
        '{"v":1}',
        '{"v":2,"protected":"a","signature":"b"}',
        '{"v":1,"protected":"!!","signature":"AA"}',
    ]:
        assert (
            code(lambda bad=bad: verifier.verify(body, bad, now=NOW))
            == "TRUST_MALFORMED"
        )


def test_any_change_to_event_bytes_is_rejected(keys):
    body = event()
    sidecar = sign_request(acl_signer(keys), body)
    reformatted = json.dumps(json.loads(body), indent=1)
    assert (
        code(lambda: service_verifier(keys).verify(reformatted, sidecar, now=NOW))
        == "TRUST_DIGEST"
    )


def test_header_tampering_breaks_signature(keys):
    body = event()
    sidecar = _tamper_protected(
        sign_request(acl_signer(keys), body),
        intended_consumer="other",
    )
    assert (
        code(lambda: service_verifier(keys).verify(body, sidecar, now=NOW))
        == "TRUST_SIGNATURE"
    )


def test_signature_from_unregistered_key_is_rejected(keys, tmp_path):
    other = Keys(tmp_path / "x")
    (tmp_path / "x").mkdir()
    other.add("acl-1", "paperless-acl", ["DocumentReceived"])
    body = event()
    sidecar = sign_request(
        EventSigner(
            other.private["acl-1"],
            key_id="acl-1",
            issuer="paperless-acl",
            environment=ENV,
        ),
        body,
    )
    assert (
        code(lambda: service_verifier(keys).verify(body, sidecar, now=NOW))
        == "TRUST_SIGNATURE"
    )
    unknown = sign_request(
        EventSigner(
            other.private["acl-1"],
            key_id="ghost",
            issuer="paperless-acl",
            environment=ENV,
        ),
        body,
    )
    assert (
        code(lambda: service_verifier(keys).verify(body, unknown, now=NOW))
        == "TRUST_KEY_UNKNOWN"
    )


def test_acl_key_cannot_forge_service_outcome(keys):
    # The ACL key cannot produce outcomes, even when it claims the service principal.
    body = event("OcrCompleted", "ocr-service")
    forged = sign_request(
        acl_signer(keys, issuer="ocr-service"),
        body,
        intended_consumer="paperless-acl",
        admission_expires_at=None,
    )
    verifier = service_verifier(keys, consumer="paperless-acl")
    assert code(lambda: verifier.verify(body, forged, now=NOW)) == "TRUST_PRINCIPAL"


def test_event_type_allowlist_is_enforced(keys):
    body = event("OcrCompleted", "paperless-acl")
    sidecar = sign_request(acl_signer(keys), body, admission_expires_at=None)
    assert (
        code(
            lambda: service_verifier(keys, consumer="ocr-service").verify(
                body,
                sidecar,
                now=NOW,
            ),
        )
        == "TRUST_EVENT_TYPE"
    )


def test_expected_principal_binding(keys):
    body = event()
    sidecar = sign_request(acl_signer(keys), body)
    assert (
        code(
            lambda: service_verifier(keys).verify(
                body,
                sidecar,
                now=NOW,
                expected_principal="other-acl",
            ),
        )
        == "TRUST_PRINCIPAL"
    )


def test_environment_and_consumer_binding(keys):
    body = event()
    sidecar = sign_request(acl_signer(keys), body)
    assert (
        code(
            lambda: service_verifier(keys, environment="production").verify(
                body,
                sidecar,
                now=NOW,
            ),
        )
        == "TRUST_ENVIRONMENT"
    )
    assert (
        code(
            lambda: service_verifier(keys, consumer="search-service").verify(
                body,
                sidecar,
                now=NOW,
            ),
        )
        == "TRUST_CONSUMER"
    )


def test_header_must_match_event_identity(keys):
    body = event()
    value = json.loads(body)
    sidecar = acl_signer(keys).sign(
        body,
        event_type="DocumentReceived",
        event_id=str(uuid.uuid4()),
        request_id=value["request_id"],
        producer="paperless-acl",
        intended_consumer="ocr-service",
        signed_at=NOW,
        admission_expires_at=NOW,
    )
    assert (
        code(lambda: service_verifier(keys).verify(body, sidecar, now=NOW))
        == "TRUST_BINDING"
    )


def test_key_validity_window_future_signing_and_compromise(tmp_path):
    keys = Keys(tmp_path)
    keys.add(
        "old",
        "paperless-acl",
        ["DocumentReceived"],
        not_after=_stamp(NOW - timedelta(days=1)),
    )
    keys.add("bad", "paperless-acl", ["DocumentReceived"], compromised=True)
    keys.add("cur", "paperless-acl", ["DocumentReceived"])
    verifier = service_verifier(keys)
    body = event()
    # A delayed legitimate event signed while the old key was valid still verifies.
    delayed = sign_request(
        acl_signer(keys, "old"),
        body,
        signed_at=NOW - timedelta(days=2),
    )
    assert verifier.verify(body, delayed, now=NOW)["key_id"] == "old"
    late = sign_request(acl_signer(keys, "old"), body, signed_at=NOW)
    assert code(lambda: verifier.verify(body, late, now=NOW)) == "TRUST_KEY_VALIDITY"
    # Compromise rejects even historical events.
    revoked = sign_request(
        acl_signer(keys, "bad"),
        body,
        signed_at=NOW - timedelta(days=2),
    )
    assert code(lambda: verifier.verify(body, revoked, now=NOW)) == "TRUST_KEY_REVOKED"
    future = sign_request(
        acl_signer(keys, "cur"),
        body,
        signed_at=NOW + timedelta(seconds=61),
    )
    assert code(lambda: verifier.verify(body, future, now=NOW)) == "TRUST_FUTURE"
    skew = sign_request(
        acl_signer(keys, "cur"),
        body,
        signed_at=NOW + timedelta(seconds=60),
    )
    assert verifier.verify(body, skew, now=NOW)


def test_admission_deadline_is_required_for_requests_only(keys):
    with pytest.raises(TrustError, match="TRUST_ADMISSION"):
        sign_request(acl_signer(keys), event(), admission_expires_at=None)
    signer = EventSigner(
        keys.private["svc-1"],
        key_id="svc-1",
        issuer="ocr-service",
        environment=ENV,
    )
    body = event("OcrFailed", "ocr-service")
    value = json.loads(body)
    with pytest.raises(TrustError, match="TRUST_ADMISSION"):
        signer.sign(body, event_type="OcrFailed", event_id=value["event_id"], request_id=value["request_id"],
                    producer="ocr-service", intended_consumer="paperless-acl", signed_at=NOW,
                    admission_expires_at=NOW)  # fmt: skip


# Registry and key custody -------------------------------------------------------


def test_registry_is_pinned_by_digest(keys):
    path = keys.tmp_path / "registry.json"
    keys.registry()
    with pytest.raises(TrustError, match="TRUST_REGISTRY_DIGEST"):
        KeyRegistry.load(path, "0" * 64)


@pytest.mark.parametrize(
    "change",
    [
        {"alg": "EdDSA"},
        {"alg": "none"},
        {"not_before": "2026-12-01T00:00:00Z", "not_after": "2026-11-01T00:00:00Z"},
        {"public_key": base64.b64encode(b"not a key").decode()},
        {"event_types": ["Unknown"]},
        {"principal": "bad principal"},
        {"compromised": "no"},
        {"unexpected": 1},
    ],
)
def test_registry_rejects_invalid_entries(tmp_path, change):
    keys = Keys(tmp_path)
    keys.add("k", "paperless-acl", ["DocumentReceived"])
    keys.entries[0].update(change)
    with pytest.raises(TrustError, match="TRUST_REGISTRY"):
        keys.registry()


def test_registry_rejects_duplicate_key_ids(tmp_path):
    keys = Keys(tmp_path)
    keys.add("k", "paperless-acl", ["DocumentReceived"])
    keys.entries.append(dict(keys.entries[0]))
    with pytest.raises(TrustError, match="TRUST_REGISTRY"):
        keys.registry()


def test_registry_rejects_non_p256_public_key(tmp_path):
    keys = Keys(tmp_path)
    keys.add("k", "paperless-acl", ["DocumentReceived"])
    other = (
        ec.generate_private_key(ec.SECP384R1())
        .public_key()
        .public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
    )
    keys.entries[0]["public_key"] = base64.b64encode(other).decode()
    with pytest.raises(TrustError, match="TRUST_REGISTRY"):
        keys.registry()


def test_signing_key_must_be_owner_only_and_never_in_messages(keys, caplog):
    path = keys.private["acl-1"]
    path.chmod(0o640)
    with pytest.raises(TrustError, match="TRUST_SIGNING_KEY"):
        acl_signer(keys)
    path.chmod(0o600)
    signer = acl_signer(keys)
    assert "PRIVATE" not in repr(signer)
    missing = keys.tmp_path / "missing.pem"
    with pytest.raises(TrustError, match="TRUST_SIGNING_KEY") as error:
        EventSigner(missing, key_id="acl-1", issuer="paperless-acl", environment=ENV)
    assert str(missing) not in str(error.value)


def test_signer_rejects_unsafe_header_values(keys):
    signer = acl_signer(keys)
    with pytest.raises(TrustError, match="TRUST_HEADER"):
        sign_request(signer, event(), intended_consumer="bad consumer\n")
    with pytest.raises(ValueError, match="timezone"):
        sign_request(signer, event(), signed_at=datetime(2026, 1, 1))


# Remaining rejection branches (Critical code: every decision branch covered) ------


def test_algorithm_confusion_is_rejected_before_signature_check(keys):
    body = event()
    sidecar = _tamper_protected(sign_request(acl_signer(keys), body), alg="EdDSA")
    assert (
        code(lambda: service_verifier(keys).verify(body, sidecar, now=NOW))
        == "TRUST_ALGORITHM"
    )


@pytest.mark.parametrize(
    "change",
    [{"event_id": "not-a-uuid"}, {"admission_expires_at": None}, {"extra": "x"}],
)
def test_malformed_protected_header_fields(keys, change):
    body = event()
    sidecar = sign_request(acl_signer(keys), body)
    value = json.loads(sidecar)
    header = json.loads(base64.urlsafe_b64decode(value["protected"] + "=="))
    header.update(change)
    header = {k: v for k, v in header.items() if v is not None}
    value["protected"] = (
        base64.urlsafe_b64encode(
            json.dumps(header).encode(),
        )
        .rstrip(b"=")
        .decode()
    )
    assert (
        code(lambda: service_verifier(keys).verify(body, json.dumps(value), now=NOW))
        == "TRUST_MALFORMED"
    )


@pytest.mark.parametrize("protected_json", [b"[]", b'"x"'])
def test_non_object_header_or_short_signature(keys, protected_json):
    body = event()
    value = json.loads(sign_request(acl_signer(keys), body))
    bad_header = dict(
        value,
        protected=base64.urlsafe_b64encode(protected_json).rstrip(b"=").decode(),
    )
    assert (
        code(
            lambda: service_verifier(keys).verify(
                body,
                json.dumps(bad_header),
                now=NOW,
            ),
        )
        == "TRUST_MALFORMED"
    )
    short = dict(value, signature="AAAA")
    assert (
        code(lambda: service_verifier(keys).verify(body, json.dumps(short), now=NOW))
        == "TRUST_MALFORMED"
    )


def test_signed_non_event_body_fails_binding(keys):
    signer = acl_signer(keys)
    body = "not json"
    sidecar = signer.sign(body, event_type="DocumentReceived", event_id=str(uuid.uuid4()),
                          request_id=str(uuid.uuid4()), producer="paperless-acl",
                          intended_consumer="ocr-service", signed_at=NOW,
                          admission_expires_at=NOW)  # fmt: skip
    assert (
        code(lambda: service_verifier(keys).verify(body, sidecar, now=NOW))
        == "TRUST_BINDING"
    )


def test_signer_rejects_unknown_event_type(keys):
    signer = acl_signer(keys)
    with pytest.raises(TrustError, match="TRUST_HEADER"):
        signer.sign("{}", event_type="Bogus", event_id=str(uuid.uuid4()), request_id=str(uuid.uuid4()),
                    producer="paperless-acl", intended_consumer="ocr-service", signed_at=NOW)  # fmt: skip


def test_signing_key_must_be_p256(tmp_path):
    path = tmp_path / "p384.pem"
    path.write_bytes(
        ec.generate_private_key(ec.SECP384R1()).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    path.chmod(0o600)
    with pytest.raises(TrustError, match="TRUST_SIGNING_KEY"):
        EventSigner(path, key_id="k", issuer="paperless-acl", environment=ENV)


@pytest.mark.parametrize(
    "document",
    [
        {"registry_version": 2, "keys": []},
        {"keys": []},
        {"registry_version": 1, "keys": [], "x": 1},
    ],
)
def test_registry_document_shape(tmp_path, document):
    path = tmp_path / "r.json"
    raw = json.dumps(document).encode()
    path.write_bytes(raw)
    with pytest.raises(TrustError, match="TRUST_REGISTRY"):
        KeyRegistry.load(path, hashlib.sha256(raw).hexdigest())


def test_registry_rejects_malformed_timestamp(tmp_path):
    keys = Keys(tmp_path)
    keys.add("k", "paperless-acl", ["DocumentReceived"])
    keys.entries[0]["not_before"] = "2026-11-05 12:00:00"
    with pytest.raises(TrustError, match="TRUST_REGISTRY"):
        keys.registry()


def test_duplicate_json_keys_are_rejected(keys):
    body = event()
    value = json.loads(sign_request(acl_signer(keys), body))
    header = base64.urlsafe_b64decode(value["protected"] + "==").decode()
    duplicated = header[:-1] + ',"intended_consumer":"other"}'
    value["protected"] = (
        base64.urlsafe_b64encode(duplicated.encode()).rstrip(b"=").decode()
    )
    assert (
        code(lambda: service_verifier(keys).verify(body, json.dumps(value), now=NOW))
        == "TRUST_MALFORMED"
    )
    path = keys.tmp_path / "dup.json"
    raw = b'{"registry_version":1,"keys":[],"keys":[]}'
    path.write_bytes(raw)
    with pytest.raises(TrustError, match="TRUST_REGISTRY"):
        KeyRegistry.load(path, hashlib.sha256(raw).hexdigest())
