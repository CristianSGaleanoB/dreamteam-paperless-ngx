import logging
import os
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.parse import urlsplit

from django.conf import settings
from django.views.decorators.debug import sensitive_variables
from rest_framework.exceptions import ValidationError

from documents.ocr_event_connector import OcrConnectorHttpClient

logger = logging.getLogger("paperless.ocr.configuration")


def enabled():
    return bool(
        getattr(settings, "OCR_SERVICE_MICROSERVICE", False)
        and os.environ.get(
            "PAPERLESS_OCR_AZURE_ADMINISTRATION_ENABLED",
            "false",
        ).lower()
        == "true",
    )


def call_configuration(payload=None, *, policy=False):
    client = OcrConnectorHttpClient(
        os.environ["PAPERLESS_OCR_G5_CONNECTOR_URL"],
        os.environ["PAPERLESS_OCR_G5_AUTHORITY"],
        os.environ["PAPERLESS_OCR_G5_SECRET_FILE"],
        os.environ["PAPERLESS_OCR_G5_CA_FILE"],
        timeout=30,
        maximum_response_bytes=65536,
    )
    origin = urlsplit(client.endpoint)
    endpoint = f"{origin.scheme}://{origin.netloc}/api/ocr/configuration"
    if policy:
        endpoint += "/policy"
    return client.configuration_call(endpoint, payload, policy=policy)


def status(instance):
    saved = dict(instance.remote_ocr_service_configuration or {})
    if not enabled():
        return {"enabled": False}
    try:
        current = call_configuration()
        return {
            **current,
            "enabled": True,
            "available": True,
            "synchronized": current["revision"] == saved.get("revision", 0),
        }
    except (HTTPError, URLError, OSError, ValueError, KeyError):
        return {**saved, "enabled": True, "available": False, "synchronized": False}


@sensitive_variables()
def synchronize(instance, values, *, actor_id=None):
    operation = values.pop("remote_ocr_configuration_operation", None)
    revision = values.pop("remote_ocr_configuration_revision", None)
    authorized = values.pop("remote_ocr_cloud_authorized", None)
    if not enabled():
        return
    fields = {
        "remote_ocr_engine",
        "remote_ocr_endpoint",
        "remote_ocr_api_key",
        "remote_ocr_mode",
    }
    if not fields.intersection(values) and authorized is None:
        return
    saved = instance.remote_ocr_service_configuration or {}
    changed = any(
        field in values and values[field] != getattr(instance, field)
        for field in fields - {"remote_ocr_api_key"}
    )
    engine = values.get("remote_ocr_engine", instance.remote_ocr_engine)
    endpoint = values.get("remote_ocr_endpoint", instance.remote_ocr_endpoint) or ""
    key = values.pop("remote_ocr_api_key", None)
    if key and not key.strip("*"):
        key = None
    same_revision = revision is None or revision == saved.get("revision", 0)
    if (
        not changed
        and not key
        and same_revision
        and (
            authorized is None
            or bool(authorized and engine) == saved.get("authorized", False)
        )
    ):
        return
    if not engine and not key and not saved.get("configured") and same_revision:
        return
    if operation is None or revision is None or authorized is None:
        raise ValidationError(
            {
                "remote_ocr_endpoint": [
                    "Reload configuration and save again with an explicit Cloud authorization choice.",
                ],
            },
        )
    payload = {
        "operation_id": str(operation),
        "expected_revision": revision,
        "endpoint": endpoint if engine or key else "",
        "authorized": bool(authorized and engine),
    }
    if key:
        payload["api_key"] = key
    try:
        accepted = call_configuration(payload)
        if (
            accepted["revision"] != revision + 1
            or accepted["authorized"] != payload["authorized"]
        ):
            raise ValueError
    except HTTPError as error:
        message = (
            "OCR administration authentication is unavailable. Ask the operator to apply the Keycloak configuration scopes migration."
            if getattr(error, "safe_code", None) == "OCR_CONFIGURATION_AUTHENTICATION"
            else "Configuration changed concurrently. Reload and review it before saving again."
            if error.code == 409
            else "OCR Service rejected the configuration. Supply a supported Azure HTTPS endpoint and API key."
            if error.code == 400
            else "OCR configuration could not be confirmed. Retry the unchanged save; do not upload Cloud documents yet."
        )
        raise ValidationError({"remote_ocr_endpoint": [message]}) from None
    except (URLError, OSError, ValueError, KeyError):
        raise ValidationError(
            {
                "remote_ocr_endpoint": [
                    "OCR Service is unavailable or its save outcome is uncertain. Retry the unchanged save.",
                ],
            },
        ) from None
    values["remote_ocr_service_configuration"] = accepted
    logger.info(
        "OCR configuration accepted revision=%s authorized=%s operation_id=%s actor_id=%s",
        accepted["revision"],
        accepted["authorized"],
        operation,
        actor_id,
    )


def accepted_policy():
    from documents.ocr_coordination import CoordinationConflict
    from paperless.models import ApplicationConfiguration

    try:
        instance = ApplicationConfiguration.objects.get()
        saved = instance.remote_ocr_service_configuration or {}
        current = call_configuration(policy=True)
        digest = current.get("policy_digest")
        if (
            not current.get("authorized")
            or not saved.get("authorized")
            or current["revision"] != saved.get("revision")
            or digest != saved.get("policy_digest")
            or not isinstance(digest, str)
            or len(digest) != 64
            or not set(digest) <= set("0123456789abcdef")
        ):
            raise ValueError
        return digest
    except (
        HTTPError,
        URLError,
        OSError,
        ValueError,
        KeyError,
        ApplicationConfiguration.DoesNotExist,
    ):
        raise CoordinationConflict("OCR_CLOUD_POLICY_CONFIGURATION") from None
