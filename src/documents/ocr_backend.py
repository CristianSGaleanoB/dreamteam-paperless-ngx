import json
import logging

from django.conf import settings

logger = logging.getLogger("paperless.ocr")
_observed_preference = None


class RemoteUnavailableBeforeAdmission(Exception):
    pass


def admission_enabled(capability):
    if (
        getattr(settings, "OCR_SERVICE_MICROSERVICE_CONFIGURED", False)
        and not settings.OCR_SERVICE_MICROSERVICE
    ):
        return False
    return getattr(settings, capability, False)


def existing_application_enabled():
    return getattr(settings, "OCR_G1_ENABLED", False) and (
        getattr(settings, "OCR_I7_APPLICATION_ENABLED", False)
        or getattr(settings, "OCR_SERVICE_MICROSERVICE_CONFIGURED", False)
    )


def event(name, *, backend, cohort, attempt=None, level=logging.INFO, **fields):
    record = {"event": name, "backend": backend, "cohort": cohort, **fields}
    if attempt is not None:
        record.update(
            request_id=str(attempt.pk),
            correlation_id=str(attempt.correlation_id),
            generation=attempt.generation,
        )
    logger.log(level, json.dumps(record, sort_keys=True), extra={"ocr": record})


def selected(backend, cohort, reason, *, attempt=None, **fields):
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
    if getattr(settings, "OCR_SERVICE_MICROSERVICE_CONFIGURED", False):
        factory().client.check_available()


def fallback(cohort, **fields):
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
