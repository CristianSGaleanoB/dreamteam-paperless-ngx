"""Operator diagnostics for one lab request; never a production integration path."""

import argparse
import json
import re
import runpy
import subprocess
import sys
from pathlib import Path
from uuid import UUID

from ocr_http import observe


def collect(task_id, container="sd6-ocr-local-django-1"):
    evidence = observe(task_id, container)
    if not evidence.get("found"):
        raise RuntimeError("REMOTE_INTAKE_NOT_FOUND")
    request_id = str(UUID(evidence["request_id"]))
    generation = int(evidence["generation"])
    query = f"""SELECT json_build_object('request_id',j.request_id,'generation',j.generation,
      'state',j.state,'created_at',j.created_at,'terminal_at',j.updated_at,
      'outcome_event_id',j.outcome_event_id,'outbox_created_at',o.created_at,'published_at',o.published_at)
      FROM ocr_service.jobs j LEFT JOIN ocr_service.outbox o USING(request_id,generation)
      WHERE j.request_id='{request_id}'::uuid AND j.generation={generation};"""
    result = subprocess.run(
        [
            "docker",
            "exec",
            "--user",
            "postgres",
            "-i",
            "sd6-ocr-local-ocr-db-1",
            "sh",
            "-c",
            'PGOPTIONS="-c default_transaction_read_only=on" psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At',
        ],
        input=query,
        text=True,
        capture_output=True,
        timeout=20,
    )
    if result.returncode:
        raise RuntimeError("SERVICE_LOCAL_METADATA_UNAVAILABLE")
    lines = [line for line in result.stdout.splitlines() if line.startswith("{")]
    evidence["service"] = json.loads(lines[0]) if lines else None
    receipts = [
        receipt
        for receipt in evidence.get("receipts", [])
        if receipt["disposition"] == "received"
    ]
    if receipts:
        # Resolve existing transport configuration in memory; never serialize its environment.
        workspace = Path(__file__).resolve().parents[4]
        control = runpy.run_path(
            str(workspace / "ocr-service/docker/multiformat/control.py"),
            run_name="lab08_config",
        )
        acl = control["model"]()["services"]["acl"]
        mount = next(
            volume
            for volume in acl["volumes"]
            if volume.get("target") == "/run/ocr-acl"
        )
        password = (Path(mount["source"]) / "broker-password").read_text().strip()
        user = acl["environment"]["Acl__G5__Runtime__BrokerUser"]
        checked = 0
        for receipt in receipts:
            result = subprocess.run(
                [
                    "docker",
                    "exec",
                    "-i",
                    "sd6-ocr-local-g5-broker-1",
                    "valkey-cli",
                    "--tls",
                    "--cacert",
                    "/run/ocr-valkey/ca.pem",
                    "--user",
                    user,
                    "--askpass",
                    "--no-auth-warning",
                    "--raw",
                    "XPENDING",
                    receipt["stream"],
                    receipt["group"],
                    receipt["entry_id"],
                    receipt["entry_id"],
                    "1",
                ],
                input=password + "\n",
                text=True,
                capture_output=True,
                timeout=15,
            )
            raw = result.stdout + result.stderr
            if result.returncode or any(
                code in raw
                for code in ("ERR", "NOAUTH", "NOPERM", "WRONGPASS", "NOGROUP")
            ):
                raise RuntimeError("BROKER_METADATA_UNAVAILABLE")
            if re.search(r"\b\d+-\d+\b", raw):
                raise RuntimeError("TEST_RECEIPT_STILL_PENDING")
            checked += 1
        evidence["broker"] = {
            "received_deliveries_checked": checked,
            "pending_test_deliveries": 0,
            "tls": True,
        }
    return evidence


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new evidence file")
    result = collect(args.task_id)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    sys.stdout.write("Scoped read-only runtime evidence collected" + "\n")
