"""G3 event-origin authenticity — Critical-review DRAFT (owner-requested, 2026-11-05).

Detached per-event signature, compatible with the frozen G5 v2 envelope (which forbids
additional properties): the event bytes are never modified. A sidecar travels beside them:

    {"v": 1, "protected": b64url(header JSON), "signature": b64url(P1363 r||s)}

The signature covers the exact ASCII bytes of ``protected``; the header binds the SHA-256 of
the exact event bytes, so verification needs no canonicalization. Algorithm is pinned per
key in an operator-approved registry (ES256 = ECDSA P-256/SHA-256; G3 *prefers* Ed25519,
which the .NET base library does not provide — a later Ed25519 key can be added without a
format change). Registry keys carry principal, environment, event-type allowlist, validity
window and a compromise flag. Private keys come from owner-only files and are never logged.

Activation (default off, ``PAPERLESS_OCR_TRUST_ENABLED``): the bridge transport signs published
requests and the outcome consumer verifies outcomes before any I3 receipt is recorded.
"""

import base64
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from dataclasses import field
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature

from paperless.settings.parsers import get_bool_from_env

ALGORITHM = "ES256"
CLOCK_SKEW = timedelta(seconds=60)  # G3 proposed allowance; never used for ordering
EVENT_TYPES = frozenset({"DocumentReceived", "OcrCompleted", "OcrFailed"})
REQUEST_TYPE = "DocumentReceived"
ACL_PRINCIPAL = "paperless-acl"
SERVICE_PRINCIPAL = "ocr-service"

