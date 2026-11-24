"""Run only Activity 2 characterizations; reuse Activity 1's disposable launcher."""

import argparse
import json
import os
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import UTC
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
WORKSPACE = HERE.parents[2]
BACKEND = "src/documents/tests/test_ocr_backend.py::"
LAB_CASES = [
    "test_one_public_switch_derives_configured_cohort_gates",
    "test_public_false_prevents_new_reprocess_despite_historical_gate",
    "test_existing_i7_result_applies_with_both_admission_switches_off",
    "test_i8_public_false_preserves_existing_intake_identity",
    "test_pending_intake_never_runs_legacy_after_switch_off",
]
REVIEW_CASES = [
    "test_availability_probe_falls_back_only_for_pre_registration_availability",
    "test_safe_availability_failure_releases_snapshot_without_remote_intent",
    "test_trust_failure_does_not_activate_fallback",
    "test_i8_safe_pre_registration_fallback_keeps_original_parser",
    "test_i8_availability_failure_cannot_override_concurrent_registration",
    "test_admitted_reprocess_failure_never_invokes_legacy",
    "test_definitive_connector_rejection_preserves_post_reservation_fallback_gate",
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--review",
        action="store_true",
        help="Separate engineering evidence only",
    )
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if (output / "summary.json").exists():
        parser.error("Use a fresh evidence directory")
    env = os.environ.copy()
    env["PYTHONPATH"] = os.environ.get("LAB8_PYTHONPATH", env.get("PYTHONPATH", ""))
    env["LAB8_TOGGLE_OUTPUT"] = str(output)
    selections = [
        BACKEND + name for name in (REVIEW_CASES if args.review else LAB_CASES)
    ]
    if args.review:
        selections.append(
            "src/documents/tests/test_ocr_g5_connector.py::test_acl_http_failure_preserves_only_bounded_known_error_code",
        )
        selections.append(str(HERE / "test_error_exposure.py"))
    else:
        selections.append(str(HERE / "test_rollback.py"))
    command = [
        os.environ.get("LAB8_PYTHON", sys.executable),
        "-B",
        str(HERE.parent / "tests/contract/django_runner.py"),
        "-q",
        "--junitxml=" + str(output / "results.xml"),
        *selections,
    ]
    started = time.monotonic()
    with (output / "execution.log").open("x") as log:
        result = subprocess.run(
            command,
            cwd=WORKSPACE,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=180,
        )
    cases = ET.parse(output / "results.xml").getroot().findall(".//testcase")
    failed = sum(
        c.find("failure") is not None or c.find("error") is not None for c in cases
    )
    skipped = sum(c.find("skipped") is not None for c in cases)
    record = {
        "timestamp": datetime.now(UTC).isoformat(),
        "scope": "engineering review" if args.review else "Activity 2",
        "command": command,
        "cwd": str(WORKSPACE),
        "exit_code": result.returncode,
        "discovered": len(cases),
        "passed": len(cases) - failed - skipped,
        "failed": failed,
        "skipped": skipped,
        "duration_seconds": round(time.monotonic() - started, 3),
        "cases": [
            {"name": c.attrib["name"], "seconds": c.attrib.get("time")} for c in cases
        ],
    }
    (output / "summary.json").write_text(json.dumps(record, indent=2) + "\n")
    sys.stdout.write(
        json.dumps({k: v for k, v in record.items() if k not in {"command", "cases"}})
        + "\n",
    )
    return result.returncode or (2 if not cases else 0)


if __name__ == "__main__":
    raise SystemExit(main())
