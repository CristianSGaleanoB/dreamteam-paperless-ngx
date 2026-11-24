"""Publish additive Search evidence while checking original source and prior evidence."""

import argparse
import hashlib
import json
import shutil
import sys
import xml.etree.ElementTree as ET
from datetime import UTC
from datetime import datetime
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--run-root", type=Path, required=True)
parser.add_argument("--output", type=Path, required=True)
args = parser.parse_args()
workspace = Path(__file__).resolve().parents[4]
if args.output.exists():
    parser.error("Preserve published evidence; select a new directory")
http = json.loads((args.run_root / "http-01/search-http.json").read_text())
assert http["operational_unchanged"] and http["index_writes"] == 0
assert sum(row["result"] == "passed" for row in http["records"]) == 7
trx = args.run_root / "live-01/search-live.trx"
xml = ET.parse(trx).getroot()
counters = xml.find(".//{*}Counters").attrib
assert (counters["total"], counters["passed"], counters["failed"]) == ("1", "1", "0")
case = xml.find(".//{*}UnitTestResult").attrib
hours, minutes, seconds = case["duration"].split(":")
live = {
    "test": case["testName"],
    "timestamp": case["startTime"],
    "result": "passed",
    "passed": 1,
    "failed": 0,
    "skipped": 0,
    "duration_seconds": int(hours) * 3600 + int(minutes) * 60 + float(seconds),
    "type": "existing HTTP integration with real Elasticsearch; in-process Search host",
    "raw_report_sha256": hashlib.sha256(trx.read_bytes()).hexdigest(),
    "command": "SEARCH_TEST_ELASTICSEARCH=http://127.0.0.1:19920 dotnet test search-service/tests/SearchService.Api.Tests/SearchService.Api.Tests.csproj --artifacts-path /tmp/sd6-lab08/build/search --no-build --no-restore --filter FullyQualifiedName~Elasticsearch_readiness_uses_a_real_engine --results-directory /tmp/sd6-lab08-search/live-01 --logger 'trx;LogFileName=search-live.trx' -p:EnableSourceControlManagerQueries=false -p:EnableSourceLink=false",
    "cwd": "<workspace>",
}
source = json.loads((args.run_root / "source-before.json").read_text())
changed = [
    name
    for name, digest in source.items()
    if name != "repository-docu/analysis-artifacts/labs/lab08-dreamTeam.md"
    and hashlib.sha256((workspace / name).read_bytes()).hexdigest() != digest
]
previous = json.loads((args.run_root / "previous-evidence-before.json").read_text())
changed_evidence = [
    name
    for name, digest in previous.items()
    if hashlib.sha256((workspace / name).read_bytes()).hexdigest() != digest
]
assert not changed and not changed_evidence
args.output.mkdir(parents=True)


def write(name, value):
    raw = json.dumps(value, indent=2).replace(str(workspace), "<workspace>")
    (args.output / name).write_text(raw + "\n")


write("search-http.json", http)
write("search-live.json", live)
write(
    "search-view.json",
    json.loads((args.run_root / "view-01/search-view.json").read_text()),
)
write(
    "preservation.json",
    {
        "timestamp": datetime.now(UTC).isoformat(),
        "search_source_test_contract_config_files_checked": len(source) - 1,
        "changed": changed,
        "previous_lab_evidence_files_checked": len(previous),
        "changed_previous_evidence": changed_evidence,
        "operational_containers_unchanged": len(http["operational_after"]),
    },
)
for name in ["available-host.jsonl", "unavailable-host.jsonl"]:
    lines = (args.run_root / "http-01" / name).read_text().splitlines()
    assert all(isinstance(json.loads(line), dict) for line in lines)
    (args.output / name).write_text(
        "\n".join(lines).replace(str(workspace), "<workspace>") + "\n",
    )
shutil.copyfile(
    args.run_root / "view-01/search-http-diagnostics.png",
    args.output / "search-http-diagnostics.png",
)
(args.output / "search-build-excerpt.log").write_text(
    "\n".join(
        (args.run_root / "http-01/build.log").read_text().splitlines()[-7:],
    ).replace(str(workspace), "<workspace>")
    + "\n",
)
write(
    "sha256.json",
    {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(args.output.iterdir())
        if path.is_file()
    },
)
sys.stdout.write(
    json.dumps(
        {
            "http_passed": 7,
            "existing_live_integration_passed": 1,
            "document_e2e_skipped": 1,
            "prior_evidence_unchanged": len(previous),
            "search_files_unchanged": len(source) - 1,
        },
    )
    + "\n",
)
