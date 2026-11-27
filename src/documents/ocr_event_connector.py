"""Minimal Django-to-C# OCR connector and durable receipt coordination.

Django retains intent, reserves each bounded send before network I/O and commits
a checked receipt before asking the ACL to ACK its outcome entry. The C# ACL owns
contract translation, detached-event verification and held-artifact checks.
Uncertain publication retains the same identity and never grants local fallback.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import ssl
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler
from urllib.request import HTTPSHandler
from urllib.request import ProxyHandler
from urllib.request import Request
from urllib.request import build_opener
from uuid import UUID
from uuid import uuid4

from django.db import IntegrityError
from django.db import connections
from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from documents.ocr_coordination import CoordinationConflict
from documents.ocr_delivery import DeliveryConflict
from documents.ocr_delivery import DeliveryStore
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_delivery_models import PublicationState
from paperless.settings.parsers import get_bool_from_env
from paperless.settings.parsers import get_float_from_env
from paperless.settings.parsers import get_int_from_env

logger = logging.getLogger("paperless.ocr.connector")
_CONNECTOR_ERROR_CODES = frozenset(
    {
        "APPLICATION_OUTCOME_FAILED",
        "APPLICATION_RECEIPT",
        "ARTIFACT_IDENTITY",
        "ARTIFACT_INTEGRITY",
        "ARTIFACT_LINK",
        "ARTIFACT_MISSING",
        "ARTIFACT_REUSE",
        "ARTIFACT_ROLE",
        "ARTIFACT_SHAPE",
        "ARTIFACT_SIZE",
        "CAUSATION_BINDING",
        "CONFLICTING_OUTCOME",
        "CONNECTOR_HTTPS_REQUIRED",
        "CONNECTOR_OPERATION_TIMEOUT",
        "CONNECTOR_REQUEST",
        "DUPLICATE_JSON_KEY",
        "ENGINE_BINDING",
        "EVENT_TOO_LARGE",
        "GENERAL_OPTIONS",
        "HOLD_REQUIRED",
        "INPUT_BINDING",
        "INPUT_CONTENT",
        "JCS_NUMBER",
        "JCS_TYPE",
        "JCS_UNICODE",
        "JCS_VALUE",
        "LANGUAGE_OPTIONS",
        "MALFORMED_EVENT",
        "MATERIALIZATION_RESPONSE_LIMIT",
        "NAMESPACE_CLOSED",
        "OPTIONS_BINDING",
        "OUTCOME_TYPE",
        "OUTPUT_INTENT",
        "PROFILE_BINDING",
        "REPROCESS_CORRELATION",
        "REPROCESS_REQUEST",
        "RESULT_BINDING",
        "SCHEMA_INVALID",
        "SEND_RESERVATION",
        "STALE_GENERATION",
        "STALE_INPUT",
        "TARGET_BINDING",
        "TEXT_ENCODING",
        "TEXT_NUL",
        "UNSUPPORTED_PROFILE",
    },
)


class OcrConnectorHttpError(HTTPError):
    """Carry only bounded HTTP status and an allowlisted safe connector error."""

    def __init__(self, status, safe_code):
        """Construct a sanitized connector HTTP failure without retaining URL, token or response body.

        Args:
            status: Observed HTTP status or connector disposition.
            safe_code: Allowlisted non-sensitive connector failure code.
        """
        self.safe_code = safe_code
        super().__init__("", status, safe_code, None, None)


def _diagnostic_identity(value):
    """Return a parseable UUID string or the fixed invalid marker for diagnostics.

    Args:
        value: Value whose exact supported shape is checked or serialized.
    """
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError):
        return "invalid"


def _digest(raw):
    """Hash exact UTF-8 serialized connector or outcome bytes.

    Args:
        raw: Exact serialized envelope or checkpoint bytes to parse, fingerprint or retain.
    """
    return hashlib.sha256(raw.encode()).hexdigest()


def _json(value):
    """Serialize stable finite connector JSON without changing saved identity.

    Args:
        value: Value whose exact supported shape is checked or serialized.
    """
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class RemoteOcrFailed(CoordinationConflict):
    """Represent a checked remote terminal failure without treating it as local fallback permission."""

    def __init__(self, failure):
        """Retain the receipt-bound safe failure projection.

        Args:
            failure: Receipt-bound safe terminal failure projection.
        """
        self.failure = failure
        super().__init__("OCR_REMOTE_FAILED:" + failure["safe_code"])


def raise_for_failed_outcome(response, attempt, receipt):
    """Validate a failed materialization response against the committed receipt before raising RemoteOcrFailed.

    Args:
        response: Bounded connector response being checked against durable receipt evidence.
        attempt: Durable immutable request and publication state.
        receipt: Already committed Django receipt bound to this request.
    """
    if response.get("status") != "failed":
        return
    try:
        outcome = json.loads(receipt.body)
        intent = json.loads(attempt.request_body)
        payload = outcome["payload"]
        expected = {
            "request_id": str(attempt.pk),
            "generation": attempt.generation,
            "receipt_id": receipt.pk,
            "receipt_digest": receipt.body_digest,
            "input_digest": intent["input"]["digest"],
            "options_digest": outcome["options_digest"],
            "category": payload["category"],
            "safe_code": payload["safe_code"],
            "retryable": payload["retryable"],
        }
        if (
            receipt.disposition != "received"
            or _digest(receipt.body) != receipt.body_digest
            or outcome["event_type"] != "OcrFailed"
            or str(receipt.event_id) != outcome["event_id"]
            or response.get("failure") != expected
            or payload["category"]
            not in {
                "invalid_input",
                "unsupported_profile",
                "processing_failed",
                "deadline_exceeded",
                "internal_failure",
            }
            or payload["safe_code"]
            not in {
                "OCR_INVALID_INPUT",
                "OCR_UNSUPPORTED_PROFILE",
                "OCR_ENGINE_UNAVAILABLE",
                "OCR_INVALID_OUTPUT",
                "OCR_ENGINE_FAILED",
                "OCR_INTERNAL_ERROR",
                "OCR_DEADLINE_EXCEEDED",
            }
            or type(payload["retryable"]) is not bool
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise CoordinationConflict("REMOTE_FAILURE_BINDING") from None
    raise RemoteOcrFailed(expected)


class OcrReceiptStore(DeliveryStore):
    """Extend durable delivery state with active connector dispatch/receipt and comparison evidence."""

    def record_dispatch(
        self,
        request_id,
        *,
        revision,
        publisher_token,
        outcome,
        safe_code,
    ):
        """Record bounded publication knowledge and preserve any prior unknown/confirmed send or definitive rejection proof.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            revision: Expected durable revision for a fenced publication/recovery update.
            publisher_token: Django-owned fenced send reservation token.
            outcome: Observed send knowledge or guarded cleanup disposition.
            safe_code: Allowlisted non-sensitive connector failure code.
        """
        with transaction.atomic(using=self.using):
            before = self._locked(request_id, revision)
            self._check_intent(before)
            previous = before.recovery_metadata.get("g5_publication", {})
            no_publication = (
                outcome == "rejected"
                and not before.ever_unknown
                and not before.ever_confirmed
                and (
                    before.send_count == 1
                    or (
                        previous.get("no_publication") is True
                        and previous.get("send_count") == before.send_count - 1
                        and previous.get("request_fingerprint")
                        == before.request_fingerprint
                    )
                )
                and not self._has_receipt(before)
            )
            saved = self.record_publication(
                request_id,
                revision=revision,
                publisher_token=publisher_token,
                outcome="confirmed"
                if OcrDeliveryReceipt.objects.using(self.using)
                .filter(
                    attempt=before,
                    disposition="received",
                )
                .exists()
                else outcome,
            )
            evidence = {
                "version": 1,
                "request_fingerprint": saved.request_fingerprint,
                "reservation_revision": revision,
                "publisher_token": str(publisher_token),
                "send_count": saved.send_count,
                "status": outcome,
                "safe_code": safe_code,
                "no_publication": no_publication,
            }
            rejection = (
                dict(evidence)
                if outcome == "rejected"
                else previous.get("last_rejection")
            )
            if rejection is not None:
                evidence["last_rejection"] = rejection
            saved.recovery_metadata = {
                **saved.recovery_metadata,
                "g5_publication": evidence,
            }
            saved.save(using=self.using, update_fields=["recovery_metadata"])
            return saved

    def definitive_rejection(self, attempt):
        """Return no-publication proof only when every retained send and receipt check excludes remote admission.

        Args:
            attempt: Durable immutable request and publication state.
        """
        self._check_intent(attempt)
        proof = attempt.recovery_metadata.get("g5_publication", {})
        if not isinstance(proof, dict):
            return None
        if (
            proof.get("version") != 1
            or proof.get("no_publication") is not True
            or proof.get("status") != "rejected"
            or proof.get("safe_code")
            not in _CONNECTOR_ERROR_CODES | {"PUBLICATION_REJECTED"}
            or proof.get("request_fingerprint") != attempt.request_fingerprint
            or proof.get("send_count") != attempt.send_count
            or type(proof.get("reservation_revision")) is not int
            or not 0 < proof["reservation_revision"] < attempt.revision
            or attempt.ever_unknown
            or attempt.ever_confirmed
            or attempt.publisher_token is not None
            or attempt.publisher_expires_at is not None
            or attempt.publication_state
            not in {PublicationState.REJECTED, PublicationState.HELD}
            or (
                attempt.publication_state == PublicationState.HELD
                and attempt.hold_reason
                not in {"PUBLICATION_EXHAUSTED", "PUBLICATION_REJECTED"}
            )
            or self._has_receipt(attempt)
        ):
            return None
        return proof

    def comparison_evidence(self, request_id, reference, report=None):
        """Lock and bind immutable compare references/reports to the committed receipt.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            reference: Operator audit reference or held legacy comparison reference, according to this operation.
            report: Optional immutable compare-only report from the ACL.
        """
        with transaction.atomic(using=self.using):
            attempt = (
                OcrDeliveryAttempt.objects.using(self.using)
                .select_for_update()
                .get(pk=request_id)
            )
            self._check_intent(attempt)
            receipt = (
                OcrDeliveryReceipt.objects.using(self.using)
                .filter(attempt=attempt, disposition="received")
                .first()
            )
            if receipt is None:
                raise DeliveryConflict("COMPARISON_RECEIPT_REQUIRED")
            metadata = dict(attempt.recovery_metadata)
            evidence = metadata.get("i6_comparison")
            if evidence is None:
                evidence = {
                    "reference": reference,
                    "receipt_id": receipt.pk,
                    "report": None,
                }
            elif (
                _json(evidence["reference"]) != _json(reference)
                or evidence["receipt_id"] != receipt.pk
            ):
                raise DeliveryConflict("COMPARISON_REFERENCE_CONFLICT")
            if report is not None:
                if (
                    report.get("request_id") != str(attempt.pk)
                    or report.get("receipt_id") != receipt.pk
                    or report.get("version") != 1
                    or report.get("classification")
                    not in {"exact", "semantic", "deviation", "not_verified"}
                ):
                    raise DeliveryConflict("COMPARISON_REPORT_BINDING")
                if evidence["report"] is not None and _json(
                    evidence["report"],
                ) != _json(report):
                    raise DeliveryConflict("COMPARISON_REPORT_CONFLICT")
                evidence = {**evidence, "report": report}
            metadata["i6_comparison"] = evidence
            attempt.recovery_metadata = metadata
            attempt.save(using=self.using, update_fields=["recovery_metadata"])
            return attempt, receipt, evidence["report"]

    def register_intent(self, intent, *, route_revision):
        """Persist only compare-purpose stable intent through this generic connector store.

        Args:
            intent: Saved Django-owned request context, options and original input descriptor.
            route_revision: Saved route revision identifying the accepted integration semantics.
        """
        context = intent["context"]
        if context["purpose"] != "compare" or not route_revision:
            raise ValueError("RECEIPT_ONLY_REQUIRED")
        raw = _json(intent)
        defaults = {
            "request_event_id": UUID(context["event_id"]),
            "generation": context["attempt_generation"],
            "correlation_id": UUID(context["correlation_id"]),
            "request_body": raw,
            "request_fingerprint": _digest(raw),
            "route_revision": route_revision,
        }
        try:
            with transaction.atomic(using=self.using):
                attempt, created = OcrDeliveryAttempt.objects.using(
                    self.using,
                ).get_or_create(pk=UUID(context["request_id"]), defaults=defaults)
                if not created and (
                    attempt.request_body != raw
                    or attempt.route_revision != route_revision
                ):
                    raise DeliveryConflict("REQUEST_CONFLICT")
                return attempt
        except IntegrityError as error:
            raise DeliveryConflict("REQUEST_CONFLICT") from error

    def _check_intent(self, attempt):
        """Verify serialized intent fingerprint and compare-purpose request identity.

        Args:
            attempt: Durable immutable request and publication state.
        """
        if _digest(attempt.request_body) != attempt.request_fingerprint:
            raise DeliveryConflict("INTENT_CORRUPT")
        context = json.loads(attempt.request_body)["context"]
        if context["request_id"] != str(attempt.pk) or context["purpose"] != "compare":
            raise DeliveryConflict("INTENT_CORRUPT")

    def commit_candidate(self, attempt, candidate):
        """Commit a checked receipt or matching duplicate transactionally before confirmation.

        Conflicting event, body or attempt identity raises DeliveryConflict. Quarantine
        receipts retain safe metadata rather than untrusted body content.

        Args:
            attempt: Durable immutable request and publication state.
            candidate: Checked ACL delivery observation and ephemeral confirmation evidence.
        """
        disposition = candidate["disposition"]
        if disposition not in {"received", "quarantined"}:
            raise DeliveryConflict("RECEIPT_DISPOSITION")
        raw = candidate.get("body")
        event_id = candidate.get("event_id")
        digest = candidate["body_digest"]
        reason = candidate.get("safe_code") or ""
        if disposition == "received":
            if not isinstance(raw, str) or _digest(raw) != digest or not event_id:
                raise DeliveryConflict("RECEIPT_DIGEST")
            event_id = UUID(event_id)
        elif raw is not None or event_id is not None or not reason:
            raise DeliveryConflict("RECEIPT_DISPOSITION")
        source = {
            "stream_name": candidate["stream"],
            "group_name": candidate["group"],
            "entry_id": candidate["entry_id"],
            "body_digest": digest,
        }
        try:
            with transaction.atomic(using=self.using):
                OcrDeliveryAttempt.objects.using(self.using).select_for_update().get(
                    pk=attempt.pk,
                )
                existing = (
                    OcrDeliveryReceipt.objects.using(self.using)
                    .filter(
                        **source,
                    )
                    .first()
                )
                if existing is None and disposition == "received":
                    existing = (
                        OcrDeliveryReceipt.objects.using(self.using)
                        .filter(
                            attempt=attempt,
                            disposition="received",
                        )
                        .first()
                    )
                if existing is not None:
                    if (
                        existing.attempt_id != attempt.pk
                        or existing.disposition != disposition
                        or existing.body_digest != digest
                        or existing.event_id != event_id
                        or existing.body != raw
                    ):
                        raise DeliveryConflict("RECEIPT_CONFLICT")
                    return existing
                return OcrDeliveryReceipt.objects.using(self.using).create(
                    attempt=attempt,
                    producer="ocr-service" if disposition == "received" else None,
                    event_id=event_id,
                    body=raw,
                    disposition=disposition,
                    reason=reason,
                    **source,
                )
        except IntegrityError as error:
            raise DeliveryConflict("RECEIPT_CONFLICT") from error


class OcrDeliveryCoordinator:
    """Coordinate committed send reservations and receipt-before-ACK HTTP operations."""

    wire_version = 1

    def __init__(
        self,
        store,
        client,
        *,
        enabled=False,
        comparison_enabled=False,
        send_timeout_seconds=5,
        maximum_sends=3,
    ):
        """Require finite send timeout/attempt bounds and bind the durable store and C# client.

        Args:
            store: Django-owned durable intent/receipt or canonical coordination store.
            client: Bounded authenticated C# connector client.
            enabled: Explicit admission/connector capability switch.
            comparison_enabled: Explicit compare-only capability gate.
            send_timeout_seconds: Finite per-send timeout retained by the publication policy.
            maximum_sends: Finite maximum number of reserved sends.
        """
        if not 0 < send_timeout_seconds <= 5 or not 1 <= maximum_sends <= 3:
            raise ValueError("CONNECTOR_TIMEOUT")
        self.store = store
        self.client = client
        self.enabled = enabled
        self.comparison_enabled = comparison_enabled
        self.send_timeout = send_timeout_seconds
        self.maximum_sends = maximum_sends

    def _ready(self):
        """Require explicit enablement and a committed transaction boundary before external connector I/O."""
        if not self.enabled:
            raise ValueError("CONNECTOR_DISABLED")
        if connections[self.store.using].in_atomic_block:
            raise DeliveryConflict("CONNECTOR_REQUIRES_COMMITTED_TRANSACTIONS")

    def compare(self, request_id, reference):
        """Reuse a stored comparison report or request and bind one compare-only ACL report.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            reference: Operator audit reference or held legacy comparison reference, according to this operation.
        """
        self._ready()
        if not self.comparison_enabled:
            raise ValueError("COMPARISON_DISABLED")
        attempt, receipt, saved = self.store.comparison_evidence(
            request_id,
            reference,
        )
        if saved is not None:
            return saved
        response = self.client.call(
            {
                "version": 1,
                "intent": json.loads(attempt.request_body),
                "receipt": {
                    "receipt_id": receipt.pk,
                    "event_id": str(receipt.event_id),
                    "body_digest": receipt.body_digest,
                    "disposition": receipt.disposition,
                },
                "outcome": receipt.body,
                "reference": reference,
            },
            comparison=True,
        )
        return self.store.comparison_evidence(request_id, reference, response)[2]

    def dispatch(self, request_id):
        """Reserve a bounded send before calling the ACL and persist confirmed, rejected or unknown publication knowledge.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        self._ready()
        attempt = self.store.get(request_id)
        self.store._check_intent(attempt)
        if (
            attempt.ever_confirmed
            or OcrDeliveryReceipt.objects.using(self.store.using)
            .filter(
                attempt=attempt,
                disposition="received",
            )
            .exists()
        ):
            return "confirmed"
        if self.store.definitive_rejection(attempt) is not None:
            return "rejected"
        if (
            attempt.send_count >= self.maximum_sends
            or attempt.publication_state == PublicationState.HELD
        ):
            if attempt.publication_state != PublicationState.HELD:
                self.store.hold(
                    attempt.pk,
                    revision=attempt.revision,
                    reason="PUBLICATION_EXHAUSTED",
                )
            return "held"
        intent = json.loads(attempt.request_body)
        expires = datetime.fromisoformat(
            intent["admission_expires_at"].replace("Z", "+00:00"),
        )
        now = timezone.now()
        if now >= expires:
            self.store.hold(
                attempt.pk,
                revision=attempt.revision,
                reason="PUBLICATION_DEADLINE",
            )
            return "held"
        token = uuid4()
        attempt = self.store.reserve_publication(
            attempt.pk,
            revision=attempt.revision,
            publisher_token=token,
            deadline=expires,
            lease_until=min(expires, now + timedelta(seconds=self.send_timeout)),
            now=now,
        )
        reservation = {
            "publisher_token": str(token),
            "revision": attempt.revision,
            "send_count": attempt.send_count,
            "lease_until": attempt.publisher_expires_at.isoformat(),
        }
        safe_code = None
        try:
            response = self.client.call(
                {
                    "version": self.wire_version,
                    "operation": "dispatch",
                    "intent": intent,
                    "reservation": reservation,
                },
            )
            outcome = response["status"]
            if outcome not in {"confirmed", "unknown", "rejected"}:
                outcome = "unknown"
            if outcome == "rejected":
                code = response.get("safe_code")
                safe_code = (
                    code
                    if isinstance(code, str) and code in _CONNECTOR_ERROR_CODES
                    else "PUBLICATION_REJECTED"
                )
            elif outcome == "unknown":
                safe_code = "PUBLICATION_UNKNOWN"
        except Exception as error:
            outcome = "unknown"
            safe_code = (
                error.safe_code
                if isinstance(error, OcrConnectorHttpError)
                else "CONNECTOR_CALL_FAILED"
            )
        saved = self.store.record_dispatch(
            attempt.pk,
            revision=attempt.revision,
            publisher_token=token,
            outcome=outcome,
            safe_code=safe_code,
        )
        if outcome != "confirmed":
            logger.warning(
                "OCR publication outcome: status=%s safe_code=%s request_id=%s correlation_id=%s revision=%s send_count=%s",
                outcome,
                safe_code,
                saved.pk,
                saved.correlation_id,
                saved.revision,
                saved.send_count,
            )
        return saved.publication_state

    def receive(self, request_id):
        """Commit the returned candidate receipt before sending its ephemeral confirmation handle to the ACL.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        self._ready()
        attempt = self.store.get(request_id)
        self.store._check_intent(attempt)
        intent = json.loads(attempt.request_body)
        response = self.client.call(
            {"version": self.wire_version, "operation": "receive", "intent": intent},
        )
        if response["status"] != "candidate":
            return response["status"]
        receipt = self.store.commit_candidate(attempt, response)
        confirmation = {
            "receipt_id": receipt.pk,
            "event_id": str(receipt.event_id) if receipt.event_id else None,
            "body_digest": receipt.body_digest,
            "disposition": receipt.disposition,
        }
        return self.client.call(
            {
                "version": self.wire_version,
                "operation": "confirm",
                "intent": intent,
                "confirmation_handle": response["confirmation_handle"],
                "receipt": confirmation,
            },
        )["status"]


class _NoRedirect(HTTPRedirectHandler):
    """Prevent credential-bearing connector or identity-provider requests from following redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Refuse the redirect so the configured origin remains the request boundary.

        Args:
            req: Original redirect request; redirects are refused.
            fp: Redirect response stream supplied by urllib.
            code: Stable safe failure classification or observed redirect status.
            msg: Redirect status description; not retained as a credential-bearing diagnostic.
            headers: Redirect response headers supplied by urllib.
            newurl: Proposed redirected origin, which this client refuses.
        """
        return None


class OcrConnectorHttpClient:
    """Bounded HTTPS machine client for the existing C# ACL connector."""

    def __init__(
        self,
        endpoint,
        authority,
        secret_file,
        ca_file,
        *,
        timeout=2,
        maximum_response_bytes=131072,
    ):
        """Validate HTTPS origins and initialize CA-verified transport without proxies or redirects.

        Args:
            endpoint: Configured HTTPS ACL connector origin/path.
            authority: Configured HTTPS machine-token issuer.
            secret_file: Private machine-client credential file path; never the secret value.
            ca_file: Configured TLS trust-anchor file path.
            timeout: Finite attempt or transport wait bound.
            maximum_response_bytes: Finite serialized connector response bound.
        """
        for url in (endpoint, authority):
            parsed = urlsplit(url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("CONNECTOR_HTTPS_REQUIRED")
        self.endpoint = endpoint
        self.authority = authority
        self.secret_file = secret_file
        self.context = ssl.create_default_context(cafile=ca_file)
        self.opener = build_opener(
            ProxyHandler({}),
            HTTPSHandler(context=self.context),
            _NoRedirect(),
        )
        if not 1 <= maximum_response_bytes <= 67108864:
            raise ValueError("CONNECTOR_RESPONSE_SIZE")
        self.maximum_response_bytes = maximum_response_bytes
        self.timeout = timeout

    @sensitive_variables()
    def configuration_call(self, endpoint, payload=None, *, policy=False):
        correlation = str(uuid4())
        with Path(self.secret_file).open() as secret:
            form = urlencode(
                {
                    "grant_type": "client_credentials",
                    "client_id": "paperless-django-ocr",
                    "client_secret": secret.read().strip(),
                    "scope": "ocr.dispatch" if policy else "ocr.config.manage",
                },
            ).encode()
        token_request = Request(
            self.authority + "/protocol/openid-connect/token",
            data=form,
            headers={"X-Correlation-ID": correlation},
        )
        try:
            with self.opener.open(token_request, timeout=self.timeout) as response:
                token_body = response.read(65537)
                if len(token_body) > 65536:
                    raise ValueError("CONNECTOR_RESPONSE_SIZE")
                token = json.loads(token_body)["access_token"]
        except HTTPError as error:
            error.close()
            raise OcrConnectorHttpError(
                503,
                "OCR_CONFIGURATION_AUTHENTICATION",
            ) from None
        request = Request(
            endpoint,
            data=_json(payload).encode() if payload is not None else None,
            method="PUT" if payload is not None else "GET",
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json",
                "X-Correlation-ID": correlation,
            },
        )
        with self.opener.open(request, timeout=self.timeout) as response:
            raw = response.read(self.maximum_response_bytes + 1)
            if len(raw) > self.maximum_response_bytes:
                raise ValueError("CONNECTOR_RESPONSE_SIZE")
            return json.loads(raw)

    def check_available(self):
        """Probe only ACL liveness before registration and classify conclusive availability failures.

        TLS errors and unexpected HTTP errors propagate; they are not proof that local
        fallback is safe after any remote registration.
        """
        from documents.ocr_backend import RemoteUnavailableBeforeAdmission

        parsed = urlsplit(self.endpoint)
        request = Request(f"{parsed.scheme}://{parsed.netloc}/health/live")
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                response.read(1024)
        except HTTPError as error:
            if error.code not in {502, 503, 504}:
                raise
            raise RemoteUnavailableBeforeAdmission from None
        except URLError as error:
            if isinstance(error.reason, ssl.SSLError):
                raise
            raise RemoteUnavailableBeforeAdmission from None
        except (TimeoutError, ConnectionError):
            raise RemoteUnavailableBeforeAdmission from None

    def call(self, payload, *, comparison=False):
        """Obtain a short-lived machine token, send correlated connector JSON and bound/sanitize the response.

        Args:
            payload: Saved connector/checkpoint representation for the selected operation.
            comparison: Whether to call the explicit compare-only endpoint.
        """
        with Path(self.secret_file).open() as secret:
            form = urlencode(
                {
                    "grant_type": "client_credentials",
                    "client_id": "paperless-django-ocr",
                    "client_secret": secret.read().strip(),
                    "scope": "ocr.dispatch",
                },
            ).encode()
        token_request = Request(
            self.authority + "/protocol/openid-connect/token",
            data=form,
        )
        with self.opener.open(token_request, timeout=self.timeout) as response:
            token = json.load(response)["access_token"]
        request = Request(
            self.endpoint.rstrip("/") + "/comparison" if comparison else self.endpoint,
            data=_json(payload).encode(),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + token,
                "X-Correlation-ID": payload["intent"]["context"]["correlation_id"],
            },
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                raw = response.read(self.maximum_response_bytes + 1)
                if len(raw) > self.maximum_response_bytes:
                    raise ValueError("CONNECTOR_RESPONSE_SIZE")
                return json.loads(raw)
        except HTTPError as error:
            safe_code = "CONNECTOR_HTTP_ERROR"
            try:
                raw = error.read(1025)
                detail = json.loads(raw) if len(raw) <= 1024 else None
                code = detail.get("error") if isinstance(detail, dict) else None
                if isinstance(code, str) and code in _CONNECTOR_ERROR_CODES:
                    safe_code = code
            except (ValueError, OSError):
                pass
            finally:
                error.close()
            operation = payload.get("operation")
            if operation not in {"dispatch", "receive", "confirm", "materialize"}:
                operation = "other"
            context = payload["intent"]["context"]
            logger.warning(
                "OCR connector HTTP failure: operation=%s status=%s safe_code=%s "
                "request_id=%s correlation_id=%s",
                operation,
                error.code,
                safe_code,
                _diagnostic_identity(context.get("request_id")),
                _diagnostic_identity(context.get("correlation_id")),
            )
            raise OcrConnectorHttpError(error.code, safe_code) from None


