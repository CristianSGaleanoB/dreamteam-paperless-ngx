"""Configuration for delegating search queries to the Search ACL (US-038)."""

from __future__ import annotations

import os
import ssl
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured

from paperless.settings.parsers import get_bool_from_env
from paperless.settings.parsers import get_float_from_env
from paperless.settings.parsers import get_int_from_env

_PREFIX = "PAPERLESS_SEARCH_ACL_"


@dataclass(frozen=True)
class SearchAclSettings:
    url: str
    authority: str
    secret_file: Path
    ca_file: Path | None
    timeout_seconds: float
    maximum_candidates: int
    autocomplete_seconds: float = 5.0
    autocomplete_terms: int = 200
    autocomplete_calls: int = 250
    autocomplete_roots: int = 10_000


def _https_url(name: str) -> str:
    value = os.getenv(name, "")
    parsed = urlsplit(value)
    try:
        parsed.port
    except ValueError as e:
        raise ImproperlyConfigured(f"{name} has an invalid port.") from e
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ImproperlyConfigured(
            f"{name} must be an https URL without credentials, query or fragment.",
        )
    return value.rstrip("/")


def _bounded_number(name: str, parser, default, minimum, maximum):
    try:
        value = parser(name, default)
    except ValueError as e:
        raise ImproperlyConfigured(f"{name} must be a number.") from e
    if not minimum <= value <= maximum:
        raise ImproperlyConfigured(f"{name} must be between {minimum} and {maximum}.")
    return value


def parse_search_acl_settings() -> SearchAclSettings | None:
    """The validated delegation settings, or None while delegation is disabled."""
    if not get_bool_from_env(f"{_PREFIX}ENABLED"):
        return None

    url = _https_url(f"{_PREFIX}URL")
    authority = _https_url(f"{_PREFIX}AUTHORITY")

    secret_name = f"{_PREFIX}SECRET_FILE"
    secret_file = Path(os.getenv(secret_name, ""))
    if not secret_file.is_file() or not secret_file.read_text().strip():
        raise ImproperlyConfigured(f"{secret_name} must name a non-empty file.")

    ca_name = f"{_PREFIX}CA_FILE"
    ca_file = Path(os.environ[ca_name]) if os.getenv(ca_name) else None
    if ca_file is not None:
        try:
            ssl.create_default_context(cafile=ca_file)
        except OSError as e:  # ssl.SSLError is an OSError
            raise ImproperlyConfigured(f"{ca_name} must name a PEM CA file.") from e

    return SearchAclSettings(
        url=url,
        authority=authority,
        secret_file=secret_file,
        ca_file=ca_file,
        timeout_seconds=_bounded_number(
            f"{_PREFIX}TIMEOUT_SECONDS",
            get_float_from_env,
            5.0,
            0.1,
            30.0,
        ),
        maximum_candidates=_bounded_number(
            f"{_PREFIX}MAXIMUM_CANDIDATES",
            get_int_from_env,
            10_000,
            1,
            1_000_000,
        ),
        autocomplete_seconds=_bounded_number(
            f"{_PREFIX}AUTOCOMPLETE_SECONDS",
            get_float_from_env,
            5.0,
            0.1,
            30.0,
        ),
        autocomplete_terms=_bounded_number(
            f"{_PREFIX}AUTOCOMPLETE_TERMS",
            get_int_from_env,
            200,
            1,
            10000,
        ),
        autocomplete_calls=_bounded_number(
            f"{_PREFIX}AUTOCOMPLETE_CALLS",
            get_int_from_env,
            250,
            1,
            10000,
        ),
        autocomplete_roots=_bounded_number(
            f"{_PREFIX}AUTOCOMPLETE_ROOTS",
            get_int_from_env,
            10000,
            1,
            1000000,
        ),
    )
