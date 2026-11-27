"""Retained synthetic event validation and durable Django delivery primitives.

The active HTTP connector reuses publication leases and receipt storage from
DeliveryStore; the historical Catalog validates the frozen synthetic event lane.
These Python primitives do not replace active C# translation or service-owned
processing. Unknown sends, terminal conflicts and explicit recovery allowances
remain separate from safe pre-publication local selection.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from typing import Any
from uuid import UUID

from django.db import IntegrityError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from documents.ocr_delivery_models import OcrDeliveryAttempt
from documents.ocr_delivery_models import OcrDeliveryReceipt
from documents.ocr_delivery_models import PublicationState
from documents.ocr_delivery_models import ReceiptDisposition

if TYPE_CHECKING:
    from pathlib import Path

MAXIMUM_EVENT_BYTES = 65536

MAXIMUM_JSON_DEPTH = 64

EVENT_SCHEMAS = {
    "DocumentReceived": "urn:sd6:ocr:document-received:v1",
    "OcrCompleted": "urn:sd6:ocr:ocr-completed:v1",
    "OcrFailed": "urn:sd6:ocr:ocr-failed:v1",
}

KEYWORDS = frozenset(
    {
        "$schema",
        "$id",
        "$defs",
        "$ref",
        "$comment",
        "title",
        "description",
        "type",
        "properties",
        "required",
        "additionalProperties",
        "const",
        "enum",
        "pattern",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "oneOf",
        "items",
        "minItems",
        "maxItems",
    },
)

DECIMAL_MAXIMUM = Decimal("79228162514264337593543950335")

DECIMAL_SMALLEST = Decimal("1e-28")

INT32 = (-(2**31), 2**31 - 1)


class ContractError(Exception):
    """Expose a stable synthetic contract rejection code."""
    def __init__(self, code: str) -> None:
        """Retain only the stable validator failure code.

        Args:
            code: Stable safe failure classification or observed redirect status.
        """
        super().__init__(code)
        self.code = code


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate JSON object keys before either language could resolve them differently.

    Args:
        pairs: Raw JSON object name/value pairs checked before building a dictionary.
    """
    value: dict[str, Any] = {}
    for name, item in pairs:
        if name in value:
            raise ContractError("DUPLICATE_JSON_KEY")
        value[name] = item
    return value


def _reject_constant(name: str) -> None:
    """Reject nonfinite JSON constants outside the supported contract.

    Args:
        name: Safe field/event name selected by the containing operation.
    """
    raise ContractError("MALFORMED_JSON")


def _depth(value: Any) -> int:
    """Measure nested object/array depth for bounded parsing.

    Args:
        value: Value whose exact supported shape is checked or serialized.
    """
    if isinstance(value, dict):
        return 1 + max((_depth(item) for item in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_depth(item) for item in value), default=0)
    return 0


def _has_lone_surrogate(text: str) -> bool:
    """Detect surrogate code points that cannot form supported contract strings.

    Args:
        text: String content checked for unsupported surrogate code points.
    """
    return any(55296 <= ord(character) <= 57343 for character in text)


def _check_strings(value: Any) -> None:
    """Reject unsupported surrogate content recursively in keys and values.

    Args:
        value: Value whose exact supported shape is checked or serialized.
    """
    if isinstance(value, str) and _has_lone_surrogate(value):
        raise ContractError("MALFORMED_JSON")
    if isinstance(value, dict):
        for name, item in value.items():
            _check_strings(name)
            _check_strings(item)
    if isinstance(value, list):
        for item in value:
            _check_strings(item)


def parse(raw: str) -> Any:
    """Parse duplicate-free finite JSON using Decimal numbers and enforce nesting/string bounds.

    Args:
        raw: Exact serialized envelope or checkpoint bytes to parse, fingerprint or retain.
    """
    try:
        value = json.loads(
            raw,
            object_pairs_hook=_unique_object,
            parse_float=Decimal,
            parse_int=Decimal,
            parse_constant=_reject_constant,
        )
    except (json.JSONDecodeError, RecursionError) as error:
        raise ContractError("MALFORMED_JSON") from error
    if _depth(value) > MAXIMUM_JSON_DEPTH:
        raise ContractError("MALFORMED_JSON")
    _check_strings(value)
    return value


def _utf8_length(raw: str) -> int:
    """Measure exact transport bytes with surrogate-preserving encoding for subsequent rejection.

    Args:
        raw: Exact serialized envelope or checkpoint bytes to parse, fingerprint or retain.
    """
    return len(raw.encode("utf-8", "surrogatepass"))


def _check_keywords(schema: dict[str, Any]) -> None:
    """Require only the validator's implemented JSON Schema keyword subset.

    Args:
        schema: Known local schema using only the implemented keyword subset.
    """
    for name, child in schema.items():
        if name not in KEYWORDS:
            raise ContractError("SCHEMA_KEYWORD")
        if name in {"properties", "$defs"}:
            for nested in child.values():
                _check_keywords(nested)
        if name == "items":
            _check_keywords(child)
        if name == "oneOf":
            for nested in child:
                _check_keywords(nested)


def _equal(left: Any, right: Any) -> bool:
    """Compare contract values without Python boolean/integer coercion and with Decimal numeric semantics.

    Args:
        left: First value for exact cross-language comparison.
        right: Second value for exact cross-language comparison.
    """
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, Decimal) and isinstance(right, Decimal):
        return left == right
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _equal(left[name], right[name]) for name in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(map(_equal, left, right))
    return left == right


