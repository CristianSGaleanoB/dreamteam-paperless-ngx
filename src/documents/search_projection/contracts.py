"""Offline validation against the pinned Search Service v1 schemas."""

import json
import re
from datetime import UTC
from datetime import datetime
from functools import cache
from pathlib import Path
from uuid import UUID
from uuid import uuid4

from jsonschema import Draft202012Validator
from jsonschema import FormatChecker
from jsonschema import validators
from referencing import Registry
from referencing import Resource

MAX_REVISION = 2**63 - 1


def positive_int64(value: int) -> int:
    if type(value) is not int or not 1 <= value <= MAX_REVISION:
        raise ValueError("Expected a positive Int64")
    return value


def utc_instant(value: datetime) -> str:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("Expected a timezone-aware instant")
    try:
        instant = value.astimezone(UTC)
        if instant.astimezone(value.tzinfo).replace(tzinfo=None) != value.replace(
            tzinfo=None,
        ):
            raise ValueError("Invalid local instant")
    except OverflowError:
        raise ValueError("Instant outside UTC range") from None
    return instant.isoformat().replace("+00:00", "Z")


@cache
def _validators():
    schemas = {}
    registry = Registry()
    for kind in ("document", "upsert", "delete"):
        path = Path(__file__).with_name("schemas") / f"search-{kind}.v1.schema.json"
        schema = json.loads(path.read_bytes())
        registry = registry.with_resource(schema["$id"], Resource.from_contents(schema))
        schemas[kind] = schema

    # Draft 2020-12 accepts 1.0 as an integer. Producers emit only JSON integers.
    strict = validators.extend(
        Draft202012Validator,
        type_checker=Draft202012Validator.TYPE_CHECKER.redefine(
            "integer",
            lambda _, value: type(value) is int,
        ),
    )
    formats = FormatChecker()

    # The optional RFC 3339 checker is not installed in all Paperless deployments.
    @formats.checks("date-time", raises=(ValueError, OverflowError))
    def valid_instant(value):
        if not isinstance(value, str):
            return True
        if not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?Z",
            value,
        ):
            return False
        return datetime.fromisoformat(value).tzinfo is not None

    return {
        kind: strict(schema, registry=registry, format_checker=formats)
        for kind, schema in schemas.items()
    }


def validate_projection(payload: dict) -> None:
    if not _validators()["document"].is_valid(payload):
        raise ValueError("Invalid Search document")
    if payload["effectiveContentVersionId"] == payload["rootDocumentId"] or payload[
        "numNotes"
    ] != len(payload["notes"]):
        raise ValueError("Invalid Search document relationships")


def build_envelope(
    root_id: int,
    revision: int,
    *,
    payload: dict | None,
    correlation_id: UUID,
    occurred_at: datetime,
    event_id: UUID | None = None,
) -> bytes:
    """Construct a NEW event. Use the stored bytes for every subsequent delivery."""
    positive_int64(root_id)
    positive_int64(revision)
    if not isinstance(correlation_id, UUID) or (
        event_id is not None and not isinstance(event_id, UUID)
    ):
        raise ValueError("Expected UUID identifiers")
    kind = "delete" if payload is None else "upsert"
    event = {
        "rootDocumentId": root_id,
        "revision": revision,
        "eventType": f"search.document-{kind}.v1",
        "schemaVersion": "1.0",
        "eventId": str(event_id if event_id is not None else uuid4()),
        "correlationId": str(correlation_id),
        "occurredAt": utc_instant(occurred_at),
    }
    if payload is not None:
        validate_projection(payload)
        if (payload["rootDocumentId"], payload["revision"]) != (root_id, revision):
            raise ValueError("Mismatched Search document identity or revision")
        event["payload"] = payload
    if not _validators()[kind].is_valid(event):
        raise ValueError("Invalid Search envelope")
    try:
        return json.dumps(
            event,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Invalid Unicode in Search envelope") from None
