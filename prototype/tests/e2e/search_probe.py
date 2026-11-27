"""Probe an explicitly configured Search host; never claim indexing from readiness."""

import argparse
import json
import sys
import time
from datetime import UTC
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse
from urllib.request import urlopen

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--base-url")
parser.add_argument("--output", type=Path, required=True)
args = parser.parse_args()
if args.output.exists():
    parser.error("Use a new evidence filename")
records = []
if args.base_url:
    origin = urlparse(args.base_url)
    if origin.username or origin.password or origin.scheme not in {"http", "https"}:
        parser.error("Provide an HTTP(S) origin without credentials")
    for path in ("/health/live", "/health/ready"):
        start = time.monotonic()
        record = {
            "test": "search" + path.replace("/", "-"),
            "timestamp": datetime.now(UTC).isoformat(),
            "coverage": "connectivity/readiness only",
        }
        try:
            with urlopen(args.base_url.rstrip("/") + path, timeout=10) as response:
                record.update(
                    status=response.status,
                    result="passed" if response.status == 200 else "failed",
                )
        except Exception as error:
            record.update(result="failed", error_category=type(error).__name__)
        record["duration_seconds"] = round(time.monotonic() - start, 4)
        records.append(record)
records.append(
    {
        "test": "django-search-service-visualization",
        "timestamp": datetime.now(UTC).isoformat(),
        "result": "skipped",
        "duration_seconds": 0,
        "error_category": "SEARCH_INTEGRATION_NOT_IMPLEMENTED",
    },
)
args.output.parent.mkdir(parents=True, exist_ok=True)
args.output.write_text(json.dumps(records, indent=2) + "\n")
sys.stdout.write(json.dumps(records) + "\n")
raise SystemExit(int(any(row["result"] == "failed" for row in records)))