def _is_integer(value: Decimal) -> bool:
    """Determine integral Decimal values without expanding unbounded exponents.

    Args:
        value: Value whose exact supported shape is checked or serialized.
    """
    _, digits, exponent = value.as_tuple()
    if not any(digits):
        return True
    if not isinstance(exponent, int) or abs(exponent) > INT32[1]:
        return False
    trailing_zeros = 0
    for digit in reversed(digits):
        if digit:
            break
        trailing_zeros += 1
    return exponent + trailing_zeros >= 0


def _is_type(name: str, value: Any) -> bool:
    """Implement the closed schema type set with Decimal-only numeric classification.

    Args:
        name: Safe field/event name selected by the containing operation.
        value: Value whose exact supported shape is checked or serialized.
    """
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "null":
        return value is None
    if name == "boolean":
        return isinstance(value, bool)
    if name == "number":
        return isinstance(value, Decimal)
    if name == "integer":
        return isinstance(value, Decimal) and _is_integer(value)
    raise ContractError("SCHEMA_TYPE")


def _within_number_bounds(schema: dict[str, Any], value: Decimal) -> bool:
    """Check finite numeric schema bounds using the retained cross-language decimal/double rules.

    Args:
        schema: Known local schema using only the implemented keyword subset.
        value: Value whose exact supported shape is checked or serialized.
    """
    if abs(value) <= DECIMAL_MAXIMUM and (value == 0 or abs(value) >= DECIMAL_SMALLEST):
        current: Decimal | float = value
        bound = Decimal
    else:
        current = float(value)
        if not math.isfinite(current):
            return False
        bound = float
    if "minimum" in schema and current < bound(schema["minimum"]):
        return False
    if "maximum" in schema and current > bound(schema["maximum"]):
        return False
    return not (
        "exclusiveMinimum" in schema and current <= bound(schema["exclusiveMinimum"])
    )


class Catalog:
    """Validate the frozen synthetic event schemas locally without fetching remote references."""
    def __init__(self, directory: Path) -> None:
        """Load supported schema files and reject unsupported keywords or duplicate schema identifiers.

        Args:
            directory: Caller-owned private checkpoint or thumbnail workspace.
        """
        self.directory = directory
        self.schemas: dict[str, dict[str, Any]] = {}
        for path in sorted(directory.glob("*.schema.json")):
            schema = parse(path.read_text(encoding="utf-8"))
            _check_keywords(schema)
            identifier = schema["$id"]
            if identifier in self.schemas:
                raise ContractError("DUPLICATE_SCHEMA")
            self.schemas[identifier] = schema

    def validate_schema(self, schema_id: str, value: Any) -> None:
        """Require a known schema/reference and reject values outside its implemented constraints.

        Args:
            schema_id: Known local schema identifier and optional JSON Pointer.
            value: Value whose exact supported shape is checked or serialized.
        """
        root = self.schemas.get(schema_id.split("#", maxsplit=1)[0])
        if root is None or not self._valid({"$ref": schema_id}, value, root):
            raise ContractError("SCHEMA_INVALID")

    def read_event(self, raw: str) -> dict[str, Any]:
        """Bound event bytes, parse the closed event type and require its frozen schema.

        Args:
            raw: Exact serialized envelope or checkpoint bytes to parse, fingerprint or retain.
        """
        if _utf8_length(raw) > MAXIMUM_EVENT_BYTES:
            raise ContractError("EVENT_TOO_LARGE")
        value = parse(raw)
        if not isinstance(value, dict) or not isinstance(value.get("event_type"), str):
            raise ContractError("MALFORMED_EVENT")
        schema_id = EVENT_SCHEMAS.get(value["event_type"])
        if schema_id is None:
            raise ContractError("EVENT_TYPE")
        schema = self.schemas[schema_id]
        if not self._valid(schema, value, schema):
            raise ContractError("SCHEMA_INVALID")
        return value

    def _resolve(self, reference: str, root: dict[str, Any]) -> tuple[Any, Any]:
        """Resolve only known local schema identities and JSON Pointer members.

        Args:
            reference: Operator audit reference or held legacy comparison reference, according to this operation.
            root: Existing absolute shared artifact-volume root.
        """
        base, _, pointer = reference.partition("#")
        target = root if base == "" else self.schemas.get(base)
        if target is None:
            raise ContractError("MALFORMED_EVENT")
        resolved: Any = target
        for segment in pointer.split("/")[1:]:
            name = segment.replace("~1", "/").replace("~0", "~")
            if not isinstance(resolved, dict) or name not in resolved:
                raise ContractError("MALFORMED_EVENT")
            resolved = resolved[name]
        return (resolved, target)

    def _valid(self, schema: dict[str, Any], value: Any, root: dict[str, Any]) -> bool:
        """Evaluate the supported schema subset recursively without inferring unimplemented keywords.

        Args:
            schema: Known local schema using only the implemented keyword subset.
            value: Value whose exact supported shape is checked or serialized.
            root: Existing absolute shared artifact-volume root.
        """
        if "$ref" in schema:
            resolved, target = self._resolve(schema["$ref"], root)
            if not self._valid(resolved, value, target):
                return False
        if (
            "oneOf" in schema
            and sum(self._valid(option, value, root) for option in schema["oneOf"]) != 1
        ):
            return False
        if "const" in schema and (not _equal(value, schema["const"])):
            return False
        if "enum" in schema and (
            not any(_equal(value, item) for item in schema["enum"])
        ):
            return False
        if "type" in schema:
            allowed = (
                schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
            )
            if not any(_is_type(name, value) for name in allowed):
                return False
        if isinstance(value, dict) and (not self._valid_object(schema, value, root)):
            return False
        if isinstance(value, str) and (not self._valid_string(schema, value)):
            return False
        if isinstance(value, Decimal) and (not _within_number_bounds(schema, value)):
            return False
        return not (
            isinstance(value, list) and (not self._valid_array(schema, value, root))
        )

    def _valid_object(
        self,
        schema: dict[str, Any],
        value: dict[str, Any],
        root: dict[str, Any],
    ) -> bool:
        """Check required/properties and explicit additional-property rejection.

        Args:
            schema: Known local schema using only the implemented keyword subset.
            value: Value whose exact supported shape is checked or serialized.
            root: Existing absolute shared artifact-volume root.
        """
        if any(name not in value for name in schema.get("required", [])):
            return False
        properties = schema.get("properties")
        if properties is None:
            return True
        for name, item in value.items():
            if name in properties:
                if not self._valid(properties[name], item, root):
                    return False
            elif schema.get("additionalProperties") is False:
                return False
        return True

    @staticmethod
    def _valid_string(schema: dict[str, Any], value: str) -> bool:
        """Check string length and the supplied schema pattern.

        Args:
            schema: Known local schema using only the implemented keyword subset.
            value: Value whose exact supported shape is checked or serialized.
        """
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            return False
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            return False
        return not ("pattern" in schema and re.search(schema["pattern"], value) is None)

    def _valid_array(
        self,
        schema: dict[str, Any],
        value: list[Any],
        root: dict[str, Any],
    ) -> bool:
        """Check array count and validate each item against its declared schema.

        Args:
            schema: Known local schema using only the implemented keyword subset.
            value: Value whose exact supported shape is checked or serialized.
            root: Existing absolute shared artifact-volume root.
        """
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            return False
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            return False
        item_schema = schema.get("items")
        return item_schema is None or all(
            self._valid(item_schema, item, root) for item in value
        )


