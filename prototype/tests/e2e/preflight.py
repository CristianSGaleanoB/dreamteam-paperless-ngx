"""Read-only inventory and HTTP admission checks; never resolve private Compose values."""

import argparse
import json
import subprocess
import sys
import time
from datetime import UTC
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--output", type=Path, required=True)
args = parser.parse_args()
if args.output.exists():
    parser.error("Use a new evidence filename")
start = time.monotonic()
records = {"timestamp": datetime.now(UTC).isoformat(), "containers": [], "http": []}
names = subprocess.check_output(
    [
        "docker",
        "ps",
        "--filter",
        "label=com.docker.compose.project=sd6-ocr-local",
        "--format",
        "{{.Names}}",
    ],
    text=True,
).splitlines()
format_string = (
    '{"id":{{json .Id}},"image":{{json .Image}},"status":{{json .State.Status}},'
    '"started_at":{{json .State.StartedAt}},"restarts":{{json .RestartCount}}}'
)
for name in sorted(names):
    value = json.loads(
        subprocess.check_output(
            ["docker", "inspect", name, "--format", format_string],
            text=True,
        ),
    )
    value["name"] = name
    records["containers"].append(value)
records["compose_files"] = (
    subprocess.check_output(
        [
            "docker",
            "inspect",
            "sd6-ocr-local-django-1",
            "--format",
            '{{index .Config.Labels "com.docker.compose.project.config_files"}}',
        ],
        text=True,
    )
    .strip()
    .split(",")
)
for path, expected in [("/accounts/login/", 200), ("/api/documents/?page_size=1", 401)]:
    admitted = time.monotonic()
    try:
        with urlopen("http://127.0.0.1:18000" + path, timeout=15) as response:
            status = response.status
    except HTTPError as error:
        status = error.code
    records["http"].append(
        {
            "path": path.split("?")[0],
            "status": status,
            "expected_status": expected,
            "result": "passed" if status == expected else "failed",
            "response_seconds": round(time.monotonic() - admitted, 4),
        },
    )
records["duration_seconds"] = round(time.monotonic() - start, 3)
args.output.parent.mkdir(parents=True, exist_ok=True)
args.output.write_text(json.dumps(records, indent=2) + "\n")
sys.stdout.write(
    json.dumps(
        {
            "containers": len(records["containers"]),
            "http": records["http"],
            "duration_seconds": records["duration_seconds"],
        },
    )
    + "\n",
)
raise SystemExit(
    int(not names or any(row["result"] != "passed" for row in records["http"])),
)
