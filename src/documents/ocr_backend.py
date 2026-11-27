"""Select legacy or service OCR admission while preserving retained remote obligations.

The public backend switch gates new work, not recovery of already admitted work.
Safe pre-admission availability failures can select legacy; uncertain publication
or application remains remote and is reported through structured lifecycle events.
"""

import json
import logging

from django.conf import settings

logger = logging.getLogger("paperless.ocr")
_observed_preference = None


class RemoteUnavailableBeforeAdmission(Exception):
    """Identify conclusive connector unavailability before any remote intent is registered."""
    pass


def admission_enabled(capability):
    """Apply the explicit public destination switch to one new-work capability gate.

    Args:
        capability: Existing Django setting naming the new-work admission capability.
    """
    if (
        getattr(settings, "OCR_SERVICE_MICROSERVICE_CONFIGURED", False)
        and not settings.OCR_SERVICE_MICROSERVICE
    ):
        return False
    return getattr(settings, capability, False)


def existing_application_enabled():
    """Allow retained existing-document application under its coordination and destination settings."""
    return getattr(settings, "OCR_G1_ENABLED", False) and (
        getattr(settings, "OCR_I7_APPLICATION_ENABLED", False)
        or getattr(settings, "OCR_SERVICE_MICROSERVICE_CONFIGURED", False)
    )


def event(name, *, backend, cohort, attempt=None, level=logging.INFO, **fields):
    """Emit structured backend lifecycle evidence with optional stable attempt identity.

    Args:
        name: Safe field/event name selected by the containing operation.
        backend: Selected legacy or remote destination.
        cohort: Scoped route/cohort used for structured lifecycle evidence.
        attempt: Durable immutable request and publication state.
        level: Existing logging level for this lifecycle observation.
        fields: Original field selection or non-sensitive event metadata, as required by this operation.
    """
    record = {"event": name, "backend": backend, "cohort": cohort, **fields}
    if attempt is not None:
        record.update(
            request_id=str(attempt.pk),
            correlation_id=str(attempt.correlation_id),
            generation=attempt.generation,
        )
    logger.log(level, json.dumps(record, sort_keys=True), extra={"ocr": record})


def selected(backend, cohort, reason, *, attempt=None, **fields):
    """Record destination selection and report a changed observed public preference.

    Args:
        backend: Selected legacy or remote destination.
        cohort: Scoped route/cohort used for structured lifecycle evidence.
        reason: Bounded safe hold/rejection classification.
        attempt: Durable immutable request and publication state.
        fields: Original field selection or non-sensitive event metadata, as required by this operation.
    """
    global _observed_preference

    if getattr(settings, "OCR_SERVICE_MICROSERVICE_CONFIGURED", False):
        preferred = settings.OCR_SERVICE_MICROSERVICE
    else:
        preferred = (
            settings.OCR_I7_APPLICATION_ENABLED or settings.OCR_I8_INTAKE_ENABLED
        )
    if _observed_preference != preferred:
        event(
            "ocr.backend.configuration",
            backend="remote" if preferred else "legacy",
            cohort="configuration",
        )
        _observed_preference = preferred
    event(
        "ocr.legacy.selected" if backend == "legacy" else "ocr.backend.selected",
        backend=backend,
        cohort=cohort,
        reason=reason,
        attempt=attempt,
        **fields,
    )


def check_remote_available(factory):
    """Probe connector availability only when the public destination switch is explicitly configured.

    Args:
        factory: Existing connector factory used only for a pre-registration availability probe.
    """
    if getattr(settings, "OCR_SERVICE_MICROSERVICE_CONFIGURED", False):
        factory().client.check_available()


def fallback(cohort, **fields):
    """Record safe legacy selection after conclusive failure before remote registration.

    Args:
        cohort: Scoped route/cohort used for structured lifecycle evidence.
        fields: Original field selection or non-sensitive event metadata, as required by this operation.
    """
    event(
        "ocr.remote.failed",
        backend="remote",
        cohort=cohort,
        failure_classification="connector_unavailable_before_registration",
        fallback_decision="safe",
        level=logging.WARNING,
        **fields,
    )
    event(
        "ocr.fallback.activated",
        backend="legacy",
        cohort=cohort,
        failure_classification="no_remote_registration",
        fallback_decision="legacy_once",
        level=logging.WARNING,
        **fields,
    )
    selected("legacy", cohort, "safe_pre_admission_fallback", **fields)


def retained(attempt, cohort, state, error):
    """Record remote failure and blocked fallback while durable remote work remains pending.

    Args:
        attempt: Durable immutable request and publication state.
        cohort: Scoped route/cohort used for structured lifecycle evidence.
        state: Retained recovery/application state.
        error: Observed exception used only for classification or retained failure evidence.
    """
    fields = {
        "backend": "remote",
        "cohort": cohort,
        "attempt": attempt,
        "failure_classification": type(error).__name__,
        "recovery_state": state,
    }
    event("ocr.remote.failed", **fields, level=logging.ERROR)
    event(
        "ocr.fallback.blocked",
        **fields,
        fallback_decision="retain_remote",
        level=logging.WARNING,
    )
    event("ocr.recovery.pending", **fields, level=logging.WARNING)