class DeliveryConflict(Exception):
    """Signal immutable intent, publication ownership or receipt conflicts requiring retained recovery."""
    pass


RECOVERABLE_HOLDS = frozenset(
    {"PUBLICATION_REJECTED", "PUBLICATION_EXHAUSTED", "PUBLICATION_DEADLINE"},
)


@dataclass(frozen=True)
class RecoveryAllowance:
    """Explicit finite recovery send allowance bound to the prior hold and revision."""
    operation_id: str
    revision: int
    starting_send_count: int
    additional_sends: int
    expires_at: datetime
    send_timeout_seconds: float
    retry_jitter_caps_seconds: tuple[float, ...]
    original_hold: str

    def __post_init__(self):
        """Validate canonical recovery identity, aware expiry and finite additional-send/jitter limits."""
        valid = (
            str(UUID(self.operation_id)) == self.operation_id
            and type(self.revision) is int
            and self.revision >= 0
            and type(self.starting_send_count) is int
            and self.starting_send_count >= 0
            and type(self.additional_sends) is int
            and self.additional_sends > 0
            and isinstance(self.expires_at, datetime)
            and timezone.is_aware(self.expires_at)
            and _finite(self.send_timeout_seconds, positive=True)
            and isinstance(self.retry_jitter_caps_seconds, tuple)
            and len(self.retry_jitter_caps_seconds) == self.additional_sends - 1
            and all(
                _finite(cap, positive=False) for cap in self.retry_jitter_caps_seconds
            )
            and self.original_hold in RECOVERABLE_HOLDS
        )
        if not valid:
            raise ValueError("RECOVERY_LIMITS_INVALID")

    def metadata(self):
        """Serialize the validated explicit recovery allowance for durable storage."""
        value = asdict(self)
        value["expires_at"] = self.expires_at.isoformat()
        value["retry_jitter_caps_seconds"] = list(self.retry_jitter_caps_seconds)
        return {"version": 1, "recovery": value}


@dataclass(frozen=True)
class LocalSelection:
    """Result of checking conclusive no-publication eligibility for retained historical local selection."""
    selected: bool
    reason: str
    revision: int


def _finite(value, *, positive):
    """Require a finite numeric value with the selected positive/nonnegative bound.

    Args:
        value: Value whose exact supported shape is checked or serialized.
        positive: Whether zero is also rejected by the numeric bound.
    """
    return (
        type(value) in {int, float}
        and math.isfinite(value)
        and (value > 0 if positive else value >= 0)
    )


