"""Resolve existing OCR Compose controls without loading private env files or running services."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from datetime import UTC
from datetime import datetime
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[3]
COMPOSE = WORKSPACE / "ocr-service/docker/compose"
SELECTOR = "OCR_SERVICE_MICROSERVICE"
GATES = ("PAPERLESS_OCR_G1_ENABLED", "PAPERLESS_OCR_G5_CONNECTOR_ENABLED")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new evidence file")
    records = []
    with tempfile.TemporaryDirectory(prefix="lab08-compose-flags-") as temporary:
        root = Path(temporary)
        rollback = root / "rollback.yaml"
        rollback.write_text(
            'services:\n  django:\n    environment:\n      OCR_SERVICE_MICROSERVICE: "false"\n',
        )
        # Compose parses these placeholders only; no credential or mount is used.
        env = {
            key: os.environ[key]
            for key in ("PATH", "HOME", "LANG")
            if key in os.environ
        }
        env.update(
            {
                "SD6_LOCAL_INPUT_ROOT": str(root / "unused-inputs"),
                "SD6_LOCAL_ARTIFACT_ROOT": str(root / "unused-artifacts"),
                "KEYCLOAK_TLS_CERT_FILE": str(root / "unused.crt"),
                "KEYCLOAK_TLS_KEY_FILE": str(root / "unused.key"),
                **{
                    key: "lab08-unused-placeholder"
                    for key in (
                        "KEYCLOAK_DB_PASSWORD",
                        "KEYCLOAK_ACL_CLIENT_SECRET",
                        "KEYCLOAK_OPERATOR_CLIENT_SECRET",
                        "KEYCLOAK_DJANGO_CLIENT_SECRET",
                    )
                },
            },
        )
        base = [
            COMPOSE / name
            for name in (
                "compose.yaml",
                "compose.iam.yaml",
                "compose.local-integration.yaml",
            )
        ]
        enabled = COMPOSE / "compose.ocr-enabled.local.yaml"
        stages = [
            ("default_disabled", [], {}, "false", "false"),
            (
                "environment_enabled",
                [],
                {key: "true" for key in (SELECTOR, *GATES)},
                "true",
                "true",
            ),
            (
                "enabled_overlay_overrides_shell_false",
                [enabled],
                {SELECTOR: "false"},
                "true",
                "true",
            ),
            (
                "last_overlay_disables_admission",
                [enabled, rollback],
                {},
                "false",
                "true",
            ),
            ("restore_enabled_model", [enabled], {}, "true", "true"),
        ]
        for name, overlays, overrides, selection, gate in stages:
            command = [
                "docker",
                "compose",
                "--env-file",
                "/dev/null",
                "-p",
                "sd6-lab08-flags-config",
            ]
            for source in [*base, *overlays]:
                command.extend(["-f", str(source)])
            command.extend(["config", "--no-env-resolution", "--format", "json"])
            started = time.monotonic()
            run = subprocess.run(
                command,
                cwd=root,
                env={**env, **overrides},
                capture_output=True,
                text=True,
                timeout=30,
            )
            record = {"stage": name, "exit_code": run.returncode}
            if run.returncode:
                record.update(result="failed", safe_code="COMPOSE_CONFIG_FAILED")
            else:
                model = json.loads(run.stdout)
                actual = model["services"]["django"]["environment"]
                expected = {SELECTOR: selection, **{key: gate for key in GATES}}
                controls = {key: actual.get(key) for key in expected}
                cloud_disabled = all(
                    actual.get(key) == ""
                    for key in (
                        "PAPERLESS_REMOTE_OCR_ENGINE",
                        "PAPERLESS_REMOTE_OCR_API_KEY",
                        "PAPERLESS_REMOTE_OCR_ENDPOINT",
                    )
                )
                record.update(
                    controls=controls,
                    expected=expected,
                    cloud_disabled=cloud_disabled,
                    result="passed"
                    if controls == expected and cloud_disabled
                    else "failed",
                )
            record["duration_seconds"] = round(time.monotonic() - started, 4)
            records.append(record)
    failed = sum(row["result"] == "failed" for row in records)
    report = {
        "timestamp": datetime.now(UTC).isoformat(),
        "scope": "actual Compose resolution only; no env-file loading or runtime action",
        "passed": len(records) - failed,
        "failed": failed,
        "skipped": 0,
        "records": records,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x") as stream:
        json.dump(report, stream, indent=2)
        stream.write("\n")
    sys.stdout.write(json.dumps(report, indent=2) + "\n")
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
