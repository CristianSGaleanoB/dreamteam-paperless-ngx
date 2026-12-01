#!/usr/bin/env python3
"""Prepare the optional G5/I8 connection; never starts or recreates a container."""

import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location(
    "paperless_dev",
    Path(__file__).with_name("deployment.py"),
)
dev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dev)

# The one uid/gid the integrated Paperless webserver runs as. The ACL and OCR
# shared-state ACLs grant it access, and the image is built with it
# (SD6_PAPERLESS_UID/GID -> Dockerfile PAPERLESS_UID/GID) so container startup
# does not have to re-own the whole home tree to this id.
PAPERLESS_UID = 1654


def example(path):
    return dict(
        line.split("=", 1)
        for line in path.read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
    )


def django_config(pin, cloud, *, cloud_pin=None, search=False):
    values = {
        k: v
        for k, v in example(dev.REPO / ".env.example").items()
        if k.startswith(("PAPERLESS_OCR_", "OCR_SERVICE_"))
    }
    values.update(
        OCR_SERVICE_MICROSERVICE="true",
        PAPERLESS_OCR_AZURE_ADMINISTRATION_ENABLED="true",
        PAPERLESS_OCR_G1_ENABLED="true",
        PAPERLESS_OCR_G5_CONNECTOR_ENABLED="true",
        PAPERLESS_OCR_I8_INTAKE_ENABLED="true",
        PAPERLESS_OCR_I8_ENVIRONMENT="sd6-local",
        PAPERLESS_OCR_SERVICE_PROFILE="general-multiformat",
        PAPERLESS_OCR_G5_SECRET_FILE="/run/sd6-connector/oauth-secret",
        PAPERLESS_OCR_I7_MAXIMUM_TEXT_BYTES="2097152",
        PAPERLESS_OCR_I7_MAXIMUM_PDF_BYTES="20971520",
        PAPERLESS_OCR_I7_MAXIMUM_RESPONSE_BYTES="33554432",
        USERMAP_UID=str(PAPERLESS_UID),
        USERMAP_GID=str(PAPERLESS_UID),
        PAPERLESS_OCR_SERVICE_CLOUD_POLICY_DIGEST=(
            cloud_pin if cloud_pin is not None else pin if cloud else ""
        ),
    )
    if search:
        values.update(
            PAPERLESS_SEARCH_ACL_ENABLED="true",
            PAPERLESS_SEARCH_ACL_URL="https://acl:8443",
            PAPERLESS_SEARCH_ACL_AUTHORITY="https://keycloak:18443/realms/ocr-svc6",
            PAPERLESS_SEARCH_ACL_SECRET_FILE="/run/sd6-connector/search-oauth-secret",
            PAPERLESS_SEARCH_ACL_CA_FILE="/run/ocr-public/ca.pem",
            PAPERLESS_SEARCH_ACL_TIMEOUT_SECONDS="15",
            PAPERLESS_SEARCH_ACL_MAXIMUM_CANDIDATES="10000",
            PAPERLESS_SEARCH_PROJECTION_ENABLED="true",
            PAPERLESS_SEARCH_PUBLISHER_ENABLED="true",
            PAPERLESS_SEARCH_PUBLISHER_HOST="search-broker",
            PAPERLESS_SEARCH_PUBLISHER_PORT="6379",
            PAPERLESS_SEARCH_PUBLISHER_TLS="true",
            PAPERLESS_SEARCH_PUBLISHER_USERNAME="search_publisher",
            PAPERLESS_SEARCH_PUBLISHER_PASSWORD_FILE="/run/sd6-connector/search-publisher-password",
            PAPERLESS_SEARCH_PUBLISHER_CA_FILE="/run/ocr-public/ca.pem",
        )
    if cloud:
        values.update(
            PAPERLESS_OCR_CLEAN="none",
            PAPERLESS_OCR_DESKEW="false",
            PAPERLESS_OCR_ROTATE_PAGES="false",
            PAPERLESS_OCR_COLOR_CONVERSION_STRATEGY="RGB",
        )
    return values


