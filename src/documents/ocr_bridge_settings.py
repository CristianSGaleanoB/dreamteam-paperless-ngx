"""Explicit finite configuration for the retained isolated synthetic Python bridge.

This opt-in bridge is not the approved active C# ACL. It requires all bounded
transport settings and local trust files rather than inferring isolation from
a development environment name.
"""

import math
import os
from dataclasses import dataclass
from ipaddress import ip_address
from pathlib import Path

from paperless.settings.parsers import get_bool_from_env
from paperless.settings.parsers import get_float_from_env
from paperless.settings.parsers import get_int_from_env
from paperless.settings.parsers import get_path_from_env


@dataclass(frozen=True)
class BridgeSettings:
    """Explicit immutable transport, capacity and catalog settings for isolated synthetic Python bridge use."""

    host: str
    port: int
    username: str
    password_file: Path
    ca_file: Path
    request_stream: str
    outcome_stream: str
    dead_letter_stream: str
    group: str
    consumer: str
    operation_timeout: float
    reclaim_after_ms: int
    batch_size: int
    maximum_deliveries: int
    maximum_stream_entries: int
    poll_seconds: float
    catalog: Path

    def validate(self):
        """Require distinct exact channels, finite positive limits and existing credential/trust/catalog files."""
        try:
            ip_address(self.host)
            names = (self.request_stream, self.outcome_stream, self.dead_letter_stream)
            if (
                type(self.port) is not int
                or not 1 <= self.port <= 65535
                or any(
                    not isinstance(v, str) or not 1 <= len(v) <= 256
                    for v in (*names, self.group, self.consumer, self.username)
                )
                or len(set(names)) != 3
                or any(
                    type(v) is not int or v < 1
                    for v in (
                        self.reclaim_after_ms,
                        self.batch_size,
                        self.maximum_deliveries,
                        self.maximum_stream_entries,
                    )
                )
                or self.batch_size > 1000
                or any(
                    type(v) not in (int, float) or not math.isfinite(v) or v <= 0
                    for v in (self.operation_timeout, self.poll_seconds)
                )
                or not self.password_file.is_file()
                or not self.ca_file.is_file()
                or not self.catalog.is_dir()
            ):
                raise ValueError
        except (TypeError, ValueError, AttributeError) as error:
            raise ValueError("BRIDGE_CONFIGURATION") from error
        return self

    @classmethod
    def from_environment(cls):
        """Return None when disabled; otherwise require explicit isolated synthetic configuration and every finite setting."""
        if not get_bool_from_env("PAPERLESS_OCR_BRIDGE_ENABLED"):
            return None
        if not get_bool_from_env("PAPERLESS_OCR_BRIDGE_ISOLATED_SYNTHETIC"):
            raise ValueError("BRIDGE_ISOLATION_REQUIRED")
        integers = {
            "port",
            "reclaim_after_ms",
            "batch_size",
            "maximum_deliveries",
            "maximum_stream_entries",
        }
        floats = {"operation_timeout", "poll_seconds"}
        paths = {"password_file", "ca_file", "catalog"}
        try:
            values = {}
            for field in cls.__dataclass_fields__:
                key = "PAPERLESS_OCR_BRIDGE_" + field.upper()
                if key not in os.environ:
                    raise ValueError
                reader = (
                    get_int_from_env
                    if field in integers
                    else get_float_from_env
                    if field in floats
                    else get_path_from_env
                    if field in paths
                    else os.environ.get
                )
                values[field] = reader(key)
            return cls(**values).validate()
        except (ValueError, TypeError) as error:
            raise ValueError("BRIDGE_CONFIGURATION") from error
