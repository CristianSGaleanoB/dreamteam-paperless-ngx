"""Real HTTP OCR scenario. Uploads require an explicitly authorized disposable lane."""

import argparse
import base64
import hashlib
import json
import re
import subprocess
import sys
import time
from datetime import UTC
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler
from urllib.request import Request
from urllib.request import build_opener
from uuid import UUID
from uuid import uuid4

SAFE_ERROR_CODES = frozenset(
    {
        "REMOTE_INTAKE_NOT_FOUND",
        "SERVICE_LOCAL_METADATA_UNAVAILABLE",
        "BROKER_METADATA_UNAVAILABLE",
        "TEST_RECEIPT_STILL_PENDING",
        "READ_ONLY_OBSERVER_UNAVAILABLE",
        "TASK_HTTP_STATUS",
        "TASK_TERMINAL_DEADLINE",
        "EXPECTED_RETAINED_TRUNCATED_CORPUS",
        "UPLOAD_NOT_ACCEPTED",
        "REMOTE_INTAKE_REQUIRED",
        "EXPECTED_TERMINAL_NONPUBLICATION",
        "EXPECTED_INPUT_CONTENT_DIAGNOSTIC",
        "EXPECTED_CANONICAL_COMPLETION",
        "OUTCOME_RECEIPT_BINDING",
        "EXPECTED_OCR_CONTENT",
        "ORIGINAL_INTEGRITY",
        "RESPONSE_LIMIT",
        "INPUT_FIXTURE_BINDING",
    },
)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, url):
        return None


class HttpClient:
    def __init__(self, base, credentials, records):
        parsed = urlparse(base)
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("INVALID_ORIGIN")
        if parsed.scheme != "https" and not (
            parsed.scheme == "http"
            and parsed.hostname in {"localhost", "127.0.0.1", "django"}
        ):
            raise ValueError("HTTPS_REQUIRED")
        self.base = base.rstrip("/")
        self.records = records
        self.opener = build_opener(NoRedirect)
        if credentials.get("token"):
            self.authorization = "Token " + credentials["token"]
        else:
            self.authorization = (
                "Basic "
                + base64.b64encode(
                    (credentials["username"] + ":" + credentials["password"]).encode(),
                ).decode()
            )

    def request(self, path, *, data=None, content_type=None, correlation_id=None):
        headers = {"Authorization": self.authorization}
        if content_type:
            headers["Content-Type"] = content_type
        if correlation_id:
            headers["X-Correlation-ID"] = correlation_id
        start = time.monotonic()
        response = None
        try:
            try:
                response = self.opener.open(
                    Request(self.base + path, data=data, headers=headers),
                    timeout=30,
                )
            except HTTPError as error:
                response = error
            with response:
                body = response.read(32 * 1024 * 1024 + 1)
                if len(body) > 32 * 1024 * 1024:
                    raise ValueError("RESPONSE_LIMIT")
                return response.status, body
        finally:
            self.records.append(
                {
                    "stage": "http",
                    "method": "POST" if data is not None else "GET",
                    "path": path.split("?", 1)[0],
                    "status": response.status if response else None,
                    "response_seconds": round(time.monotonic() - start, 4),
                },
            )


def multipart(content, filename):
    boundary = "lab08" + uuid4().hex
    # The title binds a generated request to its own synthetic document.
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="title"\r\n\r\n'
        f"{Path(filename).stem}\r\n--{boundary}\r\nContent-Disposition: form-data; "
        f'name="document"; filename="{filename}"\r\nContent-Type: application/pdf\r\n\r\n'
    ).encode()
    return (
        body + content + f"\r\n--{boundary}--\r\n".encode(),
        "multipart/form-data; boundary=" + boundary,
    )