def acl_config(connector, pin, cloud, cloud_pins=None, *, search=False):
    values = example(dev.REPO / "PaperlessAcl/.env.example")
    values.update(
        ASPNETCORE_ENVIRONMENT="Production",
        Acl__G5__Enabled="true",
        Acl__AzureAdministration__Enabled="true",
        Acl__AzureAdministration__ServiceOrigin="https://ocr-service:8443",
        Acl__AzureAdministration__PolicySecretFile="/run/ocr-acl/policy-oauth-secret",
        Acl__G5__Intake__Enabled="true",
        Acl__G5__Reprocess__Enabled="true",
        Acl__G5__Runtime__CatalogRoot="/app/canonical-contracts",
        Acl__G5__Runtime__EngineDigest="e45d77e84c09faf22fea6d79533451a375922ea1ddb3833f989ec963ecfb320e",
        Acl__G5__Runtime__RegistryDigest=connector["registry_sha256"],
    )
    for index, digest in enumerate(cloud_pins or ([pin] if cloud else [])):
        values[f"Acl__G5__Runtime__CloudPolicyDigests__{index}"] = digest
    if search:
        # The ACL Search adapter only accepts the secret as a config value
        # (no *File variant exists); acl.env is 0600 generated state, and the
        # scripts never print resolved configuration. A file variant would be
        # hardening work inside PaperlessAcl, not here.
        values.update(
            Acl__Search__Enabled="true",
            Acl__Search__BaseUrl="https://search-api:8443",
            Acl__Search__RequestTimeout="00:00:30",
            Acl__Search__MaxResponseBytes="4194304",
            Acl__Search__Authentication__Enabled="true",
            Acl__Search__Authentication__TokenEndpoint="https://keycloak:18443/realms/ocr-svc6/protocol/openid-connect/token",
            Acl__Search__Authentication__ClientId="paperless-acl-search",
            Acl__Search__Authentication__ClientSecret=connector["acl_search_secret"],
            Acl__Search__Authentication__Scope="search.query",
            Acl__SearchInbound__Enabled="true",
            Acl__SearchInbound__Authority="https://keycloak:18443/realms/ocr-svc6",
            Acl__SearchInbound__Audience="paperless-search-acl",
            Acl__SearchInbound__ClientId="paperless-django-search",
            Acl__SearchInbound__DispatchScope="search.request",
            Acl__SearchInbound__ClockSkewSeconds="30",
            Acl__SearchInbound__MetadataTimeoutSeconds="10",
            Acl__SearchInbound__RefreshIntervalSeconds="60",
            Acl__SearchInbound__AutomaticRefreshIntervalSeconds="3600",
        )
    return values


SEARCH_CONNECTOR_KEYS = (
    "django_search_secret",
    "acl_search_secret",
    "search_publisher_password",
    "search_stream",
)


def search_capable(connector):
    """True when the OCR state was provisioned with unified Search (US-55)."""
    return all(connector.get(key) for key in SEARCH_CONNECTOR_KEYS)


def integration_values(ocr, pin, connector, local_pin=None):
    values = dict(
        SD6_OCR_INPUT_ROOT=ocr / "inputs",
        SD6_OCR_ARTIFACT_ROOT=ocr / "artifacts",
        SD6_CONNECTOR_ENV_FILE=dev.STATE / "connector.env",
        SD6_ACL_ENV_FILE=dev.STATE / "acl.env",
        SD6_CONNECTOR_SECRET_ROOT=dev.STATE / "connector",
        SD6_MULTIFORMAT_MANIFEST_SHA256=local_pin or pin,
        SD6_PAPERLESS_UID=PAPERLESS_UID,
        SD6_PAPERLESS_GID=PAPERLESS_UID,
    )
    project = (
        connector.get("network_project") or connector.get("project") or "sd6-ocr-dev"
    )
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]+", project):
        raise RuntimeError("Invalid selected OCR project identity")
    values.update(
        SD6_OCR_G5_NETWORK=project + "_g5",
        SD6_OCR_IAM_NETWORK=project + "_iam",
    )
    if search_capable(connector):
        values["SD6_OCR_SEARCH_NETWORK"] = project + "_search"
    return values


def write_config(ocr, provider, pin, connector, cloud, binding=None):
    binding = binding or dict(
        local_pin=pin,
        cloud_pin=pin if cloud else "",
        cloud_policy_digests=[pin] if cloud else [],
    )
    search = search_capable(connector)
    contents = [
        (
            "connector.env",
            django_config(pin, cloud, cloud_pin=binding["cloud_pin"], search=search),
        ),
        (
            "acl.env",
            acl_config(
                connector,
                pin,
                cloud,
                binding["cloud_policy_digests"],
                search=search,
            ),
        ),
        (
            "integration-compose.env",
            integration_values(ocr, pin, connector, binding["local_pin"]),
        ),
    ]
    for name, content in contents:
        if any("'" in str(v) or "\n" in str(v) for v in content.values()):
            raise RuntimeError("Configuration paths must not contain quotes/newlines")
        atomic_write(
            dev.STATE / name,
            "".join(f"{k}='{v}'\n" for k, v in content.items()),
        )
    tracked = [
        "connector.env",
        "acl.env",
        "integration-compose.env",
        "connector/oauth-secret",
    ]
    if search:
        tracked += [
            "connector/search-oauth-secret",
            "connector/search-publisher-password",
        ]
    files = {
        name: hashlib.sha256((dev.STATE / name).read_bytes()).hexdigest()
        for name in tracked
    }
    atomic_write(
        dev.STATE / "integration.json",
        json.dumps(
            dict(
                ocr_state=str(ocr),
                provider=provider,
                pin=pin,
                files=files,
                local_pin=binding["local_pin"],
                cloud_pin=binding["cloud_pin"],
                search=search,
            ),
            indent=2,
        )
        + "\n",
    )


