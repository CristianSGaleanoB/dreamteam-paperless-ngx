#!/usr/bin/env python3
"""Resolve one running Compose service without relying on physical container names."""

import re
import sys

import deployment

try:
    if len(sys.argv) != 2 or not re.fullmatch(
        r"[a-zA-Z0-9][a-zA-Z0-9_.-]*",
        sys.argv[1],
    ):
        raise RuntimeError("Usage: container.sh SERVICE")
    deployment.check()
    identifiers = (
        deployment.docker(
            "docker",
            "ps",
            "-q",
            "--filter",
            "label=com.docker.compose.project=" + deployment.PROJECT,
            "--filter",
            "label=com.docker.compose.service=" + sys.argv[1],
        )
        .decode()
        .split()
    )
    if len(identifiers) != 1:
        raise RuntimeError(
            "Expected exactly one running instance of the selected service",
        )
    print(identifiers[0])  # noqa: T201
except (OSError, ValueError, KeyError, RuntimeError) as error:
    print(  # noqa: T201
        "FAILED:",
        str(error)
        if isinstance(error, RuntimeError)
        else "Container lookup failed; private output suppressed",
        file=sys.stderr,
    )
    sys.exit(1)
