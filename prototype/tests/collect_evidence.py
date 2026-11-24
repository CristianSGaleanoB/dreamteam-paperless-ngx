"""Publish selected sanitized execution evidence without copying service source or test bodies."""

import argparse
import hashlib
import importlib.util
import json
import shutil
import sys
from datetime import UTC
from datetime import datetime
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--run-root", type=Path, required=True)
parser.add_argument("--browser-run", required=True)
parser.add_argument("--output", type=Path, required=True)
args = parser.parse_args()
workspace = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location(
    "contract_runner",
    Path(__file__).parent / "contract/run.py",
)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
output = args.output
output.mkdir(parents=True, exist_ok=True)


def sanitize(value):
    if isinstance(value, str):
        return value.replace(str(workspace), "<workspace>")
    if isinstance(value, list):
        return [sanitize(item) for item in value]
    if isinstance(value, dict):
        return {key: sanitize(item) for key, item in value.items()}
    return value


def write(name, value):
    path = output / name
    if path.exists():
        raise FileExistsError("Do not overwrite published evidence")
    path.write_text(json.dumps(sanitize(value), indent=2) + "\n")


contracts = []
excerpts = []
for directory in (
    "contract-ocr-03",
    "contract-acl",
    "contract-django-02",
    "contract-search-02",
):
    folder = args.run_root / directory
    (record,) = json.loads((folder / "summary.json").read_text())
    report = folder / record["report"]
    actual = runner.counts(report, "junit" if record["test"] == "django" else "trx")
    assert all(record[key] == value for key, value in actual.items())
    assert record["exit_code"] == 0 and record["passed"] > 0
    record["raw_report_sha256"] = hashlib.sha256(report.read_bytes()).hexdigest()
    contracts.append(record)
    lines = (folder / (record["test"] + ".log")).read_text().splitlines()
    excerpts += ["=== " + record["test"] + " final execution ===", *lines[-8:], ""]
write("contract-results.json", contracts)
browser = json.loads((args.run_root / args.browser_run / "browser.json").read_text())
assert len(browser["records"]) == 4 and all(
    row["result"] == "passed" for row in browser["records"]
)
write("browser-results.json", browser)
for name in (
    "01-document-list.png",
    "02-document-detail.png",
    "03-document-preview.png",
):
    shutil.copyfile(args.run_root / args.browser_run / name, output / name)
blocked = json.loads((args.run_root / "ocr-prepared/ocr-http.json").read_text())[
    "records"
]
blocked += json.loads((args.run_root / "search-availability.json").read_text())
write("blocked-e2e.json", blocked)
write(
    "compose-result.json",
    json.loads((args.run_root / "docker-harness-final.json").read_text()),
)
for name in ("preflight-before.json", "preflight-after.json"):
    write(name, json.loads((args.run_root / name).read_text()))
before = json.loads((args.run_root / "preflight-before.json").read_text())["containers"]
after = json.loads((args.run_root / "preflight-after.json").read_text())["containers"]
assert before == after, (
    "Operational container identities/state changed; review before publishing"
)
protected = json.loads((args.run_root / "preservation-before.json").read_text())
changed, missing = [], []
for name, digest in protected.items():
    source = workspace / name
    if not source.exists():
        missing.append(name)
    elif hashlib.sha256(source.read_bytes()).hexdigest() != digest:
        changed.append(name)
write(
    "preservation.json",
    {
        "timestamp": datetime.now(UTC).isoformat(),
        "baseline_files_checked": len(protected),
        "missing": missing,
        "differences_from_earlier_baseline": changed,
        "operational_containers_unchanged": len(before),
        "note": "Two out-of-scope Compose differences were detected on continuation; not attributed or normalized. No application/source/test/contract difference was found in the scoped baseline.",
    },
)
attempts = []
for report in sorted(args.run_root.glob("contract-*/summary.json")):
    for row in json.loads(report.read_text()):
        if row["result"] != "passed":
            attempts.append({"attempt": report.parent.name, **row})
for report in sorted(args.run_root.glob("browser-*/browser.json")):
    value = json.loads(report.read_text())
    if report.parent.name != args.browser_run:
        attempts.append({"attempt": report.parent.name, "records": value["records"]})
write("earlier-attempts.json", attempts)
measurements = {
    "contracts": [
        {"test": row["test"], "duration_seconds": row["duration_seconds"]}
        for row in contracts
    ],
    "browser": browser["records"],
    "operational_read_only_http": json.loads(
        (args.run_root / "preflight-before.json").read_text(),
    )["http"],
    "distributed_ocr": {
        stage: "Not measured"
        for stage in (
            "http_admission",
            "queue_wait",
            "ocr_processing",
            "publication_delivery",
            "canonical_materialization",
            "total_e2e",
        )
    },
}
write("measurements.json", measurements)
(output / "execution-excerpts.log").write_text(sanitize("\n".join(excerpts)) + "\n")
files = [path for path in output.iterdir() if path.is_file()]
write(
    "sha256.json",
    {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(files)
    },
)
sys.stdout.write(
    json.dumps(
        {
            "contracts_passed": sum(row["passed"] for row in contracts),
            "browser_passed": len(browser["records"]),
            "e2e_skipped": len(blocked),
            "evidence_files": len(files) + 1,
            "operational_containers_unchanged": len(before),
        },
    )
    + "\n",
)
