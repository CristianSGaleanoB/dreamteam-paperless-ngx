#!/usr/bin/env python3
"""Independent Paperless Docker operations; never loads repository .env files."""

import argparse
import errno
import hashlib
import importlib.util
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from operation_lock import locked

REPO = Path(__file__).resolve().parents[2]
COMPONENT = "paperless"
DEFAULT_WEB_PORT = 18000
identity = hashlib.sha256(str(REPO).encode()).hexdigest()[:12]
STATE = (
    Path(
        os.environ.get(
            "SD6_PAPERLESS_STATE",
            os.environ.get(
                "SD6_PAPERLESS_DEV_STATE",
                str(
                    Path(
                        os.environ.get(
                            "XDG_STATE_HOME",
                            str(Path.home() / ".local/state"),
                        ),
                    )
                    / "sd6"
                    / ("paperless-" + identity),
                ),
            ),
        ),
    )
    .expanduser()
    .resolve()
)

# Existing installations keep their saved identity and therefore their volumes.
# An explicit conflicting project still fails check(); it never migrates implicitly.
recorded_project = "paperless"
if (STATE / "ready.json").is_file():
    recorded_project = json.loads((STATE / "ready.json").read_text()).get(
        "project",
        "sd6-paperless-dev",
    )
PROJECT = os.environ.get(
    "SD6_PAPERLESS_PROJECT",
    os.environ.get("SD6_PAPERLESS_DEV_PROJECT", recorded_project),
)
if not re.fullmatch(r"[a-z0-9][a-z0-9_-]+", PROJECT):
    raise RuntimeError("Invalid Paperless Compose project identity")

RESOURCE_VOLUMES = ["data", "media", "pgdata", "redisdata", "export", "consume"]
RESOURCE_NETWORKS = ["default", "connector"]
RESOURCE_PROJECT = recorded_project
if (STATE / "ready.json").is_file():
    RESOURCE_PROJECT = json.loads((STATE / "ready.json").read_text()).get(
        "retained_project",
        PROJECT,
    )
else:
    RESOURCE_PROJECT = PROJECT


