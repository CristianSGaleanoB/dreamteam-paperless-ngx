"""Independent Python reference for the canonical OCR contract catalog (G-A parity).

Test support only. It mirrors the reviewed semantics of the team-authored .NET
validators (``PaperlessAcl.Contracts``: ``EventContracts``, ``G5Contracts`` and
``JsonCanonicalization``) so the shared vectors are checked in both languages. Nothing in
the application imports it; it is not an ACL implementation (decision A1a is open).
Only the reviewed JSON Schema keyword subset is executed; anything else fails closed.
Not mirrored: the .NET reader's final deserialization into its ``OcrEvent`` record, because
no canonical vector distinguishes it from schema validation.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from decimal import Decimal
from typing import TYPE_CHECKING
from typing import Any

if TYPE_CHECKING:
    from pathlib import Path

MAXIMUM_EVENT_BYTES = 65536
MAXIMUM_JSON_DEPTH = 64  # System.Text.Json JsonDocument default
G5_SCHEMA_ID = "urn:sd6:ocr:g5:v2"
DEFINITIONS_SCHEMA_ID = "urn:sd6:ocr:definitions:v1"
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
ARTIFACT_DEFINITIONS = {
    "processing_input": "input_artifact",
    "working_archive": "archive_artifact",
    "text": "text_artifact",
}
BINDING_FIELDS = (
    "request_id",
    "correlation_id",
    "purpose",
    "operation",
    "target",
    "attempt_generation",
    "checksum",
    "snapshot",
    "options_digest",
)


class ContractError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# --- JSON parsing (System.Text.Json JsonDocument rules) -------------------------------


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for name, item in pairs:
        if name in value:
            raise ContractError("DUPLICATE_JSON_KEY")
        value[name] = item
    return value


def _reject_constant(name: str) -> None:
    raise ContractError("MALFORMED_JSON")


def _depth(value: Any) -> int:
    if isinstance(value, dict):
        return 1 + max((_depth(item) for item in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_depth(item) for item in value), default=0)
    return 0


def _has_lone_surrogate(text: str) -> bool:
    return any(0xD800 <= ord(character) <= 0xDFFF for character in text)


def _check_strings(value: Any) -> None:
    # System.Text.Json refuses to transcode escaped lone surrogates into .NET strings.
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
    """Parse JSON keeping every number as an exact ``Decimal``."""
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


def to_json(value: Any) -> str:
    """Serialize a parsed value, keeping number literals exactly as parsed."""
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(f"{json.dumps(k)}:{to_json(v)}" for k, v in value.items())
            + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(to_json(item) for item in value) + "]"
    if isinstance(value, Decimal):
        return str(value)
    return json.dumps(value)


def _utf8_length(raw: str) -> int:
    return len(raw.encode("utf-8", "surrogatepass"))


# --- RFC 8785 JSON canonicalization (JsonCanonicalization) ----------------------------


def number(value: float) -> str:
    """ECMAScript Number-to-String presentation of a binary64 value."""
    if not math.isfinite(value):
        raise ContractError("JCS_NUMBER")
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    mantissa, _, exponent = repr(abs(value)).partition("e")
    point = mantissa.find(".")
    if point < 0:
        point = len(mantissa)
    digits = mantissa.replace(".", "")
    leading = len(digits) - len(digits.lstrip("0"))
    point += (int(exponent) if exponent else 0) - leading
    digits = digits.strip("0")
    if 1e-6 <= abs(value) < 1e21:
        if point <= 0:
            rendered = "0." + "0" * -point + digits
        elif point >= len(digits):
            rendered = digits + "0" * (point - len(digits))
        else:
            rendered = digits[:point] + "." + digits[point:]
    else:
        power = point - 1
        rendered = (
            digits[0]
            + ("" if len(digits) == 1 else "." + digits[1:])
            + "e"
            + ("+" if power >= 0 else "")
            + str(power)
        )
    return sign + rendered


_ESCAPES = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\t": "\\t",
    "\n": "\\n",
    "\f": "\\f",
    "\r": "\\r",
}


def _string(value: str) -> str:
    output = ['"']
    for character in value:
        if character in _ESCAPES:
            output.append(_ESCAPES[character])
        elif ord(character) < 0x20:
            output.append(f"\\u{ord(character):04x}")
        else:
            output.append(character)
    output.append('"')
    return "".join(output)


def _utf16_order(name: str) -> bytes:
    return name.encode("utf-16-be", "surrogatepass")


def render(value: Any) -> str:
    """Canonical text of an already parsed value."""
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(
                _string(name) + ":" + render(value[name])
                for name in sorted(value, key=_utf16_order)
            )
            + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(render(item) for item in value) + "]"
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    if isinstance(value, Decimal):
        return number(float(value))
    raise ContractError("JCS_TYPE")


def canonicalize(raw: str) -> str:
    try:
        size = len(raw.encode("utf-8"))
    except UnicodeEncodeError as error:
        raise ContractError("JCS_VALUE") from error
    if size > MAXIMUM_EVENT_BYTES:
        raise ContractError("EVENT_TOO_LARGE")
    return render(parse(raw))


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --- Restricted schema engine and event reader (EventContracts) -----------------------


def _check_keywords(schema: dict[str, Any]) -> None:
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
    # JSON Schema integers include 1.0 and 1e0; .NET decides from the literal's digits and
    # exponent and rejects exponents outside Int32.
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
    # .NET compares as System.Decimal when representable, otherwise as a finite double.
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
    """Schemas of one canonical catalog directory, keyed by ``$id``."""

    def __init__(self, directory: Path) -> None:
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
        root = self.schemas.get(schema_id.split("#", maxsplit=1)[0])
        if root is None or not self._valid({"$ref": schema_id}, value, root):
            raise ContractError("SCHEMA_INVALID")

    def read_event(self, raw: str) -> dict[str, Any]:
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
        return resolved, target

    def _valid(self, schema: dict[str, Any], value: Any, root: dict[str, Any]) -> bool:
        if "$ref" in schema:
            resolved, target = self._resolve(schema["$ref"], root)
            if not self._valid(resolved, value, target):
                return False
        if (
            "oneOf" in schema
            and sum(self._valid(option, value, root) for option in schema["oneOf"]) != 1
        ):
            return False
        if "const" in schema and not _equal(value, schema["const"]):
            return False
        if "enum" in schema and not any(_equal(value, item) for item in schema["enum"]):
            return False
        if "type" in schema:
            allowed = (
                schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
            )
            if not any(_is_type(name, value) for name in allowed):
                return False
        if isinstance(value, dict) and not self._valid_object(schema, value, root):
            return False
        if isinstance(value, str) and not self._valid_string(schema, value):
            return False
        if isinstance(value, Decimal) and not _within_number_bounds(schema, value):
            return False
        return not (
            isinstance(value, list) and not self._valid_array(schema, value, root)
        )

    def _valid_object(
        self,
        schema: dict[str, Any],
        value: dict[str, Any],
        root: dict[str, Any],
    ) -> bool:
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
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            return False
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            return False
        item_schema = schema.get("items")
        return item_schema is None or all(
            self._valid(item_schema, item, root) for item in value
        )


# --- G5 v2 (G5Contracts) --------------------------------------------------------------


class G5Reference:
    def __init__(self, catalog: Catalog, expected_engine_digest: str) -> None:
        catalog.validate_schema(
            f"{DEFINITIONS_SCHEMA_ID}#/$defs/sha256_digest",
            expected_engine_digest,
        )
        self.catalog = catalog
        self.engine_digest = expected_engine_digest
        profile = catalog.directory / "profiles" / "raster-pdf-force-eng.v1.json"
        self.profile_digest = digest(canonicalize(profile.read_text(encoding="utf-8")))

    def _canonical_and_validated(self, raw: str, schema_id: str) -> tuple[str, Any]:
        canonical = canonicalize(raw)
        value = parse(canonical)
        self.catalog.validate_schema(schema_id, parse(raw))
        self.catalog.validate_schema(schema_id, value)
        return canonical, value

    def read_snapshot(self, raw: str) -> str:
        canonical, value = self._canonical_and_validated(
            raw,
            f"{G5_SCHEMA_ID}#/$defs/snapshot",
        )
        if value["profile"]["semantic_digest"] != self.profile_digest:
            raise ContractError("PROFILE_BINDING")
        if value["engine_manifest"]["digest"] != self.engine_digest:
            raise ContractError("ENGINE_BINDING")
        return canonical

    def read(self, raw: str) -> str:
        canonical, value = self._canonical_and_validated(raw, G5_SCHEMA_ID)
        snapshot = self.read_snapshot(render(value["snapshot"]))
        if value["options_digest"] != digest(snapshot):
            raise ContractError("OPTIONS_BINDING")
        target = value["target"]
        if target["document_version"] != f"row:{target['document_id']}:index:root":
            raise ContractError("TARGET_BINDING")
        if (
            value["event_type"] == "DocumentReceived"
            and value["payload"]["input"]["digest"] != value["checksum"]["digest"]
        ):
            raise ContractError("INPUT_BINDING")
        return canonical

    @staticmethod
    def _pair(request: dict[str, Any], outcome: dict[str, Any]) -> None:
        if (
            request["event_type"] != "DocumentReceived"
            or outcome["event_type"] == "DocumentReceived"
        ):
            raise ContractError("OUTCOME_TYPE")
        for name in BINDING_FIELDS:
            if render(request[name]) != render(outcome[name]):
                raise ContractError("RESULT_BINDING")
        if (
            outcome["causation_id"] != request["event_id"]
            or outcome["event_id"] == request["event_id"]
        ):
            raise ContractError("CAUSATION_BINDING")
        if (
            outcome["event_type"] == "OcrCompleted"
            and outcome["payload"]["archive"]["artifact"]["artifact_id"]
            == request["payload"]["input"]["artifact_id"]
        ):
            raise ContractError("ARTIFACT_REUSE")

    def validate_outcome(
        self,
        request: str,
        outcome: str,
        current_generation: int,
        current_input_digest: str,
        prior_outcome: str | None = None,
    ) -> str:
        request_value = parse(self.read(request))
        outcome_canonical = self.read(outcome)
        self._pair(request_value, parse(outcome_canonical))
        if current_generation != int(request_value["attempt_generation"]):
            raise ContractError("STALE_GENERATION")
        if current_input_digest != request_value["checksum"]["digest"]:
            raise ContractError("STALE_INPUT")
        if prior_outcome is None:
            return "new"
        prior_canonical = self.read(prior_outcome)
        self._pair(request_value, parse(prior_canonical))
        if outcome_canonical != prior_canonical:
            raise ContractError("CONFLICTING_OUTCOME")
        return "duplicate"

    def verify_artifact(self, artifact: Any, content: bytes) -> None:
        canonical = render(artifact)
        self.catalog.validate_schema(f"{G5_SCHEMA_ID}#/$defs/artifact", artifact)
        value = parse(canonical)
        definition = ARTIFACT_DEFINITIONS.get(value.get("role"))
        if definition is None:
            raise ContractError("ARTIFACT_ROLE")
        self.catalog.validate_schema(f"{G5_SCHEMA_ID}#/$defs/{definition}", artifact)
        if (
            len(content) != int(value["byte_length"])
            or hashlib.sha256(content).hexdigest() != value["digest"]
        ):
            raise ContractError("ARTIFACT_INTEGRITY")
        if value["role"] == "text":
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError as error:
                raise ContractError("TEXT_ENCODING") from error
            if "\0" in text:
                raise ContractError("TEXT_NUL")
