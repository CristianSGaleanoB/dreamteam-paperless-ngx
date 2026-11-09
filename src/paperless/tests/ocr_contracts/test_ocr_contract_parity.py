"""G-A Python parity with the canonical OCR contract catalog.

Every case comes from the shared vectors in
``specs/ocr-migration-design/contracts/vectors``; expected results are the vectors' own
``valid``/``canonical``/``digest`` fields, which the .NET validators also satisfy.
"""

from __future__ import annotations

import hashlib
import json
import struct
from base64 import b64decode
from pathlib import Path

import pytest

from paperless.tests.ocr_contracts.reference import Catalog
from paperless.tests.ocr_contracts.reference import ContractError
from paperless.tests.ocr_contracts.reference import G5Reference
from paperless.tests.ocr_contracts.reference import canonicalize
from paperless.tests.ocr_contracts.reference import number
from paperless.tests.ocr_contracts.reference import parse
from paperless.tests.ocr_contracts.reference import to_json

REPOSITORY = Path(__file__).resolve().parents[4]
CATALOG = REPOSITORY / "specs" / "ocr-migration-design" / "contracts"
VALIDATORS = REPOSITORY / "PaperlessAcl" / "src" / "PaperlessAcl.Contracts"
VECTORS = CATALOG / "vectors"

# SHA-256 of ocr-service/contracts/manifest.sha256 (CanonicalCatalog.PinnedManifestSha256).
SERVICE_PINNED_MANIFEST_SHA256 = (
    "93a015ef6d17fcf417925f5eb829edbf92bac71437fdbf9d40a361ed6ababeee"
)


def _vectors(name: str):
    path = VECTORS / name
    if not path.is_file():
        pytest.fail(f"canonical vector file is missing: {path}")
    return parse(path.read_text(encoding="utf-8"))


def _cases(name: str, key: str | None = "cases"):
    data = _vectors(name)
    cases = data if key is None else data[key]
    return [pytest.param(case, id=case["id"]) for case in cases]


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return Catalog(CATALOG)


@pytest.fixture(scope="module")
def g5(catalog: Catalog) -> G5Reference:
    return G5Reference(catalog, _vectors("g5.v2.json")["engine_digest"])


def _accepted(action) -> bool:
    try:
        action()
    except ContractError:
        return False
    return True


def test_source_revision_matches_the_service_pin() -> None:
    """The monolith source and the service's vendored copy pin one revision.

    Rebuilds ``ocr-service/contracts/manifest.sha256`` from this repository's
    canonical catalog and validator sources and compares it with the service pin.
    """
    entries = [
        (f"catalog/{path.relative_to(CATALOG).as_posix()}", path)
        for path in CATALOG.rglob("*.json")
    ]
    entries += [
        (f"runtime/{path.name}", path)
        for path in VALIDATORS.iterdir()
        if path.suffix in {".cs", ".csproj"}
    ]
    manifest = "".join(
        f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {name}\n"
        for name, path in sorted(entries, key=lambda entry: entry[0].encode())
    )

    assert len(entries) == 15
    assert (
        hashlib.sha256(manifest.encode()).hexdigest() == SERVICE_PINNED_MANIFEST_SHA256
    )


def test_catalog_rejects_unreviewed_schema_keywords(tmp_path: Path) -> None:
    (tmp_path / "x.v1.schema.json").write_text(
        json.dumps({"$id": "urn:test:x", "format": "uuid"}),
    )

    with pytest.raises(ContractError):
        Catalog(tmp_path)


@pytest.mark.parametrize("case", _cases("events.v1.json", key=None))
def test_event_vectors(catalog: Catalog, case: dict) -> None:
    accepted = _accepted(lambda: catalog.read_event(to_json(case["instance"])))

    assert accepted is case["valid"]


@pytest.mark.parametrize("case", _cases("identity.v1.json"))
def test_identity_vectors(catalog: Catalog, case: dict) -> None:
    schema = f"{_vectors('identity.v1.json')['schema_id']}#/$defs/{case['definition']}"

    accepted = _accepted(lambda: catalog.validate_schema(schema, case["instance"]))

    assert accepted is case["valid"]


@pytest.mark.parametrize("case", _cases("jcs.v1.json"))
def test_jcs_vectors(case: dict) -> None:
    if "binary64" in case:
        bits = int(case["binary64"], 16)
        value = struct.unpack(">d", bits.to_bytes(8, "big"))[0]
        produce = lambda: number(value)  # noqa: E731
    else:
        produce = lambda: canonicalize(case["raw"])  # noqa: E731

    try:
        canonical = produce()
    except ContractError:
        canonical = None

    assert (canonical is not None) is case["valid"]
    if canonical is not None:
        assert canonical == case["canonical"]
        assert hashlib.sha256(canonical.encode()).hexdigest() == case["digest"]


@pytest.mark.parametrize("case", _cases("g5.v2.json"))
def test_g5_vectors(g5: G5Reference, case: dict) -> None:
    def run() -> None:
        operation = case["operation"]
        if operation == "read":
            g5.read(case["raw"])
        elif operation == "binding":
            g5.validate_outcome(
                case["request"],
                case["outcome"],
                int(case["current_generation"]),
                case["current_input_digest"],
                case.get("prior_outcome"),
            )
        elif operation == "artifact":
            g5.verify_artifact(case["artifact"], b64decode(case["content_base64"]))
        else:
            pytest.fail(f"unknown vector operation {operation}")

    assert _accepted(run) is case["valid"]