def configured_connector(store):
    """Compose the explicitly enabled active client with required finite dispatch settings.

    Args:
        store: Django-owned durable intent/receipt or canonical coordination store.
    """
    if not get_bool_from_env("PAPERLESS_OCR_G5_CONNECTOR_ENABLED"):
        return None
    if not all(
        name in os.environ
        for name in (
            "PAPERLESS_OCR_I3_MAXIMUM_SENDS",
            "PAPERLESS_OCR_I3_SEND_TIMEOUT_SECONDS",
        )
    ):
        raise ValueError("CONNECTOR_POLICY_REQUIRED")
    timeout = get_float_from_env("PAPERLESS_OCR_I3_SEND_TIMEOUT_SECONDS")
    return OcrDeliveryCoordinator(
        store,
        OcrConnectorHttpClient(
            os.environ["PAPERLESS_OCR_G5_CONNECTOR_URL"],
            os.environ["PAPERLESS_OCR_G5_AUTHORITY"],
            os.environ["PAPERLESS_OCR_G5_SECRET_FILE"],
            os.environ["PAPERLESS_OCR_G5_CA_FILE"],
            timeout=timeout,
        ),
        enabled=True,
        comparison_enabled=get_bool_from_env("PAPERLESS_OCR_COMPARISON_ENABLED"),
        send_timeout_seconds=timeout,
        maximum_sends=get_int_from_env("PAPERLESS_OCR_I3_MAXIMUM_SENDS"),
    )
