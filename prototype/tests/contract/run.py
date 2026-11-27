"""Execute selected original suites; preserve exit codes and machine-readable counts."""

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

# Standalone self-check containers mount prototype at /lab rather than a checkout.
WORKSPACE = Path(
    os.environ.get("LAB8_WORKSPACE", str(Path(__file__).resolve().parents[3])),
)
if len(Path(__file__).resolve().parents) > 4:
    WORKSPACE = Path(
        os.environ.get("LAB8_WORKSPACE", str(Path(__file__).resolve().parents[4])),
    )
SUITES = {
    "ocr": (
        "ocr-service/tests/OcrService.EventContract.Tests/OcrService.EventContract.Tests.csproj",
        (
            "FullyQualifiedName~Vendored_contracts_verify_against_the_pinned_manifest|"
            "FullyQualifiedName~Loaded_catalog_accepts_and_rejects_the_canonical_event_vectors|"
            "FullyQualifiedName~Missing_required_schema_is_rejected|"
            "FullyQualifiedName~Dotnet_produced_bytes_are_accepted_and_match_the_cross_language_roundtrip_pin"
        ),
    ),
    "acl": (
        "paperless-ngx/PaperlessAcl/tests/PaperlessAcl.Tests/PaperlessAcl.Tests.csproj",
        (
            "FullyQualifiedName~PaperlessAcl.Tests.ContractTests|"
            "FullyQualifiedName~PaperlessAcl.Tests.G5DocumentInputTests|"
            "FullyQualifiedName~Truncated_pdf_is_rejected_before_transport_for_multiformat_intake"
        ),
    ),
    "search": (
        "search-service/tests/SearchService.Api.Tests/SearchService.Api.Tests.csproj",
        "FullyQualifiedName~SearchService.Api.Tests.Contracts",
    ),
}
DJANGO_CASES = [
    "src/documents/tests/test_ocr_g5_connector.py::test_dispatch_supplies_committed_reservation_and_preserves_identity",
    "src/documents/tests/test_ocr_g5_connector.py::test_unknown_publication_retains_intent_and_finite_send_budget",
    "src/documents/tests/test_ocr_intake.py::test_proven_prepublication_rejection_closes_intake_without_waiting_or_recovery",
    "src/documents/tests/test_ocr_intake.py::test_committed_receipt_duplicate_is_idempotent_and_conflict_is_held",
    "src/documents/tests/test_ocr_intake.py::test_applied_redelivery_returns_bound_document_without_running_task",
]


def counts(path, kind):
    root = ET.parse(path).getroot()
    if kind == "trx":
        counter = root.find(".//{*}Counters")
        total = int(counter.attrib["total"])
        passed = int(counter.attrib["passed"])
        failed = int(counter.attrib["failed"])
        return {
            "passed": passed,
            "failed": failed,
            "skipped": total - passed - failed,
            "discovered": total,
        }
    cases = root.findall(".//testcase")
    failed = sum(
        case.find("failure") is not None or case.find("error") is not None
        for case in cases
    )
    skipped = sum(case.find("skipped") is not None for case in cases)
    return {
        "passed": len(cases) - failed - skipped,
        "failed": failed,
        "skipped": skipped,
        "discovered": len(cases),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=["all", "django", *SUITES], default="all")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--artifacts",
        type=Path,
        help="External .NET build directory; never inside a repository",
    )
    parser.add_argument("--no-restore", action="store_true")
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    records = []
    exit_code = 0
    selected = (
        ["ocr", "acl", "django", "search"] if args.suite == "all" else [args.suite]
    )
    for suite in selected:
        env = {
            key: value
            for key, value in os.environ.items()
            if not key.startswith(("PAPERLESS_", "OCR_SERVICE_", "DJANGO_"))
        }
        env.update(DOTNET_CLI_TELEMETRY_OPTOUT="1", PYTHONDONTWRITEBYTECODE="1")
        if suite == "django":
            kind = "junit"
            result = output / "django.xml"
            command = [
                os.environ.get("LAB8_PYTHON", sys.executable),
                "-B",
                str(Path(__file__).with_name("django_runner.py")),
                "--junitxml=" + str(result),
                "-q",
                *DJANGO_CASES,
            ]
            env["PYTHONPATH"] = os.environ.get("LAB8_PYTHONPATH", "")
        else:
            kind = "trx"
            result = output / (suite + ".trx")
            project, selection = SUITES[suite]
            artifacts = (args.artifacts or output / "build") / suite
            if artifacts.resolve().is_relative_to(WORKSPACE):
                parser.error(
                    "Use an external --artifacts directory to preserve repository build trees",
                )
            artifacts.mkdir(parents=True, exist_ok=True)
            # Original tests discover catalogs above their assembly directory.
            # External links preserve that layout without copying a second catalog.
            links = {"ocr": ["OcrService.sln", "contracts"], "search": ["docs"]}.get(
                suite,
                [],
            )
            for relative in links:
                link = artifacts / relative
                source = (
                    WORKSPACE
                    / ("ocr-service" if suite == "ocr" else "search-service")
                    / relative
                )
                if not link.exists():
                    link.symlink_to(source, target_is_directory=source.is_dir())
                elif link.resolve() != source.resolve():
                    parser.error(
                        "External catalog link conflicts with the selected source",
                    )
            command = [
                "dotnet",
                "test",
                str(WORKSPACE / project),
                "--artifacts-path",
                str(artifacts),
                "--filter",
                selection,
                "--results-directory",
                str(output),
                "--logger",
                "trx;LogFileName=" + result.name,
                "-m:1",
                "-nr:false",
                "-p:UseSharedCompilation=false",
                "-p:EnableSourceControlManagerQueries=false",
                "-p:EnableSourceLink=false",
                "-p:NuGetAudit=false",
            ]
            if args.no_restore:
                command.append("--no-restore")
        if result.exists():
            parser.error(
                "Use a new output directory; existing results must not be overwritten",
            )
        started = time.monotonic()
        record = {
            "test": suite,
            "component": suite,
            "type": "contract/component",
            "timestamp": datetime.now(UTC).isoformat(),
            "command": command,
            "cwd": str(WORKSPACE),
            "report": result.name,
        }
        try:
            with (output / (suite + ".log")).open("w") as stream:
                process = subprocess.run(
                    command,
                    cwd=WORKSPACE,
                    env=env,
                    stdout=stream,
                    stderr=subprocess.STDOUT,
                    timeout=360,
                )
            record["exit_code"] = process.returncode
            record.update(counts(result, kind))
            if not record["discovered"]:
                record["error_category"] = "ZERO_TESTS_DISCOVERED"
                record["exit_code"] = record["exit_code"] or 2
        except (
            OSError,
            subprocess.TimeoutExpired,
            ET.ParseError,
            KeyError,
            TypeError,
        ) as error:
            record["exit_code"] = record.get("exit_code") or 2
            record["error_category"] = type(error).__name__
        record["duration_seconds"] = round(time.monotonic() - started, 3)
        record["result"] = "passed" if record["exit_code"] == 0 else "failed"
        if record["result"] == "passed" and not record["passed"]:
            record["result"] = "skipped"
        records.append(record)
        (output / "summary.json").write_text(json.dumps(records, indent=2) + "\n")
        sys.stdout.write(
            json.dumps(
                {key: value for key, value in record.items() if key != "command"},
            )
            + "\n",
        )
        if record["exit_code"] and not exit_code:
            exit_code = record["exit_code"]
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
