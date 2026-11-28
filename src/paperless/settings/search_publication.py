"""Configuration for the dedicated Search indexing stream."""

import ipaddress
import os
import re
import ssl
from dataclasses import dataclass
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

PREFIX = "PAPERLESS_SEARCH_PUBLISHER_"


def flag(name, *, default):
    value = os.environ.get(PREFIX + name, str(default)).lower()
    if value in {"true", "yes", "1", "on"}:
        return True
    if value in {"false", "no", "0", "off"}:
        return False
    raise ImproperlyConfigured(PREFIX + name)


def number(name, default, maximum):
    value = os.environ.get(PREFIX + name, str(default))
    if not re.fullmatch(r"[0-9]{1,9}", value) or not 1 <= int(value) <= maximum:
        raise ImproperlyConfigured(PREFIX + name)
    return int(value)


@dataclass(frozen=True)
class Publication:
    host: str
    port: int
    tls: bool
    username: str
    password_file: Path | None
    ca_file: Path | None
    stream: str
    poll: int
    timeout: int
    lease: int
    batch_size: int
    max_attempts: int
    initial_backoff: int
    max_backoff: int
    cycle: int
    max_payload_bytes: int


def read_password(path):
    with path.open("rb") as handle:
        raw = handle.read(4097)
    password = raw.removesuffix(b"\n").removesuffix(b"\r")
    if len(raw) > 4096 or not password or b"\n" in password or b"\r" in password:
        raise ValueError("Invalid Search publisher password file")
    return password


def configure(engine):
    if not flag("ENABLED", default=False):
        return None
    if engine not in {
        "django.db.backends.postgresql",
        "documents.search_projection.postgresql",
    }:
        raise ImproperlyConfigured("Search publication requires PostgreSQL")
    host = os.getenv(PREFIX + "HOST", "")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if len(host) > 253 or not all(
            re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", part)
            for part in host.split(".")
        ):
            raise ImproperlyConfigured(PREFIX + "HOST") from None
    tls = flag("TLS", default=True)
    insecure = flag("ALLOW_INSECURE_LOCAL", default=False)
    username = os.getenv(PREFIX + "USERNAME", "")
    password = os.getenv(PREFIX + "PASSWORD_FILE")
    ca = os.getenv(PREFIX + "CA_FILE")
    if tls:
        if (
            not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", username)
            or username == "default"
        ):
            raise ImproperlyConfigured(PREFIX + "USERNAME")
        for name, path in (("PASSWORD_FILE", password), ("CA_FILE", ca)):
            if (
                not path
                or not Path(path).is_file()
                or not os.access(path, os.R_OK)
                or not Path(path).stat().st_size
            ):
                raise ImproperlyConfigured(PREFIX + name)
        try:
            read_password(Path(password))
            ssl.create_default_context(cafile=ca)
        except (ValueError, OSError):
            raise ImproperlyConfigured("Invalid Search publisher TLS inputs") from None
    elif (
        not insecure
        or host not in {"localhost", "127.0.0.1", "::1"}
        or username
        or password
        or ca
    ):
        raise ImproperlyConfigured(
            "Plaintext Search publication requires credential-free loopback testing",
        )
    stream = os.getenv(PREFIX + "STREAM", "search.indexing.v1")
    if stream != "search.indexing.v1" and not re.fullmatch(
        r"search\.indexing\.v1\.test\.[a-zA-Z0-9_-]{1,64}",
        stream,
    ):
        raise ImproperlyConfigured(PREFIX + "STREAM")
    config = Publication(
        host,
        number("PORT", 6379, 65535),
        tls,
        username,
        Path(password) if password else None,
        Path(ca) if ca else None,
        stream,
        number("POLL_SECONDS", 5, 3600),
        number("TIMEOUT_SECONDS", 5, 300),
        number("LEASE_SECONDS", 30, 3600),
        number("BATCH_SIZE", 10, 1000),
        number("MAX_ATTEMPTS", 10, 100),
        number("INITIAL_BACKOFF_SECONDS", 5, 86400),
        number("MAX_BACKOFF_SECONDS", 300, 86400),
        number("CYCLE_SECONDS", 15, 3600),
        number("MAX_PAYLOAD_BYTES", 1048576, 16777216),
    )
    if (
        config.lease <= config.timeout
        or config.cycle < config.timeout
        or config.initial_backoff > config.max_backoff
    ):
        raise ImproperlyConfigured("Invalid Search publication timing")
    return config