def _metadata(attempt):
    """Validate recovery/local-selection metadata while preserving separate active connector/comparison evidence.

    Args:
        attempt: Durable immutable request and publication state.
    """
    value = attempt.recovery_metadata
    if isinstance(value, dict) and "g5_publication" in value:
        value = {key: item for key, item in value.items() if key != "g5_publication"}
    if isinstance(value, dict) and "i6_comparison" in value:
        evidence = value["i6_comparison"]
        if (
            not isinstance(evidence, dict)
            or set(evidence) != {"reference", "receipt_id", "report"}
            or not isinstance(evidence["reference"], dict)
            or type(evidence["receipt_id"]) is not int
            or evidence["receipt_id"] < 1
        ):
            raise DeliveryConflict("RECOVERY_METADATA_INVALID")
        report = evidence["report"]
        if report is not None and (
            not isinstance(report, dict)
            or type(report.get("version")) is not int
            or report["version"] != 1
            or report.get("request_id") != str(attempt.pk)
            or report.get("receipt_id") != evidence["receipt_id"]
            or report.get("classification")
            not in {"exact", "semantic", "deviation", "not_verified"}
        ):
            raise DeliveryConflict("RECOVERY_METADATA_INVALID")
        value = {key: item for key, item in value.items() if key != "i6_comparison"}
    if value == {}:
        return None, None
    try:
        if (
            not isinstance(value, dict)
            or type(value.get("version")) is not int
            or value["version"] != 1
        ):
            raise ValueError
        if set(value) == {"version", "local_selection"}:
            local = value["local_selection"]
            if (
                set(local) != {"operation_id", "revision"}
                or str(UUID(local["operation_id"])) != local["operation_id"]
            ):
                raise ValueError
            if (
                type(local["revision"]) is not int
                or not 0 <= local["revision"] <= attempt.revision
            ):
                raise ValueError
            return None, local
        if set(value) != {"version", "recovery"}:
            raise ValueError
        fields = dict(value["recovery"])
        fields["expires_at"] = datetime.fromisoformat(fields["expires_at"])
        fields["retry_jitter_caps_seconds"] = tuple(fields["retry_jitter_caps_seconds"])
        allowance = RecoveryAllowance(**fields)
        if (
            allowance.starting_send_count > attempt.send_count
            or allowance.revision >= attempt.revision
        ):
            raise ValueError
        return allowance, None
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as error:
        raise DeliveryConflict("RECOVERY_METADATA_INVALID") from error


