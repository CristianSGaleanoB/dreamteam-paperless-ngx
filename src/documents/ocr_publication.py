from __future__ import annotations

import logging
import math
import os
import random
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import TYPE_CHECKING
from typing import Protocol
from uuid import uuid4

from django.utils import timezone

from documents.ocr_delivery import DeliveryConflict
from documents.ocr_delivery_models import PublicationState
from paperless.settings.parsers import get_float_from_env
from paperless.settings.parsers import get_int_from_env
from paperless.settings.parsers import get_list_from_env

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime
    from uuid import UUID

    from documents.ocr_delivery import DeliveryStore
    from documents.ocr_delivery_models import OcrDeliveryAttempt

logger = logging.getLogger("paperless.ocr_publication")

ENVIRONMENT = {
    "maximum_sends": "PAPERLESS_OCR_I3_MAXIMUM_SENDS",
    "send_timeout_seconds": "PAPERLESS_OCR_I3_SEND_TIMEOUT_SECONDS",
    "deadline_seconds": "PAPERLESS_OCR_I3_PUBLICATION_DEADLINE_SECONDS",
    "retry_jitter_caps_seconds": "PAPERLESS_OCR_I3_RETRY_JITTER_CAPS_SECONDS",
    "circuit_failure_threshold": "PAPERLESS_OCR_I3_CIRCUIT_FAILURE_THRESHOLD",
    "circuit_cooldown_seconds": "PAPERLESS_OCR_I3_CIRCUIT_COOLDOWN_SECONDS",
}

HOLD_REJECTED = "PUBLICATION_REJECTED"
HOLD_EXHAUSTED = "PUBLICATION_EXHAUSTED"
HOLD_DEADLINE = "PUBLICATION_DEADLINE"


