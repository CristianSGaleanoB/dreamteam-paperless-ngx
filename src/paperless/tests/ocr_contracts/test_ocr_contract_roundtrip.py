from __future__ import annotations

import pytest

from paperless.tests.ocr_contracts.reference import Catalog
from paperless.tests.ocr_contracts.reference import G5Reference
from paperless.tests.ocr_contracts.reference import canonicalize
from paperless.tests.ocr_contracts.reference import digest
from paperless.tests.ocr_contracts.reference import parse
from paperless.tests.ocr_contracts.reference import to_json
from paperless.tests.ocr_contracts.test_ocr_contract_parity import CATALOG
from paperless.tests.ocr_contracts.test_ocr_contract_parity import VECTORS

ROUNDTRIP_LEDGER_SHA256 = (
    "8e04a59afcb0854604edb7fab0e6959e8060a10a06756aa2989e79d5bac2d51c"
)


def _vectors(name: str):
    return parse((VECTORS / name).read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def catalog() -> Catalog:
    return Catalog(CATALOG)


@pytest.fixture(scope="module")
def g5(catalog: Catalog) -> G5Reference:
    return G5Reference(catalog, _vectors("g5.v2.json")["engine_digest"])


@pytest.fixture(scope="module")
def produced(g5: G5Reference) -> list[tuple[str, str, str]]:
    events = [
        (case["id"], "event", canonicalize(to_json(case["instance"])))
        for case in _vectors("events.v1.json")
        if case["valid"]
    ]
    snapshots = [
        (case["id"], "g5", g5.read(case["raw"]))
        for case in _vectors("g5.v2.json")["cases"]
        if case["operation"] == "read" and case["valid"]
    ]
    return events + snapshots


def test_every_valid_event_and_g5_vector_is_produced(produced) -> None:
    assert [kind for _, kind, _ in produced].count("event") >= 1
    assert [kind for _, kind, _ in produced].count("g5") >= 1


def test_python_produced_bytes_are_accepted_by_the_python_consumer(
    catalog: Catalog,
    g5: G5Reference,
    produced,
) -> None:
    for identifier, kind, canonical in produced:
        assert canonicalize(canonical) == canonical, identifier
        if kind == "event":
            catalog.read_event(canonical)
        else:
            assert g5.read(canonical) == canonical, identifier


def test_python_produced_bytes_match_the_cross_language_roundtrip_pin(produced) -> None:
    ledger = "\n".join(
        f"{identifier}\t{canonical}" for identifier, _, canonical in produced
    )
    assert digest(ledger) == ROUNDTRIP_LEDGER_SHA256
