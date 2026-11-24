"""Exercise the unmodified Search host over HTTP against a disposable real engine.

No indexing API exists in this source baseline. These checks never write an index.
"""

import argparse
import hashlib
import json
import os
import socket
import subprocess
import sys
import time
from datetime import UTC
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request
from urllib.request import urlopen
from uuid import uuid4

WORKSPACE = Path(__file__).resolve().parents[4]


def utc():
    return datetime.now(UTC).isoformat()


def get(url, body=None, correlation=None):
    headers = {"Content-Type": "application/json"}
    if correlation:
        headers["X-Correlation-ID"] = correlation
    try:
        response = urlopen(Request(url, data=body, headers=headers), timeout=5)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.read(1024 * 1024), dict(response.headers)


def port_free(port):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", port))


def operational_snapshot():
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
    result = []
    for name in sorted(names):
        value = subprocess.check_output(
            [
                "docker",
                "inspect",
                name,
                "--format",
                "{{.Id}} {{.Image}} {{.State.StartedAt}} {{.RestartCount}}",
            ],
            text=True,
        ).strip()
        result.append({"name": name, "identity": value})
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--artifacts",
        type=Path,
        default=Path("/tmp/sd6-lab08/build/search"),
    )
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        parser.error("Use a fresh output directory; previous evidence is preserved")
    if args.artifacts.resolve().is_relative_to(WORKSPACE):
        parser.error("Build artifacts must be outside the repositories")
    output.mkdir(parents=True)
    started = time.monotonic()
    before = operational_snapshot()
    engine_url = "http://127.0.0.1:19920"
    deadline = time.monotonic() + 120
    while True:
        try:
            status, body, headers = get(engine_url + "/")
            engine = json.loads(body)
            if status == 200 and engine.get("cluster_name") == "lab08-search":
                assert engine["version"]["number"] == "8.19.0"
                assert (
                    headers.get("X-elastic-product", headers.get("X-Elastic-Product"))
                    == "Elasticsearch"
                )
                break
        except (OSError, ValueError):
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError("OWNED_DISPOSABLE_ENGINE_REQUIRED")
        time.sleep(0.25)
    for port in (19882, 19883, 19921):
        port_free(port)
    build = [
        "dotnet",
        "build",
        str(
            WORKSPACE / "search-service/src/SearchService.Api/SearchService.Api.csproj",
        ),
        "--artifacts-path",
        str(args.artifacts.resolve()),
        "--no-restore",
        "--nologo",
        "-m:1",
        "-nr:false",
        "-p:UseSharedCompilation=false",
        "-p:EnableSourceControlManagerQueries=false",
        "-p:EnableSourceLink=false",
    ]
    with (output / "build.log").open("w") as stream:
        subprocess.run(
            build,
            stdout=stream,
            stderr=subprocess.STDOUT,
            check=True,
            timeout=120,
        )
    assembly = (
        args.artifacts.resolve() / "bin/SearchService.Api/debug/SearchService.Api.dll"
    )
    processes, streams, records = [], [], []
    commands = []
    try:
        for name, port, endpoint in (
            ("available", 19882, engine_url),
            ("unavailable", 19883, "http://127.0.0.1:19921"),
        ):
            env = {
                key: value
                for key, value in os.environ.items()
                if key in {"PATH", "HOME", "DOTNET_ROOT", "LANG", "TMPDIR"}
            }
            env.update(
                {
                    "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
                    "ASPNETCORE_ENVIRONMENT": "Development",
                    "ASPNETCORE_URLS": f"http://127.0.0.1:{port}",
                    "SearchEngine__Provider": "Elasticsearch",
                    "SearchEngine__Endpoint": endpoint,
                    "SearchEngine__TimeoutSeconds": "2",
                    "Logging__Console__FormatterName": "json",
                    "Logging__Console__FormatterOptions__TimestampFormat": "O",
                },
            )
            stream = (output / (name + "-host.jsonl")).open("w")
            streams.append(stream)
            command = ["dotnet", str(assembly)]
            process = subprocess.Popen(
                command,
                env=env,
                cwd=output,
                stdout=stream,
                stderr=subprocess.STDOUT,
            )
            processes.append(process)
            commands.append(
                {
                    "host": name,
                    "command": command,
                    "environment": {
                        key: value
                        for key, value in env.items()
                        if key not in {"PATH", "HOME", "DOTNET_ROOT", "LANG", "TMPDIR"}
                    },
                },
            )
            deadline = time.monotonic() + 30
            while True:
                if process.poll() is not None:
                    raise RuntimeError("OWNED_SEARCH_HOST_EXITED")
                try:
                    if get(f"http://127.0.0.1:{port}/health/live")[0] == 200:
                        break
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError("SEARCH_HOST_STARTUP")
                time.sleep(0.1)
        scenarios = [
            ("search-http-health", 19882, "/health", None, 200, b"Healthy", None),
            (
                "search-http-liveness",
                19882,
                "/health/live",
                None,
                200,
                b"Healthy",
                None,
            ),
            (
                "search-http-real-engine-readiness",
                19882,
                "/health/ready",
                None,
                200,
                b"Healthy",
                None,
            ),
            (
                "search-http-dependency-unavailable",
                19883,
                "/health/ready",
                None,
                503,
                b"Unhealthy",
                "DEPENDENCY_UNAVAILABLE",
            ),
            (
                "search-http-liveness-during-engine-failure",
                19883,
                "/health/live",
                None,
                200,
                b"Healthy",
                None,
            ),
            (
                "search-http-query-route-not-implemented",
                19882,
                "/api/v1/search/candidates",
                b'{"mode":"TEXT","query":"lab08-synthetic"}',
                404,
                b"",
                "ROUTE_NOT_IMPLEMENTED",
            ),
            (
                "search-http-suggestions-route-not-implemented",
                19882,
                "/api/v1/search/suggestions",
                b'{"prefix":"lab08"}',
                404,
                b"",
                "ROUTE_NOT_IMPLEMENTED",
            ),
        ]
        for (
            name,
            port,
            path,
            payload,
            expected_status,
            expected_body,
            category,
        ) in scenarios:
            test_start = time.monotonic()
            record = {
                "test": name,
                "timestamp": utc(),
                "type": "HTTP integration",
                "backend": "Elasticsearch 8.19.0",
                "environment": "isolated sd6-lab08-search",
                "method": "POST" if payload is not None else "GET",
                "path": path,
                "client_correlation_id": str(uuid4()),
                "correlation_id": None,
                "result_count": None,
                "error_category": category,
            }
            try:
                status, body, headers = get(
                    f"http://127.0.0.1:{port}" + path,
                    payload,
                    record["client_correlation_id"],
                )
                record["response_seconds"] = round(time.monotonic() - test_start, 6)
                record["http_status"] = status
                record["correlation_id"] = headers.get("X-Correlation-ID")
                assert status == expected_status, "HTTP_STATUS"
                assert body == expected_body, "RESPONSE_SHAPE"
                if expected_body:
                    assert headers.get("Content-Type", "").startswith("text/plain"), (
                        "CONTENT_TYPE"
                    )
                record.update(
                    result="passed",
                    response_shape="health text" if expected_body else "empty 404 body",
                )
            except Exception as error:
                record.update(result="failed", error_category=type(error).__name__)
            record["duration_seconds"] = round(time.monotonic() - test_start, 6)
            records.append(record)
            sys.stdout.write(json.dumps(record) + "\n")
            sys.stdout.flush()
        records.append(
            {
                "test": "search-document-index-query-visualization",
                "timestamp": utc(),
                "type": "document E2E",
                "result": "skipped",
                "backend": "Elasticsearch 8.19.0",
                "environment": "isolated sd6-lab08-search",
                "http_status": None,
                "result_count": None,
                "response_seconds": None,
                "duration_seconds": 0,
                "correlation_id": None,
                "error_category": "INDEXING_AND_QUERY_NOT_IMPLEMENTED",
            },
        )
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        for stream in streams:
            stream.close()
        after = operational_snapshot()
        result = {
            "timestamp": utc(),
            "command": sys.argv,
            "cwd": str(WORKSPACE),
            "build_command": build,
            "hosts": commands,
            "api_assembly_sha256": hashlib.sha256(assembly.read_bytes()).hexdigest(),
            "engine": {
                "cluster_name": engine["cluster_name"],
                "version": engine["version"]["number"],
            },
            "records": records,
            "duration_seconds": round(time.monotonic() - started, 3),
            "operational_before": before,
            "operational_after": after,
            "operational_unchanged": before == after,
            "index_writes": 0,
        }
        (output / "search-http.json").write_text(json.dumps(result, indent=2) + "\n")
    return int(
        before != after
        or any(row["result"] == "failed" for row in records)
        or not records,
    )


if __name__ == "__main__":
    raise SystemExit(main())