def read_ocr_binding(state):
    spec = importlib.util.spec_from_file_location(
        "sd6_paperless_ocr_binding",
        REPO / "scripts/docker/ocr_configuration.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.read_binding(REPO, state)


def web_port():
    configured = None
    env_file = STATE / "paperless.env"
    if env_file.is_file():
        urls = [
            line.split("=", 1)[1].strip().strip("'\"")
            for line in env_file.read_text().splitlines()
            if line.startswith("PAPERLESS_URL=")
        ]
        if len(urls) != 1:
            raise RuntimeError(
                "Generated PAPERLESS_URL is missing or ambiguous; state preserved",
            )
        configured = urlsplit(urls[0]).port
        if configured is None:
            raise RuntimeError(
                "Generated PAPERLESS_URL must include its saved port; state preserved",
            )
    requested = os.environ.get("SD6_WEB_PORT")
    try:
        port = (
            int(requested) if requested is not None else configured or DEFAULT_WEB_PORT
        )
    except ValueError:
        raise RuntimeError(
            "SD6_WEB_PORT must be an integer between 1 and 65535",
        ) from None
    if not 1 <= port <= 65535:
        raise RuntimeError("SD6_WEB_PORT must be an integer between 1 and 65535")
    if configured is not None and configured != port:
        raise RuntimeError(
            f"Existing state uses port {configured}; SD6_WEB_PORT={port} would change it. "
            "Keep the saved port or select a new SD6_PAPERLESS_DEV_STATE; credentials are preserved.",
        )
    return port


def check_port_available():
    port = web_port()
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError as error:
            if error.errno != errno.EADDRINUSE:
                raise
            raise RuntimeError(
                f"Port 127.0.0.1:{port} is already in use. No container was changed. "
                "Select a free SD6_WEB_PORT with a new SD6_PAPERLESS_DEV_STATE; "
                "the port is never changed automatically.",
            ) from None


def write(name, content):
    with (STATE / name).open("x") as target:
        target.write(content)
    (STATE / name).chmod(0o600)


def docker(*args, show=False):
    allowed = {
        "PATH",
        "HOME",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "XDG_RUNTIME_DIR",
        "SSH_AUTH_SOCK",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
    }
    env = {k: v for k, v in os.environ.items() if k in allowed}
    env.update(
        BUILDX_GIT_INFO="false",
        BUILDX_GIT_CHECK_DIRTY="false",
        BUILDX_GIT_LABELS="false",
        BUILDX_NO_DEFAULT_ATTESTATIONS="1",
        COMPOSE_REMOVE_ORPHANS="false",
        SD6_WEB_PORT=str(web_port()),
    )
    if os.environ.get("SD6_ACL_BUILD_CONTEXT"):
        context = Path(os.environ["SD6_ACL_BUILD_CONTEXT"]).expanduser().resolve()
        if not (context / "paperless-ngx/PaperlessAcl/Dockerfile").is_file():
            raise RuntimeError(
                "SD6_ACL_BUILD_CONTEXT must contain the prepared source layout",
            )
        env["SD6_ACL_BUILD_CONTEXT"] = str(context)
    result = subprocess.run(args, env=env, capture_output=True)
    if result.returncode:
        raise RuntimeError(
            "Docker operation failed; private output suppressed. Inspect service logs locally.",
        )
    if show:
        sys.stdout.buffer.write(
            re.sub(
                rb"(?<![a-fA-F0-9])[a-fA-F0-9]{64}(?![a-fA-F0-9])",
                b"[redacted-256-bit-value]",
                result.stdout,
            ),
        )
    return result.stdout


def setup():
    if STATE.is_relative_to(REPO):
        raise RuntimeError("Keep private Docker state outside the repository")
    if STATE.exists():
        check()
        sys.stdout.write(("Existing configuration preserved: " + str(STATE)) + "\n")
        return
    if "'" in str(STATE) or "\n" in str(STATE) or "\r" in str(STATE):
        raise RuntimeError("State paths must not contain quotes or newlines")
    port = web_port()
    os.umask(0o077)
    STATE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    STATE.mkdir(mode=0o700)
    password, key, admin = (secrets.token_hex(32) for _ in range(3))
    write(
        "paperless.env",
        "\n".join(
            [
                "PAPERLESS_DBNAME=paperless",
                "PAPERLESS_DBUSER=paperless",
                "PAPERLESS_DBPASS=" + password,
                "PAPERLESS_SECRET_KEY=" + key,
                "PAPERLESS_ADMIN_USER=admin",
                "PAPERLESS_ADMIN_PASSWORD=" + admin,
                "PAPERLESS_ADMIN_MAIL=admin@localhost",
                f"PAPERLESS_URL=http://localhost:{port}",
                "PAPERLESS_ALLOWED_HOSTS=localhost,127.0.0.1",
                "PAPERLESS_OCR_LANGUAGE=eng",
                "OCR_SERVICE_MICROSERVICE=false",
                "PAPERLESS_OCR_ACL_ENABLED=false",
                "PAPERLESS_OCR_G1_ENABLED=false",
                "PAPERLESS_OCR_G5_CONNECTOR_ENABLED=false",
                "PAPERLESS_REMOTE_OCR_ENGINE=",
                "PAPERLESS_REMOTE_OCR_API_KEY=",
                "PAPERLESS_REMOTE_OCR_ENDPOINT=",
                "PAPERLESS_CORS_ALLOWED_HOSTS=http://127.0.0.1:3000,http://localhost:5173",
                f"USERMAP_UID={os.getuid()}",
                f"USERMAP_GID={os.getgid()}",
                "",
            ],
        ),
    )
    write(
        "compose.env",
        # Keep the interpolation alias for older Compose clients, which eagerly
        # evaluate nested required substitutions even when SD6_STATE is present.
        f"SD6_STATE='{STATE}'\nSD6_DEV_STATE='{STATE}'\nSD6_DB_PASSWORD='{password}'\nSD6_PAPERLESS_ENV_FILE='{STATE / 'paperless.env'}'\nSD6_WEB_PORT='{port}'\n",
    )
    write(
        "login.txt",
        f"URL: http://localhost:{port}\nUsername: admin\nPassword: " + admin + "\n",
    )
    record = {
        name: hashlib.sha256((STATE / name).read_bytes()).hexdigest()
        for name in ["paperless.env", "compose.env", "login.txt"]
    }
    write(
        "ready.json",
        json.dumps(dict(repository=str(REPO), project=PROJECT, files=record), indent=2)
        + "\n",
    )
    sys.stdout.write(("Generated private configuration: " + str(STATE)) + "\n")
    sys.stdout.write(
        "Read login.txt locally; credentials are never printed by these scripts.\n",
    )


def check(*, refresh_manifest=False):
    if not (STATE / "ready.json").is_file():
        raise RuntimeError(
            "Run setup.sh; partial state is preserved for manual inspection",
        )
    if STATE.stat().st_uid != os.getuid() or STATE.stat().st_mode & 0o077:
        raise RuntimeError(
            "Private state directory must be owned by this user and mode 0700",
        )
    migration = STATE / "project-migration.json"
    if migration.exists() and json.loads(migration.read_text()).get("phase") in {
        "pending",
        "restoring",
    }:
        raise RuntimeError(
            "Project metadata migration interrupted; use migrate-project.sh --rollback before operation",
        )
    record = json.loads((STATE / "ready.json").read_text())
    if record.get("project", "sd6-paperless-dev") != PROJECT:
        raise RuntimeError("Private state belongs to a different Compose project")
    if record["repository"] != str(REPO):
        raise RuntimeError("State belongs to another checkout")
    for name, digest in record["files"].items():
        if (
            not (STATE / name).is_file()
            or hashlib.sha256((STATE / name).read_bytes()).hexdigest() != digest
        ):
            raise RuntimeError(
                "Missing/changed generated input: "
                + name
                + "; no automatic replacement",
            )
        if (STATE / name).stat().st_mode & 0o077:
            raise RuntimeError("Private generated file must retain mode 0600: " + name)
    web_port()
    if (STATE / "integration.json").is_file():
        binding = json.loads((STATE / "integration.json").read_text())
        ocr = Path(binding["ocr_state"])
        if ocr.stat().st_uid != os.getuid() or ocr.stat().st_mode & 0o077:
            raise RuntimeError("OCR private state ownership/permissions require review")
        ocr_record = json.loads((ocr / "ready.json").read_text())
        for name, digest in ocr_record["files"].items():
            path = ocr / name
            if (
                not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != digest
            ):
                raise RuntimeError(
                    "OCR integration input missing/changed; review before reconnecting",
                )
        current = read_ocr_binding(ocr)
        if not refresh_manifest and (
            current["pin"] != binding["pin"]
            or current["provider"] != binding.get("provider", "local")
            or current["local_pin"] != binding.get("local_pin", binding["pin"])
            or current["cloud_pin"] != binding.get("cloud_pin", "")
        ):
            raise RuntimeError(
                "OCR provider/manifest binding changed; run integrate.sh before application recreation",
            )
        for name, digest in binding["files"].items():
            path = STATE / name
            if (
                not path.is_file()
                or hashlib.sha256(path.read_bytes()).hexdigest() != digest
            ):
                raise RuntimeError(
                    "Integration input missing/changed; no automatic replacement",
                )
            if path.stat().st_mode & 0o007 or (
                path.suffix == ".env" and path.stat().st_mode & 0o077
            ):
                raise RuntimeError(
                    "Private integration input permissions require review",
                )


def compose(*args):
    result = [
        "docker",
        "compose",
        "--env-file",
        str(STATE / "compose.env"),
        "-p",
        PROJECT,
        "-f",
        str(REPO / "docker/compose/docker-compose.postgres-tika.yml"),
        "-f",
        str(REPO / "docker/compose/compose.runtime.yaml"),
    ]
    if (STATE / "integration.json").exists():
        result += [
            "--env-file",
            str(STATE / "integration-compose.env"),
            "-f",
            str(REPO / "docker/compose/compose.integration.yaml"),
        ]
        try:
            search = bool(
                json.loads((STATE / "integration.json").read_text()).get("search"),
            )
        except (OSError, ValueError):
            search = False
        if search:
            result += [
                "-f",
                str(REPO / "docker/compose/compose.search.yaml"),
            ]
    if (STATE / "retained-resources.env").is_file():
        result += [
            "--env-file",
            str(STATE / "retained-resources.env"),
            "-f",
            str(REPO / "docker/compose/compose.retained-resources.yaml"),
        ]
    return result + list(args)


def claim():
    if RESOURCE_PROJECT != PROJECT:
        from project_migration import verify_resources
        from project_migration import verify_writers

        verify_resources(sys.modules[__name__], RESOURCE_PROJECT)
        verify_writers(sys.modules[__name__], RESOURCE_PROJECT, PROJECT)
    for kind in ["container", "volume", "network"]:
        listing = docker(
            "docker",
            kind,
            "ls",
            "-q",
            "--filter",
            "label=com.docker.compose.project=" + PROJECT,
        )
        if listing.strip() and not (STATE / "docker-owned").is_file():
            raise RuntimeError(
                "Existing Compose resources have no ownership marker; refusing adoption",
            )
        for identifier in listing.decode().split():
            field = ".Config.Labels" if kind == "container" else ".Labels"
            label = docker(
                "docker",
                kind,
                "inspect",
                "--format",
                "{{index " + field + ' "com.sd6.state"}}',
                identifier,
            )
            if label.decode().strip() != str(STATE):
                raise RuntimeError(
                    "Compose resource belongs to another state directory; refusing adoption",
                )
    if not (STATE / "docker-owned").exists():
        write("docker-owned", str(REPO))


def config():
    check()
    model = json.loads(docker(*compose("config", "--format", "json")))
    for name, service in model["services"].items():
        for mount in service.get("volumes", []):
            if mount["type"] == "bind" and not Path(mount["source"]).exists():
                raise RuntimeError(
                    f"Missing bind source for service {name!r}: {mount['source']!r} "
                    f"-> {mount['target']!r}; configuration withheld. "
                    "Restore the required repository resource or provision the documented "
                    "private input, then retry the same command; preserve existing private state.",
                )
    sys.stdout.write("PASS: Paperless Compose and generated inputs\n")
    return model


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=[
            "setup",
            "config",
            "build",
            "up",
            "up-integrated",
            "status",
            "logs",
            "stop",
            "paths",
            "project",
        ],
    )
    args = parser.parse_args()
    if args.action == "setup":
        setup()
        return
    if args.action == "paths":
        sys.stdout.write(str(STATE) + "\n")
        return
    if args.action == "project":
        sys.stdout.write(str(PROJECT) + "\n")
        return
    model = config()
    if args.action == "config":
        return
    claim()
    if args.action == "build":
        docker(*compose("build"), show=True)
        docker(
            *compose(
                "pull",
                "--policy",
                "missing",
                "db",
                "broker",
                "tika",
                "gotenberg",
            ),
            show=True,
        )
        sys.stdout.write("Images prepared; no stack started.\n")
    elif args.action in ["up", "up-integrated"]:
        if args.action == "up-integrated" and "acl" not in model["services"]:
            raise RuntimeError("Prepare the integration with integrate.sh first")
        if args.action == "up" and "acl" in model["services"]:
            cid = docker(*compose("ps", "-q", "webserver")).decode().strip()
            label = (
                docker(
                    "docker",
                    "inspect",
                    "--format",
                    '{{index .Config.Labels "com.sd6.mode"}}',
                    cid,
                )
                .decode()
                .strip()
                if cid
                else ""
            )
            if label != "integrated":
                raise RuntimeError(
                    "Explicit up-integrated.sh required for the first remote OCR selection",
                )
        if not docker(*compose("ps", "-q", "webserver")).strip():
            check_port_available()
        if args.action == "up-integrated":
            docker(
                *compose(
                    "up",
                    "-d",
                    "--no-recreate",
                    "--no-build",
                    "--pull",
                    "never",
                    "--wait",
                    "db",
                    "broker",
                    "tika",
                    "gotenberg",
                ),
                show=True,
            )
            docker(
                *compose(
                    "up",
                    "-d",
                    "--no-deps",
                    "--force-recreate",
                    "--no-build",
                    "--pull",
                    "never",
                    "--wait",
                    "acl",
                    "webserver",
                ),
                show=True,
            )
        else:
            docker(
                *compose(
                    "up",
                    "-d",
                    "--no-recreate",
                    "--no-build",
                    "--pull",
                    "never",
                    "--wait",
                ),
                show=True,
            )
        sys.stdout.write(
            (
                f"Paperless started: http://localhost:{web_port()}; credentials: "
                + str(STATE / "login.txt")
            )
            + "\n",
        )
    elif args.action == "status":
        docker(*compose("ps", "--all"), show=True)
        for name in model["services"]:
            cid = docker(*compose("ps", "-q", name)).decode().strip()
            if not cid:
                raise RuntimeError("Service not running: " + name)
            state = json.loads(
                docker("docker", "inspect", "--format", "{{json .State}}", cid),
            )
            if (
                not state["Running"]
                or state.get("Health", {}).get("Status", "healthy") != "healthy"
            ):
                raise RuntimeError("Service not ready: " + name)
        with urllib.request.urlopen(
            f"http://127.0.0.1:{web_port()}/",
            timeout=10,
        ) as response:
            if response.status != 200:
                raise RuntimeError("Paperless HTTP check failed")
        if "acl" in model["services"]:
            probe = "import ssl,urllib.request; urllib.request.urlopen('https://acl:8443/health/ready',context=ssl.create_default_context(cafile='/run/ocr-public/ca.pem'),timeout=8).close()"
            docker(*compose("exec", "-T", "webserver", "python3", "-c", probe))
            settings = "from django.conf import settings; from documents import ocr_general; assert settings.OCR_SERVICE_MICROSERVICE and ocr_general.multiformat_enabled(); print('Remote general-multiformat backend configured')"
            docker(
                *compose(
                    "exec",
                    "-T",
                    "webserver",
                    "s6-envdir",
                    "/run/s6/container_environment",
                    "python3",
                    "manage.py",
                    "shell",
                    "-c",
                    settings,
                ),
                show=True,
            )
            try:
                search = bool(
                    json.loads((STATE / "integration.json").read_text()).get("search"),
                )
            except (OSError, ValueError):
                search = False
            if search:
                search_settings = "from django.conf import settings; assert settings.SEARCH_ACL is not None and settings.SEARCH_PUBLICATION is not None; print('Search delegation and publication configured')"
                docker(
                    *compose(
                        "exec",
                        "-T",
                        "webserver",
                        "s6-envdir",
                        "/run/s6/container_environment",
                        "python3",
                        "manage.py",
                        "shell",
                        "-c",
                        search_settings,
                    ),
                    show=True,
                )
        sys.stdout.write(
            "PASS: service readiness and HTTP. Document processing requires separate synthetic E2E verification.\n",
        )
    elif args.action == "logs":
        docker(
            *compose(
                "logs",
                "--tail",
                "100",
                "webserver",
                *(["acl"] if "acl" in model["services"] else []),
            ),
            show=True,
        )
    elif args.action == "stop":
        docker(*compose("stop"), show=True)
        sys.stdout.write("Stopped; all persistent data retained.\n")


if __name__ == "__main__":
    try:
        if len(sys.argv) > 1 and sys.argv[1] in {"paths", "project", "--help", "-h"}:
            main()
        else:
            with locked(STATE, REPO):
                main()
    except RuntimeError as error:
        sys.stderr.write(("FAILED: " + str(error)) + "\n")
        sys.exit(1)
    except (OSError, ValueError, KeyError):
        sys.stderr.write(
            "FAILED: environment operation; private output suppressed.\n",
        )
        sys.exit(1)