class PolicyError(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class AdmissionRefused(Exception):
    pass


class PublicationRejected(Exception):
    pass


class PublicationTransport(Protocol):
    def send(self, body: str, *, timeout: float) -> None: ...


class PublicationOutcome(StrEnum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    EXHAUSTED = "exhausted"
    HELD = "held"


def _positive_finite(value: object) -> bool:
    return (
        isinstance(value, float | int)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    )


def _positive_integer(value: object) -> bool:
    return type(value) is int and value >= 1


@dataclass(frozen=True)
class PublicationPolicy:
    maximum_sends: int
    send_timeout_seconds: float
    deadline_seconds: float
    retry_jitter_caps_seconds: tuple[float, ...]
    circuit_failure_threshold: int
    circuit_cooldown_seconds: float

    def __post_init__(self) -> None:
        caps = self.retry_jitter_caps_seconds
        valid = (
            _positive_integer(self.maximum_sends)
            and _positive_finite(self.send_timeout_seconds)
            and _positive_finite(self.deadline_seconds)
            and self.send_timeout_seconds <= self.deadline_seconds
            and isinstance(caps, tuple)
            and len(caps) == self.retries
            and all(cap == 0 or _positive_finite(cap) for cap in caps)
            and _positive_integer(self.circuit_failure_threshold)
            and _positive_finite(self.circuit_cooldown_seconds)
        )
        if not valid:
            raise PolicyError("PUBLICATION_POLICY_INVALID")

    @property
    def retries(self) -> int:
        return self.maximum_sends - 1

    @classmethod
    def from_environment(cls) -> PublicationPolicy:
        present = [variable in os.environ for variable in ENVIRONMENT.values()]
        if not any(present):
            raise PolicyError("PUBLICATION_POLICY_MISSING")
        if not all(present):
            raise PolicyError("PUBLICATION_POLICY_INCOMPLETE")
        try:
            caps = get_list_from_env(
                ENVIRONMENT["retry_jitter_caps_seconds"],
                remove_empty=False,
                required=True,
            )
            return cls(
                maximum_sends=get_int_from_env(ENVIRONMENT["maximum_sends"]),
                send_timeout_seconds=get_float_from_env(
                    ENVIRONMENT["send_timeout_seconds"],
                ),
                deadline_seconds=get_float_from_env(ENVIRONMENT["deadline_seconds"]),
                retry_jitter_caps_seconds=tuple(float(cap) for cap in caps),
                circuit_failure_threshold=get_int_from_env(
                    ENVIRONMENT["circuit_failure_threshold"],
                ),
                circuit_cooldown_seconds=get_float_from_env(
                    ENVIRONMENT["circuit_cooldown_seconds"],
                ),
            )
        except ValueError as error:
            raise PolicyError("PUBLICATION_POLICY_INVALID") from error


def classify(attempt: OcrDeliveryAttempt) -> PublicationOutcome:
    if (
        attempt.ever_confirmed
        or attempt.publication_state == PublicationState.CONFIRMED
    ):
        return PublicationOutcome.CONFIRMED
    state = attempt.publication_state
    if state == PublicationState.PENDING:
        return PublicationOutcome.PENDING
    if state == PublicationState.REJECTED:
        return PublicationOutcome.REJECTED
    if state == PublicationState.UNKNOWN:
        return PublicationOutcome.UNKNOWN
    if attempt.hold_reason in {HOLD_EXHAUSTED, HOLD_DEADLINE}:
        return PublicationOutcome.EXHAUSTED
    if attempt.hold_reason == HOLD_REJECTED:
        return (
            PublicationOutcome.UNKNOWN
            if attempt.ever_unknown
            else PublicationOutcome.REJECTED
        )
    return PublicationOutcome.HELD


class AdmissionCircuit:
    def __init__(
        self,
        *,
        failure_threshold: int,
        cooldown_seconds: float,
        clock: Callable[[], datetime],
    ) -> None:
        self._threshold = failure_threshold
        self._cooldown = timedelta(seconds=cooldown_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self._failures = 0
        self._opened_at: datetime | None = None
        self._probe_reserved = False
        self._probe: UUID | None = None

    def acquire(self) -> bool:
        with self._lock:
            if self._opened_at is None:
                return False
            if not self._probe_reserved and (
                self._clock() - self._opened_at >= self._cooldown
            ):
                self._probe_reserved = True
                return True
            raise AdmissionRefused("ADMISSION_CIRCUIT_OPEN")

    def bind_probe(self, request_id: UUID) -> None:
        with self._lock:
            self._probe = request_id

    def release_probe(self) -> None:
        with self._lock:
            self._probe_reserved = False
            self._probe = None

    def record(self, request_id: UUID, outcome: PublicationOutcome) -> None:
        confirmed = outcome == PublicationOutcome.CONFIRMED
        with self._lock:
            if self._opened_at is None:
                self._failures = 0 if confirmed else self._failures + 1
                if self._failures >= self._threshold:
                    self._open()
            elif self._probe is not None and request_id == self._probe:
                if confirmed:
                    self._opened_at = None
                    self._failures = 0
                else:
                    self._open()
                self._probe_reserved = False
                self._probe = None

    def _open(self) -> None:
        self._opened_at = self._clock()
        self._probe_reserved = False
        self._probe = None


class OcrPublisher:
    def __init__(
        self,
        store: DeliveryStore,
        transport: PublicationTransport,
        policy: PublicationPolicy,
        *,
        clock: Callable[[], datetime] = timezone.now,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[float, float], float] = random.uniform,
    ) -> None:
        self.store = store
        self.transport = transport
        self.policy = policy
        self._clock = clock
        self._sleep = sleep
        self._jitter = jitter
        self.circuit = AdmissionCircuit(
            failure_threshold=policy.circuit_failure_threshold,
            cooldown_seconds=policy.circuit_cooldown_seconds,
            clock=clock,
        )

    def admit(self, raw: str, *, route_revision: str) -> OcrDeliveryAttempt:
        probe = self.circuit.acquire()
        try:
            attempt = self.store.register(raw, route_revision=route_revision)
        except BaseException:
            if probe:
                self.circuit.release_probe()
            raise
        if probe:
            self.circuit.bind_probe(attempt.pk)
        return attempt

    def publish(self, request_id: UUID) -> PublicationOutcome:
        outcome = self._publish(request_id)
        if outcome is None:
            return PublicationOutcome.UNKNOWN
        self.circuit.record(request_id, outcome)
        return outcome

    def resume(self, *, limit: int) -> dict[UUID, PublicationOutcome]:
        return {
            attempt.pk: self.publish(attempt.pk)
            for attempt in self.store.resumable_publications(limit=limit)
        }

    def recover(self, request_id: UUID, *, operation_id: UUID) -> PublicationOutcome:
        outcome = self._publish(request_id, recovery_operation_id=operation_id)
        return PublicationOutcome.UNKNOWN if outcome is None else outcome

    def _publish(
        self,
        request_id: UUID,
        *,
        recovery_operation_id=None,
    ) -> PublicationOutcome | None:
        attempt = self.store.get(request_id)
        allowance = self.store.publication_context(
            attempt,
            operation_id=recovery_operation_id,
        )
        maximum_sends = (
            allowance.additional_sends if allowance else self.policy.maximum_sends
        )
        starting_count = allowance.starting_send_count if allowance else 0
        send_timeout = (
            allowance.send_timeout_seconds
            if allowance
            else self.policy.send_timeout_seconds
        )
        jitter_caps = (
            allowance.retry_jitter_caps_seconds
            if allowance
            else self.policy.retry_jitter_caps_seconds
        )
        while True:
            self.store.publication_context(attempt, operation_id=recovery_operation_id)
            state = attempt.publication_state
            if attempt.ever_confirmed or state == PublicationState.CONFIRMED:
                return classify(attempt)
            if state == PublicationState.HELD and allowance is None:
                return classify(attempt)
            if state == PublicationState.REJECTED:
                attempt = self._hold(attempt, HOLD_REJECTED)
                return classify(attempt)
            sends = attempt.send_count - starting_count
            if sends >= maximum_sends:
                attempt = self._hold(attempt, HOLD_EXHAUSTED)
                return classify(attempt)
            deadline = (
                allowance.expires_at if allowance else attempt.publication_deadline
            )
            if sends:
                self._back_off(
                    sends=sends,
                    caps=jitter_caps,
                    deadline=deadline,
                )
            now = self._clock()
            if deadline is not None and now >= deadline:
                attempt = self._hold(attempt, HOLD_DEADLINE)
                return classify(attempt)
            if deadline is None:
                deadline = now + timedelta(seconds=self.policy.deadline_seconds)
            timeout = min(
                send_timeout,
                (deadline - now).total_seconds(),
            )
            token = uuid4()
            try:
                attempt = self.store.reserve_publication(
                    request_id,
                    revision=attempt.revision,
                    publisher_token=token,
                    deadline=deadline,
                    lease_until=now + timedelta(seconds=timeout),
                    now=now,
                    recovery_operation_id=recovery_operation_id,
                    clock=self._clock,
                )
            except DeliveryConflict as error:
                if str(error) == "INTENT_CORRUPT":
                    raise
                if str(error) == "PUBLICATION_IN_FLIGHT":
                    return None
                attempt = self.store.get(request_id)
                if allowance is not None:
                    if attempt.ever_confirmed:
                        return PublicationOutcome.CONFIRMED
                    raise
                continue
            now = self._clock()
            timeout = min(
                timeout,
                (deadline - now).total_seconds(),
                (attempt.publisher_expires_at - now).total_seconds(),
            )
            if timeout <= 0:
                attempt = self._hold(attempt, HOLD_DEADLINE)
                return classify(attempt)
            outcome = self._send(attempt.request_body, timeout=timeout)
            try:
                attempt = self.store.record_publication(
                    request_id,
                    revision=attempt.revision,
                    publisher_token=token,
                    outcome=outcome,
                )
            except DeliveryConflict:
                attempt = self.store.get(request_id)
                if allowance is not None and not attempt.ever_confirmed:
                    raise
                continue
            if outcome == PublicationState.REJECTED:
                attempt = self._hold(attempt, HOLD_REJECTED)
                return classify(attempt)

    def _send(self, body: str, *, timeout: float) -> PublicationState:
        try:
            self.transport.send(body, timeout=timeout)
        except PublicationRejected:
            return PublicationState.REJECTED
        except Exception as error:
            logger.warning(
                "OCR I3 publication outcome unknown after %s",
                type(error).__name__,
            )
            return PublicationState.UNKNOWN
        return PublicationState.CONFIRMED

    def _back_off(
        self,
        *,
        sends: int,
        caps: tuple[float, ...],
        deadline: datetime | None,
    ) -> None:
        cap = caps[sends - 1]
        delay = self._jitter(0, cap)
        if deadline is not None:
            remaining = (deadline - self._clock()).total_seconds()
            delay = min(delay, max(remaining, 0))
        if delay > 0:
            self._sleep(delay)

    def _hold(self, attempt: OcrDeliveryAttempt, reason: str) -> OcrDeliveryAttempt:
        try:
            return self.store.hold(attempt.pk, revision=attempt.revision, reason=reason)
        except DeliveryConflict:
            return self.store.get(attempt.pk)


def configured_publisher(
    store: DeliveryStore,
    transport: PublicationTransport,
    **dependencies,
) -> OcrPublisher | None:
    try:
        policy = PublicationPolicy.from_environment()
    except PolicyError as error:
        logger.warning("OCR I3 publisher inactive: %s", error.code)
        return None
    return OcrPublisher(store, transport, policy, **dependencies)