def ensure_search_secrets(private, connector):
    for name, key in (
        ("search-oauth-secret", "django_search_secret"),
        ("search-publisher-password", "search_publisher_password"),
    ):
        path = private / name
        if path.is_file():
            continue
        path.write_text(connector[key])
        path.chmod(0o600)
        grant_paperless_access(path, "r")


def grant_paperless_access(path, permissions):
    subprocess.run(
        ["setfacl", "-m", f"u:{PAPERLESS_UID}:{permissions}", str(path)],
        check=True,
        capture_output=True,
    )


def atomic_write(path, content):
    descriptor, name = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        Path(name).replace(path)
    finally:
        Path(name).unlink(missing_ok=True)


def report_capability(binding):
    sys.stdout.write(
        "Azure configuration: use Paperless Configuration > OCR > Remote OCR; save credentials and explicitly authorize external processing. Local remains the fresh-install default.\n",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ocr-state",
        type=Path,
        required=False,
        help="Explicit generated OCR state path, obtained with OCR paths.sh",
    )
    parser.add_argument("--refresh-provider", action="store_true")
    args = parser.parse_args()
    dev.check(refresh_manifest=True)
    ocr_repository = (
        Path(os.environ.get("SD6_OCR_REPOSITORY", str(dev.REPO.parent / "ocr-service")))
        .expanduser()
        .resolve()
    )
    ocr_script = ocr_repository / "scripts/docker/deployment.py"
    if not args.ocr_state:
        command = [sys.executable, str(ocr_script), "paths"]
        args.ocr_state = Path(
            subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip(),
        )
    ocr = args.ocr_state.expanduser().resolve()
    if ocr.stat().st_uid != os.getuid() or ocr.stat().st_mode & 0o077:
        raise RuntimeError(
            "OCR private state must belong to this user and retain mode 0700",
        )
    connector = json.loads((ocr / "connector.json").read_text())
    if connector["state"] != str(ocr):
        raise RuntimeError(
            "OCR state was moved; do not reconnect persisted state implicitly",
        )
    record = json.loads((ocr / "ready.json").read_text())
    ocr_repository = Path(record["repository"])
    for relative, digest in record["files"].items():
        if hashlib.sha256((ocr / relative).read_bytes()).hexdigest() != digest:
            raise RuntimeError("OCR generated inputs changed; review before connecting")
    binding = dev.read_ocr_binding(ocr)
    provider, pin = binding["provider"], binding["pin"]
    cloud = provider == "azure-document-intelligence"
    trust_source = ocr_repository / "src/OcrService.Infrastructure/Trust/EventTrust.cs"
    if not trust_source.is_file():
        raise RuntimeError(
            "Integration-only ACL source build requires sibling ocr-service; standalone Paperless does not",
        )
    private = dev.STATE / "connector"
    search = search_capable(connector)
    if (dev.STATE / "integration.json").exists():
        existing = json.loads((dev.STATE / "integration.json").read_text())
        if existing["ocr_state"] != str(ocr) or (
            existing.get("provider", "local") != provider and not args.refresh_provider
        ):
            raise RuntimeError(
                "Existing integration binding differs; no automatic credential or engine replacement",
            )
        if search:
            ensure_search_secrets(private, connector)
        write_config(ocr, provider, pin, connector, cloud, binding)
        dev.config()
        report_capability(binding)
        if search and not existing.get("search"):
            sys.stdout.write(
                "Unified Search enabled on this integration; recreate webserver and ACL to apply it\n",
            )
        sys.stdout.write(
            "Existing integration refreshed from repository templates; no service changed\n",
        )
        return
    os.umask(0o077)
    private.mkdir(mode=0o700)
    (private / "oauth-secret").write_text(connector["django_client_secret"])
    (private / "oauth-secret").chmod(0o600)
    grant_paperless_access(private, "rx")
    grant_paperless_access(private / "oauth-secret", "r")
    if search:
        ensure_search_secrets(private, connector)
    write_config(ocr, provider, pin, connector, cloud, binding)
    dev.config()
    report_capability(binding)
    sys.stdout.write(
        "Optional G5/I8 connection prepared. No network/container/volume changed.\n",
    )
    sys.stdout.write(
        "Build the ACL with build.sh, then explicitly run up-integrated.sh to select remote OCR.\n",
    )


if __name__ == "__main__":
    try:
        from operation_lock import locked

        with locked(dev.STATE, dev.REPO):
            main()
    except RuntimeError as error:
        sys.stderr.write(("FAILED: " + str(error)) + "\n")
        sys.exit(1)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        sys.stderr.write(
            "FAILED: integration inputs incomplete; private output suppressed.\n",
        )
        sys.exit(1)
