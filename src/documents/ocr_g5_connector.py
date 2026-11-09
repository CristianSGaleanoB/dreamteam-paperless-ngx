from __future__ import annotations

import hashlib
import json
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

from documents.ocr_delivery import DeliveryConflict
from documents.ocr_delivery import DeliveryStore
from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_delivery_models import PublicationState
from paperless.settings.parsers import get_bool_from_env
from paperless.settings.parsers import get_float_from_env
from paperless.settings.parsers import get_int_from_env


def _digest(raw):
    return hashlib.sha256(raw.encode()).hexdigest()


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


class G5ReceiptStore(DeliveryStore):
    def comparison_evidence(self, request_id, reference, report=None):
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
        if _digest(attempt.request_body) != attempt.request_fingerprint:
            raise DeliveryConflict("INTENT_CORRUPT")
        context = json.loads(attempt.request_body)["context"]
        if context["request_id"] != str(attempt.pk) or context["purpose"] != "compare":
            raise DeliveryConflict("INTENT_CORRUPT")

    def commit_candidate(self, attempt, candidate):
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


class G5DjangoConnector:
    wire_version = 1

    def __init__(
        self,
        store,
        client,
        *,
        enabled=False,
        comparison_enabled=False,
        send_timeout_seconds=2,
        maximum_sends=3,
    ):
        if not 0 < send_timeout_seconds <= 2 or not 1 <= maximum_sends <= 3:
            raise ValueError("CONNECTOR_TIMEOUT")
        self.store = store
        self.client = client
        self.enabled = enabled
        self.comparison_enabled = comparison_enabled
        self.send_timeout = send_timeout_seconds
        self.maximum_sends = maximum_sends

    def _ready(self):
        if not self.enabled:
            raise ValueError("CONNECTOR_DISABLED")
        if connections[self.store.using].in_atomic_block:
            raise DeliveryConflict("CONNECTOR_REQUIRES_COMMITTED_TRANSACTIONS")

    def compare(self, request_id, reference):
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
        self._ready()
        attempt = self.store.get(request_id)
        self.store._check_intent(attempt)
        if attempt.ever_confirmed:
            return "confirmed"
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
        except Exception:
            outcome = "unknown"
        saved = self.store.record_publication(
            attempt.pk,
            revision=attempt.revision,
            publisher_token=token,
            outcome=outcome,
        )
        return saved.publication_state

    def receive(self, request_id):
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
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class G5HttpClient:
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

    def check_available(self):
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
        with self.opener.open(request, timeout=self.timeout) as response:
            raw = response.read(self.maximum_response_bytes + 1)
            if len(raw) > self.maximum_response_bytes:
                raise ValueError("CONNECTOR_RESPONSE_SIZE")
            return json.loads(raw)


def configured_connector(store):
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
    return G5DjangoConnector(
        store,
        G5HttpClient(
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