class DeliveryStore:
    """Own durable Django intent, bounded publication reservations and immutable receipt primitives."""
    def __init__(self, catalog_directory, *, using="default"):
        """Load the retained synthetic catalog and bind one Django database alias.

        Args:
            using: Django database alias shared by the related coordination transactions.
            catalog_directory: Local frozen synthetic schema catalog required by retained delivery primitives.
        """
        self.catalog = Catalog(catalog_directory)
        required = set(EVENT_SCHEMAS.values()) | {
            "urn:sd6:ocr:event-common:v1",
            "urn:sd6:ocr:definitions:v1",
        }
        if not required.issubset(self.catalog.schemas):
            raise ContractError("CATALOG_INCOMPLETE")
        self.using = using

    def register(self, raw, *, route_revision):
        """Persist a frozen synthetic request identity or require exact matching retained intent.

        Args:
            raw: Exact serialized envelope or checkpoint bytes to parse, fingerprint or retain.
            route_revision: Saved route revision identifying the accepted integration semantics.
        """
        event = self.catalog.read_event(raw)
        if not self._synthetic(event):
            raise ContractError("UNSUPPORTED_PROFILE")
        if not isinstance(route_revision, str) or not 1 <= len(route_revision) <= 128:
            raise ValueError("ROUTE_REVISION")
        defaults = {
            "request_event_id": UUID(event["event_id"]),
            "generation": int(event["attempt_generation"]),
            "correlation_id": UUID(event["correlation_id"]),
            "request_body": raw,
            "request_fingerprint": _digest(raw),
            "route_revision": route_revision,
        }
        try:
            with transaction.atomic(using=self.using):
                attempt, created = OcrDeliveryAttempt.objects.using(
                    self.using,
                ).get_or_create(request_id=UUID(event["request_id"]), defaults=defaults)
                if not created and (
                    attempt.request_body != raw
                    or attempt.route_revision != route_revision
                ):
                    raise DeliveryConflict("REQUEST_CONFLICT")
                return attempt
        except IntegrityError as error:
            if (
                OcrDeliveryAttempt.objects.using(self.using)
                .filter(
                    Q(pk=event["request_id"]) | Q(request_event_id=event["event_id"]),
                )
                .exists()
            ):
                raise DeliveryConflict("REQUEST_CONFLICT") from error
            raise

    def get(self, request_id):
        """Read the exact stable request identity from the selected database.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
        """
        return OcrDeliveryAttempt.objects.using(self.using).get(pk=request_id)

    def publication_context(self, attempt, *, operation_id=None):
        """Require the matching explicitly authorized recovery operation and reject already selected local work.

        Args:
            attempt: Durable immutable request and publication state.
            operation_id: Explicit recovery/local-selection audit identity; never a new request ID.
        """
        allowance, local = _metadata(attempt)
        if local is not None:
            raise DeliveryConflict("LOCAL_SELECTED")
        if allowance is not None:
            if operation_id is None or allowance.operation_id != str(operation_id):
                raise DeliveryConflict("RECOVERY_CONTEXT_REQUIRED")
            if (
                attempt.publication_state == PublicationState.HELD
                and attempt.hold_reason not in RECOVERABLE_HOLDS
            ):
                raise DeliveryConflict("RECOVERY_NOT_ELIGIBLE")
        elif operation_id is not None:
            raise DeliveryConflict("RECOVERY_NOT_AUTHORIZED")
        return allowance

    def authorize_recovery(
        self,
        request_id,
        *,
        revision,
        operation_id,
        additional_sends,
        expires_at,
        send_timeout_seconds,
        retry_jitter_caps_seconds,
        now=None,
    ):
        """Commit one finite additional-send allowance only for eligible held work with no receipt or unresolved live publisher.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            revision: Expected durable revision for a fenced publication/recovery update.
            operation_id: Explicit recovery/local-selection audit identity; never a new request ID.
            additional_sends: Finite extra attempts explicitly authorized for this recovery operation.
            expires_at: Aware absolute recovery deadline.
            send_timeout_seconds: Finite per-send timeout retained by the publication policy.
            retry_jitter_caps_seconds: One finite nonnegative jitter cap per additional retry.
            now: Aware current clock observation, or injected equivalent for verification.
        """
        operation_id = str(UUID(str(operation_id)))
        with transaction.atomic(using=self.using):
            attempt = (
                OcrDeliveryAttempt.objects.using(self.using)
                .select_for_update()
                .get(pk=request_id)
            )
            allowance, local = _metadata(attempt)
            if local is not None:
                raise DeliveryConflict("LOCAL_SELECTED")
            if allowance is None and (
                attempt.publication_state != PublicationState.HELD
                or attempt.hold_reason not in RECOVERABLE_HOLDS
            ):
                raise DeliveryConflict("RECOVERY_NOT_ELIGIBLE")
            requested = RecoveryAllowance(
                operation_id,
                allowance.revision if allowance else revision,
                allowance.starting_send_count if allowance else attempt.send_count,
                additional_sends,
                expires_at,
                send_timeout_seconds,
                retry_jitter_caps_seconds,
                allowance.original_hold if allowance else attempt.hold_reason,
            )
            if allowance is not None:
                if allowance != requested:
                    raise DeliveryConflict("RECOVERY_CONFLICT")
                if revision not in {allowance.revision, attempt.revision}:
                    raise DeliveryConflict("PUBLICATION_CONFLICT")
                return attempt
            if attempt.revision != revision:
                raise DeliveryConflict("PUBLICATION_CONFLICT")
            now = now or timezone.now()
            self._check_intent(attempt)
            if attempt.ever_confirmed or self._has_receipt(attempt):
                raise DeliveryConflict("RECEIPT_OR_CONFIRMATION")
            if attempt.publisher_token is not None and (
                attempt.publisher_expires_at is None
                or now < attempt.publisher_expires_at
            ):
                raise DeliveryConflict("PUBLICATION_IN_FLIGHT")
            if expires_at <= now:
                raise ValueError("RECOVERY_EXPIRY_INVALID")
            OcrDeliveryAttempt.objects.using(self.using).filter(
                pk=request_id,
                revision=revision,
            ).update(
                recovery_metadata={
                    **attempt.recovery_metadata,
                    **requested.metadata(),
                },
                revision=revision + 1,
                ever_unknown=attempt.ever_unknown
                or attempt.publisher_token is not None,
                updated_at=now,
            )
            return self.get(request_id)

    def select_local(self, request_id, *, revision, operation_id):
        """Record local selection only when intent and every retained publication observation conclusively permit it.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            revision: Expected durable revision for a fenced publication/recovery update.
            operation_id: Explicit recovery/local-selection audit identity; never a new request ID.
        """
        operation_id = str(UUID(str(operation_id)))
        with transaction.atomic(using=self.using):
            attempt = (
                OcrDeliveryAttempt.objects.using(self.using)
                .select_for_update()
                .get(pk=request_id)
            )
            allowance, local = _metadata(attempt)
            if local is not None and local["operation_id"] == operation_id:
                if revision not in {local["revision"], attempt.revision}:
                    raise DeliveryConflict("PUBLICATION_CONFLICT")
                reason = self._local_reason(attempt, allowance)
                return LocalSelection(
                    reason is None,
                    reason or "LOCAL_SELECTED",
                    attempt.revision,
                )
            if attempt.revision != revision:
                raise DeliveryConflict("PUBLICATION_CONFLICT")
            reason = (
                "LOCAL_ALREADY_SELECTED"
                if local
                else self._local_reason(attempt, allowance)
            )
            if reason:
                return LocalSelection(
                    selected=False,
                    reason=reason,
                    revision=attempt.revision,
                )
            OcrDeliveryAttempt.objects.using(self.using).filter(
                pk=request_id,
                revision=revision,
            ).update(
                publication_state=PublicationState.HELD,
                hold_reason="LOCAL_SELECTED",
                recovery_metadata={
                    "version": 1,
                    "local_selection": {
                        "operation_id": operation_id,
                        "revision": revision,
                    },
                },
                revision=revision + 1,
                updated_at=timezone.now(),
            )
            return LocalSelection(
                selected=True,
                reason="LOCAL_SELECTED",
                revision=revision + 1,
            )

    def _local_reason(self, attempt, allowance):
        """Return the exact blocking reason when any reservation, publication, receipt or recovery evidence prevents local selection.

        Args:
            attempt: Durable immutable request and publication state.
            allowance: Previously authorized finite additional-send recovery policy, if present.
        """
        self._check_intent(attempt)
        if attempt.send_count != 0:
            return "PREVIOUSLY_RESERVED"
        if attempt.ever_unknown or attempt.ever_confirmed:
            return "PUBLICATION_EVIDENCE"
        if (
            attempt.publisher_token is not None
            or attempt.publisher_expires_at is not None
        ):
            return "PUBLISHER_UNRESOLVED"
        if self._has_receipt(attempt):
            return "RECEIPT_EXISTS"
        if allowance is not None:
            return "RECOVERY_AUTHORIZED"
        if attempt.hold_reason == "PUBLICATION_REJECTED":
            return "PUBLICATION_REJECTED"
        if attempt.publication_state not in {
            PublicationState.PENDING,
            PublicationState.HELD,
        }:
            return "PUBLICATION_STATE"
        if attempt.hold_reason and attempt.hold_reason not in RECOVERABLE_HOLDS | {
            "LOCAL_SELECTED",
        }:
            return "OPERATOR_HOLD"
        return None

    def _check_intent(self, attempt):
        """Verify the retained fingerprint and frozen synthetic request scope.

        Args:
            attempt: Durable immutable request and publication state.
        """
        if _digest(attempt.request_body) != attempt.request_fingerprint:
            raise DeliveryConflict("INTENT_CORRUPT")
        if not self._synthetic(self.catalog.read_event(attempt.request_body)):
            raise ContractError("UNSUPPORTED_PROFILE")

    def _has_receipt(self, attempt):
        """Test whether any durable receipt already constrains this request.

        Args:
            attempt: Durable immutable request and publication state.
        """
        return (
            OcrDeliveryReceipt.objects.using(self.using)
            .filter(attempt=attempt)
            .exists()
        )

    def pending_publications(self, *, limit):
        """Return a bounded oldest-first set of ordinary pending requests.

        Args:
            limit: Positive maximum number of durable attempts to return.
        """
        return self._oldest({PublicationState.PENDING}, limit)

    def resumable_publications(self, *, limit):
        """Return bounded ordinary pending/unknown/rejected work without consuming explicit recovery allowances.

        Args:
            limit: Positive maximum number of durable attempts to return.
        """
        return self._oldest(
            {
                PublicationState.PENDING,
                PublicationState.UNKNOWN,
                PublicationState.REJECTED,
            },
            limit,
        )

    def _oldest(self, states, limit):
        """Select bounded oldest work while excluding explicit recovery/local/comparison coordination contexts.

        Args:
            states: Eligible durable publication-state set.
            limit: Positive maximum number of durable attempts to return.
        """
        if type(limit) is not int or limit < 1:
            raise ValueError("BATCH_LIMIT")
        return list(
            OcrDeliveryAttempt.objects.using(self.using)
            .filter(publication_state__in=states)
            .filter(
                Q(recovery_metadata={})
                | Q(recovery_metadata__has_key="g5_publication"),
            )
            .exclude(recovery_metadata__has_key="recovery")
            .exclude(recovery_metadata__has_key="local_selection")
            .exclude(recovery_metadata__has_key="i6_comparison")
            .order_by("created_at", "request_id")[:limit],
        )

    def reserve_publication(
        self,
        request_id,
        *,
        revision,
        publisher_token,
        deadline=None,
        lease_until=None,
        now=None,
        recovery_operation_id=None,
        clock=None,
    ):
        """Commit revision-fenced unknown/send-count/lease state before any external send.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            revision: Expected durable revision for a fenced publication/recovery update.
            publisher_token: Django-owned fenced send reservation token.
            deadline: Retained absolute publication deadline.
            lease_until: Bounded publisher ownership expiry.
            now: Aware current clock observation, or injected equivalent for verification.
            recovery_operation_id: Matching explicit recovery context identity, when required.
            clock: Injected current time source; does not reset retained deadlines.
        """
        publisher_token = UUID(str(publisher_token))
        with transaction.atomic(using=self.using):
            attempt = self._locked(request_id, revision)
            now = clock() if clock else now or timezone.now()
            allowance = self.publication_context(
                attempt,
                operation_id=recovery_operation_id,
            )
            self._check_intent(attempt)
            states = {
                PublicationState.PENDING,
                PublicationState.REJECTED,
                PublicationState.UNKNOWN,
            }
            if allowance is not None:
                states.add(PublicationState.HELD)
                if attempt.ever_confirmed or self._has_receipt(attempt):
                    raise DeliveryConflict("RECEIPT_OR_CONFIRMATION")
                if (
                    attempt.send_count - allowance.starting_send_count
                    >= allowance.additional_sends
                ):
                    raise DeliveryConflict("RECOVERY_EXHAUSTED")
                if now >= allowance.expires_at:
                    raise DeliveryConflict("RECOVERY_EXPIRED")
                maximum_lease = min(
                    allowance.expires_at,
                    now + timedelta(seconds=allowance.send_timeout_seconds),
                )
                if lease_until is None or not now < lease_until <= maximum_lease:
                    raise ValueError("RECOVERY_LEASE_INVALID")
            if attempt.publication_state not in states:
                raise DeliveryConflict("PUBLICATION_STATE")
            if (
                attempt.publisher_token is not None
                and attempt.publisher_expires_at is not None
                and now < attempt.publisher_expires_at
            ):
                raise DeliveryConflict("PUBLICATION_IN_FLIGHT")
            changed = (
                OcrDeliveryAttempt.objects.using(self.using)
                .filter(
                    pk=request_id,
                    revision=revision,
                )
                .update(
                    publication_state=PublicationState.UNKNOWN,
                    ever_unknown=attempt.ever_unknown
                    or attempt.publication_state == PublicationState.UNKNOWN,
                    send_count=attempt.send_count + 1,
                    publication_deadline=attempt.publication_deadline
                    if allowance
                    else attempt.publication_deadline or deadline,
                    publisher_token=publisher_token,
                    publisher_expires_at=lease_until,
                    revision=revision + 1,
                    updated_at=timezone.now(),
                )
            )
            if changed != 1:
                raise DeliveryConflict("PUBLICATION_CONFLICT")
            return self.get(request_id)

    def record_publication(self, request_id, *, revision, publisher_token, outcome):
        """Record observed send knowledge under the matching publisher token without erasing prior uncertainty.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            revision: Expected durable revision for a fenced publication/recovery update.
            publisher_token: Django-owned fenced send reservation token.
            outcome: Observed send knowledge or guarded cleanup disposition.
        """
        publisher_token = UUID(str(publisher_token))
        if outcome not in {
            PublicationState.CONFIRMED,
            PublicationState.UNKNOWN,
            PublicationState.REJECTED,
        }:
            raise ValueError("PUBLICATION_OUTCOME")
        with transaction.atomic(using=self.using):
            attempt = self._locked(request_id, revision)
            if attempt.publication_state != PublicationState.UNKNOWN or str(
                attempt.publisher_token,
            ) != str(publisher_token):
                raise DeliveryConflict("PUBLICATION_CONFLICT")
            state = outcome
            if outcome == PublicationState.REJECTED and attempt.ever_unknown:
                state = PublicationState.UNKNOWN
            changed = (
                OcrDeliveryAttempt.objects.using(self.using)
                .filter(
                    pk=request_id,
                    revision=revision,
                    publisher_token=publisher_token,
                )
                .update(
                    publication_state=state,
                    ever_unknown=attempt.ever_unknown
                    or outcome == PublicationState.UNKNOWN,
                    ever_confirmed=outcome == PublicationState.CONFIRMED,
                    publisher_token=None,
                    publisher_expires_at=None,
                    revision=revision + 1,
                    updated_at=timezone.now(),
                )
            )
            if changed != 1:
                raise DeliveryConflict("PUBLICATION_CONFLICT")
            return self.get(request_id)

    def hold(self, request_id, *, revision, reason):
        """Retain a publication under an explicit safe hold reason and expected revision.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            revision: Expected durable revision for a fenced publication/recovery update.
            reason: Bounded safe hold/rejection classification.
        """
        _reason(reason)
        with transaction.atomic(using=self.using):
            attempt = self._locked(request_id, revision)
            _, local = _metadata(attempt)
            if local is not None:
                raise DeliveryConflict("LOCAL_SELECTED")
            if (
                OcrDeliveryAttempt.objects.using(self.using)
                .filter(
                    pk=request_id,
                    revision=revision,
                )
                .update(
                    publication_state=PublicationState.HELD,
                    hold_reason=reason,
                    revision=revision + 1,
                    updated_at=timezone.now(),
                )
                != 1
            ):
                raise DeliveryConflict("PUBLICATION_CONFLICT")
            return self.get(request_id)

    def record_receipt(self, raw, *, stream, group, entry_id):
        """Validate frozen synthetic binding and commit one immutable received receipt or safe conflict quarantine.

        Args:
            raw: Exact serialized envelope or checkpoint bytes to parse, fingerprint or retain.
            stream: Exact observed stream identity.
            group: Consumer group owning the delivery.
            entry_id: Exact broker delivery identity.
        """
        for value, maximum in ((stream, 256), (group, 256), (entry_id, 128)):
            if not isinstance(value, str) or not 1 <= len(value) <= maximum:
                raise ValueError("DELIVERY_SOURCE")
        source = {
            "stream_name": stream,
            "group_name": group,
            "entry_id": entry_id,
            "body_digest": _digest(raw),
        }
        try:
            event = self.catalog.read_event(raw)
            if event["event_type"] == "DocumentReceived":
                raise ContractError("EVENT_TYPE")
        except ContractError as error:
            return self._quarantine(source, error.code)
        with transaction.atomic(using=self.using):
            attempt = (
                OcrDeliveryAttempt.objects.using(self.using)
                .select_for_update()
                .filter(pk=event["request_id"])
                .first()
            )
            if attempt is None:
                return self._quarantine(source, "UNKNOWN_REQUEST")
            if _digest(attempt.request_body) != attempt.request_fingerprint:
                raise DeliveryConflict("INTENT_CORRUPT")
            try:
                self._binding(self.catalog.read_event(attempt.request_body), event)
            except ContractError as error:
                return self._quarantine(source, error.code, attempt)
            receipts = OcrDeliveryReceipt.objects.using(self.using)
            identity = {
                "producer": event["producer"],
                "event_id": UUID(event["event_id"]),
            }
            existing = receipts.filter(**identity).first()
            if existing is not None:
                if existing.attempt_id == attempt.pk and existing.body == raw:
                    return existing
                return self._quarantine(source, "EVENT_CONFLICT", attempt)
            if receipts.filter(
                attempt=attempt,
                disposition=ReceiptDisposition.RECEIVED,
            ).exists():
                return self._quarantine(source, "TERMINAL_CONFLICT", attempt)
            receipt, created = receipts.get_or_create(
                **identity,
                defaults={
                    **source,
                    "attempt": attempt,
                    "body": raw,
                    "disposition": ReceiptDisposition.RECEIVED,
                },
            )
            if not created:
                if receipt.attempt_id == attempt.pk and receipt.body == raw:
                    return receipt
                return self._quarantine(source, "EVENT_CONFLICT", attempt)
            OcrDeliveryAttempt.objects.using(self.using).filter(pk=attempt.pk).update(
                publication_state=PublicationState.HELD
                if attempt.publication_state == PublicationState.HELD
                else PublicationState.CONFIRMED,
                ever_confirmed=True,
                revision=attempt.revision + 1,
                publisher_token=None,
                updated_at=timezone.now(),
            )
            return receipt

    def quarantine_receipt(self, raw, *, stream, group, entry_id, reason):
        """Store payload-free rejection identity under the observed stream/group/entry/digest.

        Args:
            raw: Exact serialized envelope or checkpoint bytes to parse, fingerprint or retain.
            stream: Exact observed stream identity.
            group: Consumer group owning the delivery.
            entry_id: Exact broker delivery identity.
            reason: Bounded safe hold/rejection classification.
        """
        for value, maximum in ((stream, 256), (group, 256), (entry_id, 128)):
            if not isinstance(value, str) or not 1 <= len(value) <= maximum:
                raise ValueError("DELIVERY_SOURCE")
        with transaction.atomic(using=self.using):
            return self._quarantine(
                {
                    "stream_name": stream,
                    "group_name": group,
                    "entry_id": entry_id,
                    "body_digest": _digest(raw),
                },
                reason,
            )

    def _quarantine(self, source, reason, attempt=None):
        """Reuse or create the exact safe quarantine receipt without retaining an untrusted body.

        Args:
            source: Original private input path.
            reason: Bounded safe hold/rejection classification.
            attempt: Durable immutable request and publication state.
        """
        _reason(reason)
        receipt, _ = OcrDeliveryReceipt.objects.using(self.using).get_or_create(
            **source,
            defaults={
                "attempt": attempt,
                "disposition": ReceiptDisposition.QUARANTINED,
                "reason": reason,
            },
        )
        return receipt

    def _locked(self, request_id, revision):
        """Lock the attempt row and require its expected publication revision.

        Args:
            request_id: Stable request identity retained across publication, receipt and recovery.
            revision: Expected durable revision for a fenced publication/recovery update.
        """
        attempt = (
            OcrDeliveryAttempt.objects.using(self.using)
            .select_for_update()
            .get(pk=request_id)
        )
        if attempt.revision != revision:
            raise DeliveryConflict("PUBLICATION_CONFLICT")
        return attempt

    @staticmethod
    def _synthetic(event):
        """Require the exact frozen transport-test profile, options and checksum/snapshot binding.

        Args:
            event: Parsed frozen synthetic envelope whose binding is checked.
        """
        if event["event_type"] != "DocumentReceived":
            return False
        payload = event["payload"]
        options = payload["effective_options"]
        profile = event["profile"]
        target = event["target"]
        snapshot = {
            "profile": profile,
            "effective_options": options,
            "required_outputs": payload["required_outputs"],
        }
        return (
            event["purpose"] == "transport_test"
            and profile["id"] == "transport-synthetic"
            and profile["revision"] == 1
            and target["document_version"] == f"row:{target['document_id']}:index:root"
            and options["mode"] == "force"
            and options["languages"] == ["eng"]
            and options["output_type"] == "pdf"
            and payload["input"]["digest"] == event["checksum"]["digest"]
            and payload["required_outputs"]["archive_intent"] is False
            and event["options_digest"] == _digest(_sorted_json(snapshot))
        )

    @staticmethod
    def _binding(request, outcome):
        """Require matching request/generation/target/options/causation and synthetic output intent.

        Args:
            request: Original authenticated request; existing permission handling is preserved.
            outcome: Observed send knowledge or guarded cleanup disposition.
        """
        if outcome["attempt_generation"] < request["attempt_generation"]:
            raise ContractError("STALE_GENERATION")
        fields = (
            "request_id",
            "correlation_id",
            "attempt_generation",
            "purpose",
            "operation",
            "target",
            "checksum",
            "options_digest",
            "profile",
        )
        if outcome.get("causation_id") != request["event_id"] or any(
            outcome[name] != request[name] for name in fields
        ):
            raise ContractError("RESULT_BINDING")
        if outcome["event_type"] == "OcrCompleted":
            if outcome["payload"]["processor_kind"] != "synthetic":
                raise ContractError("PROCESSOR_KIND")
            if (
                outcome["payload"]["archive"]["present"]
                != (request["payload"]["required_outputs"]["archive_intent"])
            ):
                raise ContractError("OUTPUT_INTENT")


def _digest(raw):
    """Hash exact retained UTF-8 event bytes with the implemented surrogate behavior.

    Args:
        raw: Exact serialized envelope or checkpoint bytes to parse, fingerprint or retain.
    """
    return hashlib.sha256(raw.encode("utf-8", errors="surrogatepass")).hexdigest()


def _sorted_json(value):
    """Serialize ordered synthetic snapshot values while preserving Decimal representation.

    Args:
        value: Value whose exact supported shape is checked or serialized.
    """
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(
                json.dumps(name) + ":" + _sorted_json(value[name])
                for name in sorted(value)
            )
            + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(_sorted_json(item) for item in value) + "]"
    if isinstance(value, Decimal):
        return str(value)
    return json.dumps(value, separators=(",", ":"))


def _reason(value):
    """Require a bounded uppercase underscore safe retention/quarantine code.

    Args:
        value: Value whose exact supported shape is checked or serialized.
    """
    if not isinstance(value, str) or re.fullmatch(r"[A-Z_]{1,80}", value) is None:
        raise ValueError("SAFE_REASON")