def observe(task_id, container):
    UUID(task_id)
    source = Path(__file__).with_name("observe_django.py").read_text()
    prelude = "import sys\nsys.argv = ['observe', " + repr(task_id) + "]\n"
    command = [
        "docker",
        "exec",
        "-i",
        container,
        "s6-envdir",
        "/run/s6/container_environment",
        "env",
        "PGOPTIONS=-c default_transaction_read_only=on",
        "python3",
        "manage.py",
        "shell",
        "--verbosity",
        "0",
        "-c",
        'exec(compile(__import__("sys").stdin.read(), "lab08-observer", "exec"), {"__name__": "__main__"})',
    ]
    result = subprocess.run(
        command,
        input=prelude + source,
        text=True,
        capture_output=True,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError("READ_ONLY_OBSERVER_UNAVAILABLE")
    return json.loads(
        next(
            line[5:] for line in result.stdout.splitlines() if line.startswith("LAB8=")
        ),
    )


def wait_task(client, task_id, deadline):
    while time.monotonic() < deadline:
        status, body = client.request("/api/tasks/?task_id=" + task_id)
        if status != 200:
            raise AssertionError("TASK_HTTP_STATUS")
        data = json.loads(body)
        rows = data.get("results", []) if isinstance(data, dict) else data
        own = [row for row in rows if row.get("task_id") == task_id]
        if own and own[0].get("status", "").lower() in {
            "success",
            "failure",
            "revoked",
        }:
            return own[0]
        time.sleep(min(1.0, max(0, deadline - time.monotonic())))
    raise TimeoutError("TASK_TERMINAL_DEADLINE")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:18000")
    parser.add_argument("--credentials-file", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--fixture", type=Path)
    parser.add_argument("--negative-fixture", type=Path)
    parser.add_argument(
        "--scenario",
        choices=("all", "positive", "negative"),
        default="all",
    )
    parser.add_argument(
        "--verify-task-id",
        type=lambda value: str(UUID(value)),
        help="Verify an existing positive or negative task without submitting another upload",
    )
    parser.add_argument("--django-container", default="sd6-ocr-local-django-1")
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--confirm-disposable-environment", action="store_true")
    args = parser.parse_args()
    if args.verify_task_id and args.scenario == "all":
        parser.error("--verify-task-id requires one selected scenario")
    args.output.mkdir(parents=True, exist_ok=True)
    summary = args.output / "ocr-http.json"
    if summary.exists():
        parser.error("Use a new evidence directory")
    records, http = [], []
    if (
        not args.execute
        or not args.confirm_disposable_environment
        or not args.credentials_file
    ):
        records = [
            {
                "test": name,
                "timestamp": datetime.now(UTC).isoformat(),
                "result": "skipped",
                "duration_seconds": 0,
                "error_category": "AUTHORIZED_DISPOSABLE_LANE_REQUIRED",
            }
            for name in ("ocr-http-positive", "ocr-http-truncated-pdf")
            if args.scenario == "all"
            or (name == "ocr-http-positive") == (args.scenario == "positive")
        ]
        summary.write_text(
            json.dumps({"records": records, "http": http}, indent=2) + "\n",
        )
        sys.stdout.write(json.dumps(records) + "\n")
        return 0
    if args.scenario in ("all", "positive") and not args.fixture:
        parser.error("Provide the generated raster PDF")
    if args.scenario in ("all", "negative") and not args.negative_fixture:
        parser.error("Provide the retained truncated corpus fixture")
    client = HttpClient(
        args.base_url,
        json.loads(args.credentials_file.read_text()),
        http,
    )
    # Verify access before submitting anything. No test account/token is created here.
    if client.request("/api/ui_settings/")[0] != 200:
        raise PermissionError("TEST_ACCOUNT_ACCESS_REQUIRED")
    scenarios = {"all": (False, True), "positive": (False,), "negative": (True,)}
    for negative in scenarios[args.scenario]:
        start = time.monotonic()
        record = {
            "test": "ocr-http-truncated-pdf" if negative else "ocr-http-positive",
            "timestamp": datetime.now(UTC).isoformat(),
            "component": "Django/ACL/OCR",
            "execution_mode": "verification-only" if args.verify_task_id else "upload",
            "client_correlation_id": None if args.verify_task_id else str(uuid4()),
        }
        try:
            fixture = args.negative_fixture if negative else args.fixture
            content = fixture.read_bytes()
            if negative and (len(content) != 64 or b"%%EOF" in content):
                raise ValueError("EXPECTED_RETAINED_TRUNCATED_CORPUS")
            if args.verify_task_id:
                task_id = args.verify_task_id
            else:
                data, content_type = multipart(content, "lab08-" + uuid4().hex + ".pdf")
                admission = time.monotonic()
                status, body = client.request(
                    "/api/documents/post_document/",
                    data=data,
                    content_type=content_type,
                    correlation_id=record["client_correlation_id"],
                )
                record["http_admission_seconds"] = round(
                    time.monotonic() - admission,
                    4,
                )
                if status != 200:
                    raise AssertionError("UPLOAD_NOT_ACCEPTED")
                task_id = str(UUID(json.loads(body)))
            record["task_id"] = task_id
            task = wait_task(client, task_id, start + args.timeout)
            from runtime_evidence import collect

            evidence = collect(task_id, args.django_container)
            record["distributed_evidence"] = evidence
            record["request_id"] = evidence.get("request_id")
            record["correlation_id"] = evidence.get("correlation_id")
            if not evidence.get("found"):
                raise AssertionError("REMOTE_INTAKE_REQUIRED")
            if negative:
                if (
                    args.verify_task_id
                    and evidence.get("input_sha256")
                    != hashlib.sha256(content).hexdigest()
                ):
                    raise AssertionError("INPUT_FIXTURE_BINDING")
                if not (
                    task["status"].lower() == "failure"
                    and evidence["state"] == "quarantined"
                    and evidence["canonical_id"] is None
                    and not evidence.get("receipts")
                    and evidence["service"] is None
                    and evidence.get("send_count") == 1
                    and evidence.get("hold_reason") == "PUBLICATION_REJECTED"
                ):
                    raise AssertionError("EXPECTED_TERMINAL_NONPUBLICATION")
                # API v10 exposes the stored failure under result_data; v9 maps it to result.
                if "result_data" in task:
                    details = task["result_data"]
                    diagnostic = (
                        details.get("error_message", "")
                        if isinstance(details, dict)
                        else ""
                    )
                    record["diagnostic_source"] = "result_data.error_message"
                else:
                    diagnostic = task.get("result", "")
                    record["diagnostic_source"] = "result"
                safe_code = re.search(
                    r"OCR_PUBLICATION_REJECTED:INPUT_CONTENT",
                    str(diagnostic),
                )
                if not safe_code:
                    raise AssertionError("EXPECTED_INPUT_CONTENT_DIAGNOSTIC")
                record["safe_code"] = safe_code[0]
            else:
                if not (
                    task["status"].lower() == "success"
                    and evidence["state"] == "applied"
                    and evidence["mutation_state"] == "complete"
                    and (evidence.get("service") or {}).get("state") == "completed"
                    and evidence["service"].get("published_at")
                    and evidence.get("broker", {}).get("pending_test_deliveries") == 0
                    and len(
                        [
                            r
                            for r in evidence["receipts"]
                            if r["disposition"] == "received"
                        ],
                    )
                    == 1
                ):
                    raise AssertionError("EXPECTED_CANONICAL_COMPLETION")
                if evidence["service"]["outcome_event_id"] != next(
                    r["event_id"]
                    for r in evidence["receipts"]
                    if r["disposition"] == "received"
                ):
                    raise AssertionError("OUTCOME_RECEIPT_BINDING")
                document_id = evidence["canonical_id"]
                status, body = client.request(f"/api/documents/{document_id}/")
                document = json.loads(body)
                if status != 200 or any(
                    marker not in document.get("content", "")
                    for marker in ("SD6 LAB EIGHT", "12345")
                ):
                    raise AssertionError("EXPECTED_OCR_CONTENT")
                status, original = client.request(
                    f"/api/documents/{document_id}/download/?original=true",
                )
                if (
                    status != 200
                    or hashlib.sha256(original).digest()
                    != hashlib.sha256(content).digest()
                ):
                    raise AssertionError("ORIGINAL_INTEGRITY")
                record["canonical_id"] = document_id
            record["result"] = "passed"
        except Exception as error:
            record.update(result="failed", error_category=type(error).__name__)
            if str(error) in SAFE_ERROR_CODES:
                record["safe_code"] = str(error)
        duration_key = (
            "verification_seconds" if args.verify_task_id else "total_e2e_seconds"
        )
        record[duration_key] = round(time.monotonic() - start, 4)
        records.append(record)
        summary.write_text(
            json.dumps({"records": records, "http": http}, indent=2) + "\n",
        )
        sys.stdout.write(json.dumps(record) + "\n")
        if record["result"] == "failed":
            break  # Preserve the failed request; never resubmit or delete it.
    return int(any(record["result"] == "failed" for record in records))


if __name__ == "__main__":
    raise SystemExit(main())
