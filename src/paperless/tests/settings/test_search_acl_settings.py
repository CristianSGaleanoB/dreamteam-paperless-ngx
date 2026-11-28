from __future__ import annotations

from pathlib import Path

import certifi
import pytest
from django.core.exceptions import ImproperlyConfigured

from paperless.settings.search_acl import SearchAclSettings
from paperless.settings.search_acl import parse_search_acl_settings


@pytest.fixture
def enabled_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for name in (
        "PAPERLESS_SEARCH_ACL_CA_FILE",
        "PAPERLESS_SEARCH_ACL_TIMEOUT_SECONDS",
        "PAPERLESS_SEARCH_ACL_MAXIMUM_CANDIDATES",
        "PAPERLESS_SEARCH_ACL_AUTOCOMPLETE_SECONDS",
        "PAPERLESS_SEARCH_ACL_AUTOCOMPLETE_TERMS",
        "PAPERLESS_SEARCH_ACL_AUTOCOMPLETE_CALLS",
        "PAPERLESS_SEARCH_ACL_AUTOCOMPLETE_ROOTS",
    ):
        monkeypatch.delenv(name, raising=False)
    secret = tmp_path / "secret"
    secret.write_text("not-a-real-secret\n")
    monkeypatch.setenv("PAPERLESS_SEARCH_ACL_ENABLED", "true")
    monkeypatch.setenv("PAPERLESS_SEARCH_ACL_URL", "https://acl.example:8443/")
    monkeypatch.setenv(
        "PAPERLESS_SEARCH_ACL_AUTHORITY",
        "https://keycloak.example/realms/paperless/",
    )
    monkeypatch.setenv("PAPERLESS_SEARCH_ACL_SECRET_FILE", str(secret))
    return secret


def test_delegation_is_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAPERLESS_SEARCH_ACL_ENABLED", raising=False)
    monkeypatch.setenv("PAPERLESS_SEARCH_ACL_URL", "not even a url")

    assert parse_search_acl_settings() is None


def test_enabled_settings_use_bounded_defaults(enabled_env: Path) -> None:
    assert parse_search_acl_settings() == SearchAclSettings(
        url="https://acl.example:8443",
        authority="https://keycloak.example/realms/paperless",
        secret_file=enabled_env,
        ca_file=None,
        timeout_seconds=5.0,
        maximum_candidates=10_000,
    )


def test_enabled_settings_read_overrides(
    enabled_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PAPERLESS_SEARCH_ACL_CA_FILE", certifi.where())
    monkeypatch.setenv("PAPERLESS_SEARCH_ACL_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("PAPERLESS_SEARCH_ACL_MAXIMUM_CANDIDATES", "50")

    parsed = parse_search_acl_settings()

    assert parsed is not None
    assert (parsed.ca_file, parsed.timeout_seconds, parsed.maximum_candidates) == (
        Path(certifi.where()),
        2.5,
        50,
    )


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PAPERLESS_SEARCH_ACL_URL", None),
        ("PAPERLESS_SEARCH_ACL_URL", "http://acl.example"),
        ("PAPERLESS_SEARCH_ACL_URL", "https://acl.example:abc"),
        ("PAPERLESS_SEARCH_ACL_URL", "https://user:password@acl.example"),
        ("PAPERLESS_SEARCH_ACL_URL", "https://acl.example?x=1"),
        ("PAPERLESS_SEARCH_ACL_URL", "https://acl.example#x"),
        ("PAPERLESS_SEARCH_ACL_AUTHORITY", None),
        ("PAPERLESS_SEARCH_ACL_AUTHORITY", "http://keycloak.example"),
        ("PAPERLESS_SEARCH_ACL_SECRET_FILE", None),
        ("PAPERLESS_SEARCH_ACL_SECRET_FILE", "/nonexistent/secret"),
        ("PAPERLESS_SEARCH_ACL_CA_FILE", "/nonexistent/ca.pem"),
        ("PAPERLESS_SEARCH_ACL_TIMEOUT_SECONDS", "0"),
        ("PAPERLESS_SEARCH_ACL_TIMEOUT_SECONDS", "31"),
        ("PAPERLESS_SEARCH_ACL_TIMEOUT_SECONDS", "soon"),
        ("PAPERLESS_SEARCH_ACL_MAXIMUM_CANDIDATES", "0"),
        ("PAPERLESS_SEARCH_ACL_MAXIMUM_CANDIDATES", "1000001"),
        ("PAPERLESS_SEARCH_ACL_MAXIMUM_CANDIDATES", "many"),
        ("PAPERLESS_SEARCH_ACL_AUTOCOMPLETE_SECONDS", "0"),
        ("PAPERLESS_SEARCH_ACL_AUTOCOMPLETE_SECONDS", "31"),
        ("PAPERLESS_SEARCH_ACL_AUTOCOMPLETE_TERMS", "0"),
        ("PAPERLESS_SEARCH_ACL_AUTOCOMPLETE_TERMS", "10001"),
        ("PAPERLESS_SEARCH_ACL_AUTOCOMPLETE_CALLS", "0"),
        ("PAPERLESS_SEARCH_ACL_AUTOCOMPLETE_CALLS", "10001"),
        ("PAPERLESS_SEARCH_ACL_AUTOCOMPLETE_ROOTS", "0"),
        ("PAPERLESS_SEARCH_ACL_AUTOCOMPLETE_ROOTS", "1000001"),
    ],
)
def test_enabled_delegation_rejects_invalid_configuration(
    enabled_env: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    value: str | None,
) -> None:
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)

    with pytest.raises(ImproperlyConfigured, match=name):
        parse_search_acl_settings()


def test_enabled_delegation_rejects_a_ca_file_that_is_not_pem(
    enabled_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PAPERLESS_SEARCH_ACL_CA_FILE", str(enabled_env))

    with pytest.raises(ImproperlyConfigured, match="PAPERLESS_SEARCH_ACL_CA_FILE"):
        parse_search_acl_settings()