_NAME = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")
_UUID = re.compile(r"\A[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_DIGEST = re.compile(r"\A[0-9a-f]{64}\Z")
_STAMP = re.compile(r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z\Z")
_B64URL = re.compile(r"\A[A-Za-z0-9_-]+\Z")
_HEADER_KEYS = frozenset(
    {
        "alg",
        "key_id",
        "issuer",
        "environment",
        "intended_consumer",
        "event_type",
        "event_id",
        "request_id",
        "producer",
        "signed_at",
        "event_sha256",
    },
)
_KEY_FIELDS = frozenset(
    {
        "key_id",
        "principal",
        "alg",
        "public_key",
        "environment",
        "event_types",
        "not_before",
        "not_after",
        "compromised",
    },
)


class TrustError(Exception):
    """Stable, safe failure code. Never carries key material, paths or event content."""

    def __init__(self, code: str):
        """Retain only the stable detached-origin rejection code.

        Args:
            code: Stable safe failure classification or observed redirect status.
        """
        super().__init__(code)
        self.code = code


def _unique(pairs):
    """Rejects duplicate keys, which parsers resolve differently (the .NET side rejects too).

    Args:
        pairs: Raw JSON object name/value pairs checked before building a dictionary.
    """
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate JSON key")
        result[name] = value
    return result


def _loads(raw):
    """Parse duplicate-free JSON through the shared trust object hook.

    Args:
        raw: Exact serialized envelope or checkpoint bytes to parse, fingerprint or retain.
    """
    return json.loads(raw, object_pairs_hook=_unique)


def _stamp(value: datetime) -> str:
    """Require an aware timestamp and format whole-second UTC protected-header time.

    Args:
        value: Value whose exact supported shape is checked or serialized.
    """
    if value.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_stamp(value, code: str) -> datetime:
    """Parse the exact UTC trust timestamp syntax or raise the supplied safe rejection.

    Args:
        value: Value whose exact supported shape is checked or serialized.
        code: Stable safe failure classification or observed redirect status.
    """
    if not isinstance(value, str) or not _STAMP.match(value):
        raise TrustError(code)
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _b64url(raw: bytes) -> str:
    """Encode unpadded ASCII base64url protected-header/signature bytes.

    Args:
        raw: Exact serialized envelope or checkpoint bytes to parse, fingerprint or retain.
    """
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _unb64url(value) -> bytes:
    """Decode only permitted nonempty base64url syntax.

    Args:
        value: Value whose exact supported shape is checked or serialized.
    """
    if not isinstance(value, str) or not _B64URL.match(value):
        raise TrustError("TRUST_MALFORMED")
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _header_value(name: str, value) -> None:
    """Apply the field-specific closed trust identity, digest, timestamp or event-type syntax.

    Args:
        name: Safe field/event name selected by the containing operation.
        value: Value whose exact supported shape is checked or serialized.
    """
    pattern = {
        "event_id": _UUID,
        "request_id": _UUID,
        "event_sha256": _DIGEST,
        "signed_at": _STAMP,
        "admission_expires_at": _STAMP,
    }.get(name, _NAME)
    if not isinstance(value, str) or not pattern.match(value):
        raise TrustError("TRUST_HEADER")
    if name == "event_type" and value not in EVENT_TYPES:
        raise TrustError("TRUST_HEADER")


@dataclass(frozen=True)
class TrustKey:
    """Approved public verification key and its principal/environment/type/validity constraints."""

    key_id: str
    principal: str
    environment: str
    event_types: frozenset
    not_before: datetime
    not_after: datetime
    compromised: bool
    public_key: ec.EllipticCurvePublicKey = field(repr=False)


class KeyRegistry:
    """Locally pinned, operator-approved verification registry (no network key fetch)."""

    def __init__(self, keys: dict[str, TrustKey]):
        """Retain the locally approved unique public verification-key map.

        Args:
            keys: Locally approved unique public verification keys.
        """
        self._keys = keys

    @classmethod
    def load(cls, path: Path | str, expected_sha256: str) -> "KeyRegistry":
        """Require the exact pinned registry digest and validate every unique local key entry.

        Args:
            path: Private original, canonical or checkpoint file path.
            expected_sha256: Pinned SHA-256 registry identity.
        """
        raw = Path(path).read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise TrustError("TRUST_REGISTRY_DIGEST")
        try:
            document = _loads(raw)
            if (
                set(document) != {"registry_version", "keys"}
                or document["registry_version"] != 1
            ):
                raise TrustError("TRUST_REGISTRY")
            keys = {}
            for entry in document["keys"]:
                key = cls._entry(entry)
                if key.key_id in keys:
                    raise TrustError("TRUST_REGISTRY")
                keys[key.key_id] = key
        except (ValueError, TypeError, KeyError) as error:
            raise TrustError("TRUST_REGISTRY") from error
        return cls(keys)

    @staticmethod
    def _entry(entry) -> TrustKey:
        """Require the closed key shape, ES256/P-256 identity and bounded validity/type policy.

        Args:
            entry: One closed local key registry record.
        """
        if (
            not isinstance(entry, dict)
            or set(entry) != _KEY_FIELDS
            or entry["alg"] != ALGORITHM
        ):
            raise TrustError("TRUST_REGISTRY")
        names = (entry["key_id"], entry["principal"], entry["environment"])
        types = entry["event_types"]
        if (
            not all(isinstance(v, str) and _NAME.match(v) for v in names)
            or not isinstance(types, list)
            or not types
            or not set(types) <= EVENT_TYPES
            or type(entry["compromised"]) is not bool
        ):
            raise TrustError("TRUST_REGISTRY")
        not_before = _parse_stamp(entry["not_before"], "TRUST_REGISTRY")
        not_after = _parse_stamp(entry["not_after"], "TRUST_REGISTRY")
        if not_before >= not_after:
            raise TrustError("TRUST_REGISTRY")
        public_key = serialization.load_der_public_key(
            base64.b64decode(entry["public_key"], validate=True),
        )
        if not isinstance(public_key, ec.EllipticCurvePublicKey) or not isinstance(
            public_key.curve,
            ec.SECP256R1,
        ):
            raise TrustError("TRUST_REGISTRY")
        return TrustKey(
            entry["key_id"],
            entry["principal"],
            entry["environment"],
            frozenset(types),
            not_before,
            not_after,
            entry["compromised"],
            public_key,
        )

    def get(self, key_id: str) -> TrustKey:
        """Return a locally registered public key or reject an unknown key identifier.

        Args:
            key_id: Non-secret approved registry key identifier.
        """
        try:
            return self._keys[key_id]
        except KeyError:
            raise TrustError("TRUST_KEY_UNKNOWN") from None


class EventSigner:
    """Create detached ES256 sidecars from a restricted private key without rewriting event bytes."""

    def __init__(
        self,
        private_key_path: Path | str,
        *,
        key_id: str,
        issuer: str,
        environment: str,
    ):
        """Require an owner-only regular private-key file and the supported P-256 signing algorithm.

        Args:
            private_key_path: Restricted local private-key file path; never key material.
            key_id: Non-secret approved registry key identifier.
            issuer: Expected event-producing principal.
            environment: Expected locally configured trust environment.
        """
        for value in (key_id, issuer, environment):
            _header_value("key_id", value)
        path = Path(private_key_path)
        try:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise TrustError("TRUST_SIGNING_KEY")
            key = serialization.load_pem_private_key(path.read_bytes(), password=None)
        except (OSError, ValueError, TypeError):
            raise TrustError("TRUST_SIGNING_KEY") from None
        if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(
            key.curve,
            ec.SECP256R1,
        ):
            raise TrustError("TRUST_SIGNING_KEY")
        self._key = key
        self.key_id, self.issuer, self.environment = key_id, issuer, environment

    def __repr__(self):
        """Expose only non-secret key and issuer identifiers."""
        return f"EventSigner(key_id={self.key_id!r}, issuer={self.issuer!r})"

    def sign(
        self,
        body: str,
        *,
        event_type: str,
        event_id: str,
        request_id: str,
        producer: str,
        intended_consumer: str,
        signed_at: datetime,
        admission_expires_at: datetime | None = None,
    ) -> str:
        """Bind exact UTF-8 event bytes and intended consumer/identity into a detached P1363 signature.

        Args:
            body: Unchanged serialized event bytes whose identity is signed or checked.
            event_type: Closed processing request/success/failure type.
            event_id: Stable immutable event identity.
            request_id: Stable request identity retained across publication, receipt and recovery.
            producer: Principal declared by the unchanged envelope.
            intended_consumer: Expected principal addressed by the detached event.
            signed_at: Aware signing timestamp bound to the header.
            admission_expires_at: First-admission expiry required only for request sidecars.
        """
        header = {
            "alg": ALGORITHM,
            "key_id": self.key_id,
            "issuer": self.issuer,
            "environment": self.environment,
            "intended_consumer": intended_consumer,
            "event_type": event_type,
            "event_id": event_id,
            "request_id": request_id,
            "producer": producer,
            "signed_at": _stamp(signed_at),
            "event_sha256": hashlib.sha256(body.encode("utf-8")).hexdigest(),
        }
        if (event_type == REQUEST_TYPE) != (admission_expires_at is not None):
            raise TrustError("TRUST_ADMISSION")
        if admission_expires_at is not None:
            header["admission_expires_at"] = _stamp(admission_expires_at)
        for name, value in header.items():
            _header_value(name, value)
        protected = _b64url(
            json.dumps(header, sort_keys=True, separators=(",", ":")).encode("ascii"),
        )
        der = self._key.sign(protected.encode("ascii"), ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        signature = _b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))
        return json.dumps(
            {"protected": protected, "signature": signature, "v": 1},
            sort_keys=True,
            separators=(",", ":"),
        )


class EventVerifier:
    """Verify exact detached origin against the local pinned public-key registry."""

    def __init__(self, registry: KeyRegistry, *, environment: str, consumer: str):
        """Bind approved registry, expected trust environment and intended consumer.

        Args:
            environment: Expected locally configured trust environment.
            consumer: Current connector/continuation or intended trust consumer, as required by the containing operation.
            registry: Locally pinned approved public verification-key registry.
        """
        self.registry, self.environment, self.consumer = registry, environment, consumer

    def verify(
        self,
        body: str,
        sidecar: str | None,
        *,
        now: datetime,
        expected_principal: str | None = None,
    ) -> dict:
        """Returns the verified protected header or raises ``TrustError``.

        Order: structure, key, signature, revocation, environment/consumer/principal/type
        bindings, key validity at ``signed_at``, future skew, event digest, event identity.

        Args:
            body: Unchanged serialized event bytes whose identity is signed or checked.
            sidecar: Detached trust sidecar beside the unchanged envelope.
            now: Aware current clock observation, or injected equivalent for verification.
            expected_principal: Optional exact required origin principal.
        """
        if sidecar is None:
            raise TrustError("TRUST_MISSING")
        header, protected, signature = self._parse(sidecar)
        key = self.registry.get(header["key_id"])
        if header["alg"] != ALGORITHM:
            raise TrustError("TRUST_ALGORITHM")
        r, s = (
            int.from_bytes(signature[:32], "big"),
            int.from_bytes(signature[32:], "big"),
        )
        try:
            key.public_key.verify(
                encode_dss_signature(r, s),
                protected,
                ec.ECDSA(hashes.SHA256()),
            )
        except InvalidSignature:
            raise TrustError("TRUST_SIGNATURE") from None
        if key.compromised:
            raise TrustError("TRUST_KEY_REVOKED")
        if (
            header["environment"] != key.environment
            or key.environment != self.environment
        ):
            raise TrustError("TRUST_ENVIRONMENT")
        if header["intended_consumer"] != self.consumer:
            raise TrustError("TRUST_CONSUMER")
        if header["issuer"] != key.principal or (
            expected_principal is not None and header["issuer"] != expected_principal
        ):
            raise TrustError("TRUST_PRINCIPAL")
        if header["event_type"] not in key.event_types:
            raise TrustError("TRUST_EVENT_TYPE")
        signed_at = _parse_stamp(header["signed_at"], "TRUST_MALFORMED")
        if not key.not_before <= signed_at <= key.not_after:
            raise TrustError("TRUST_KEY_VALIDITY")
        if signed_at > now + CLOCK_SKEW:
            raise TrustError("TRUST_FUTURE")
        if header["event_sha256"] != hashlib.sha256(body.encode("utf-8")).hexdigest():
            raise TrustError("TRUST_DIGEST")
        try:
            event = json.loads(body)
            identity = {
                name: event[name]
                for name in ("event_type", "event_id", "request_id", "producer")
            }
        except (ValueError, TypeError, KeyError):
            raise TrustError("TRUST_BINDING") from None
        if (
            any(header[name] != value for name, value in identity.items())
            or header["producer"] != header["issuer"]
        ):
            raise TrustError("TRUST_BINDING")
        return header

    @staticmethod
    def _parse(sidecar: str) -> tuple[dict, bytes, bytes]:
        """Require the closed sidecar/protected-header shape and 64-byte signature representation.

        Args:
            sidecar: Detached trust sidecar beside the unchanged envelope.
        """
        try:
            value = _loads(sidecar)
            if (
                not isinstance(value, dict)
                or set(value) != {"v", "protected", "signature"}
                or value["v"] != 1
            ):
                raise TrustError("TRUST_MALFORMED")
            protected = value["protected"]
            header = _loads(_unb64url(protected))
            signature = _unb64url(value["signature"])
        except (ValueError, TypeError):
            raise TrustError("TRUST_MALFORMED") from None
        if not isinstance(header, dict) or len(signature) != 64:
            raise TrustError("TRUST_MALFORMED")
        expected = _HEADER_KEYS | (
            {"admission_expires_at"}
            if header.get("event_type") == REQUEST_TYPE
            else set()
        )
        if set(header) != expected:
            raise TrustError("TRUST_MALFORMED")
        try:
            for name, item in header.items():
                _header_value(name, item)
        except TrustError:
            raise TrustError("TRUST_MALFORMED") from None
        return header, protected.encode("ascii"), signature


@dataclass(frozen=True)
class TrustSettings:
    """ACL-side G3 configuration from ``PAPERLESS_OCR_TRUST_*``; None when disabled."""

    environment: str
    registry_path: Path
    registry_sha256: str
    signing_key_path: Path
    key_id: str
    admission_seconds: int

    @classmethod
    def from_environment(cls):
        """Return None when disabled or validate explicit local trust files and bounded admission window."""
        if not get_bool_from_env("PAPERLESS_OCR_TRUST_ENABLED"):
            return None
        try:
            env = os.environ
            settings = cls(
                environment=env["PAPERLESS_OCR_TRUST_ENVIRONMENT"],
                registry_path=Path(env["PAPERLESS_OCR_TRUST_REGISTRY_PATH"]),
                registry_sha256=env["PAPERLESS_OCR_TRUST_REGISTRY_SHA256"],
                signing_key_path=Path(env["PAPERLESS_OCR_TRUST_SIGNING_KEY_PATH"]),
                key_id=env["PAPERLESS_OCR_TRUST_KEY_ID"],
                admission_seconds=int(env["PAPERLESS_OCR_TRUST_ADMISSION_SECONDS"]),
            )
            if not 1 <= settings.admission_seconds <= 86400:
                raise ValueError
            settings.signer()
            settings.verifier()
        except (KeyError, ValueError, OSError, TrustError) as error:
            raise ValueError("TRUST_CONFIGURATION") from error
        return settings

    @property
    def admission_window(self) -> timedelta:
        """Return the configured positive first-admission signing interval."""
        return timedelta(seconds=self.admission_seconds)

    def signer(self) -> EventSigner:
        """Load the restricted ACL-principal signing key from configured local storage."""
        return EventSigner(
            self.signing_key_path,
            key_id=self.key_id,
            issuer=ACL_PRINCIPAL,
            environment=self.environment,
        )

    def verifier(self) -> EventVerifier:
        """Create the ACL-consumer verifier using the digest-pinned local public registry."""
        registry = KeyRegistry.load(self.registry_path, self.registry_sha256)
        return EventVerifier(
            registry,
            environment=self.environment,
            consumer=ACL_PRINCIPAL,
        )
