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


def example(path):
    return dict(
        line.split("=", 1)
        for line in path.read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
    )


def django_config(pin, cloud, *, cloud_pin=None):
    values = {
        k: v
        for k, v in example(dev.REPO / ".env.example").items()
        if k.startswith(("PAPERLESS_OCR_", "OCR_SERVICE_"))
    }
    values.update(
        OCR_SERVICE_MICROSERVICE="true",
        PAPERLESS_OCR_G1_ENABLED="true",
        PAPERLESS_OCR_G5_CONNECTOR_ENABLED="true",
        PAPERLESS_OCR_I8_INTAKE_ENABLED="true",
        PAPERLESS_OCR_I8_ENVIRONMENT="sd6-local",
        PAPERLESS_OCR_SERVICE_PROFILE="general-multiformat",
        PAPERLESS_OCR_G5_SECRET_FILE="/run/sd6-connector/oauth-secret",
        PAPERLESS_OCR_I7_MAXIMUM_TEXT_BYTES="2097152",
        PAPERLESS_OCR_I7_MAXIMUM_PDF_BYTES="20971520",
        PAPERLESS_OCR_I7_MAXIMUM_RESPONSE_BYTES="33554432",
        USERMAP_UID="1654",
        USERMAP_GID="1654",
        PAPERLESS_OCR_SERVICE_CLOUD_POLICY_DIGEST=(
            cloud_pin if cloud_pin is not None else pin if cloud else ""
        ),
    )
    if cloud:
        values.update(
            PAPERLESS_OCR_CLEAN="none",
            PAPERLESS_OCR_DESKEW="false",
            PAPERLESS_OCR_ROTATE_PAGES="false",
            PAPERLESS_OCR_COLOR_CONVERSION_STRATEGY="RGB",
        )
    return values


def acl_config(connector, pin, cloud, cloud_pins=None):
    values = example(dev.REPO / "PaperlessAcl/.env.example")
    values.update(
        ASPNETCORE_ENVIRONMENT="Production",
        Acl__G5__Enabled="true",
        Acl__G5__Intake__Enabled="true",
        Acl__G5__Reprocess__Enabled="true",
        Acl__G5__Runtime__CatalogRoot="/app/canonical-contracts",
        Acl__G5__Runtime__EngineDigest="e45d77e84c09faf22fea6d79533451a375922ea1ddb3833f989ec963ecfb320e",
        Acl__G5__Runtime__RegistryDigest=connector["registry_sha256"],
    )
    for index, digest in enumerate(cloud_pins or ([pin] if cloud else [])):
        values[f"Acl__G5__Runtime__CloudPolicyDigests__{index}"] = digest
    return values


def integration_values(ocr, pin, connector, local_pin=None):
    values = dict(
        SD6_OCR_INPUT_ROOT=ocr / "inputs",
        SD6_OCR_ARTIFACT_ROOT=ocr / "artifacts",
        SD6_CONNECTOR_ENV_FILE=dev.STATE / "connector.env",
        SD6_ACL_ENV_FILE=dev.STATE / "acl.env",
        SD6_CONNECTOR_SECRET_ROOT=dev.STATE / "connector",
        SD6_MULTIFORMAT_MANIFEST_SHA256=local_pin or pin,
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
    return values


def write_config(ocr, provider, pin, connector, cloud, binding=None):
    binding = binding or dict(
        local_pin=pin,
        cloud_pin=pin if cloud else "",
        cloud_policy_digests=[pin] if cloud else [],
    )
    contents = [
        ("connector.env", django_config(pin, cloud, cloud_pin=binding["cloud_pin"])),
        ("acl.env", acl_config(connector, pin, cloud, binding["cloud_policy_digests"])),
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
    files = {
        name: hashlib.sha256((dev.STATE / name).read_bytes()).hexdigest()
        for name in [
            "connector.env",
            "acl.env",
            "integration-compose.env",
            "connector/oauth-secret",
        ]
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
            ),
            indent=2,
        )
        + "\n",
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
    if binding["cloud_pin"]:
        sys.stdout.write(
            "Cloud capability: accepted policy exported to Django and ACL; submission authorization is separate.\n",
        )
    else:
        sys.stdout.write(
            "Cloud capability: disabled; Azure UI requests will fail OCR_CLOUD_POLICY_CONFIGURATION. "
            "For optional Azure, run OCR prepare-cloud.sh (or --refresh-policy for a changed retained policy), "
            "then refresh this integration before application recreation. Local OCR remains available.\n",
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
    if (dev.STATE / "integration.json").exists():
        existing = json.loads((dev.STATE / "integration.json").read_text())
        if existing["ocr_state"] != str(ocr) or (
            existing.get("provider", "local") != provider and not args.refresh_provider
        ):
            raise RuntimeError(
                "Existing integration binding differs; no automatic credential or engine replacement",
            )
        write_config(ocr, provider, pin, connector, cloud, binding)
        dev.config()
        report_capability(binding)
        sys.stdout.write(
            "Existing integration refreshed from repository templates; no service changed\n",
        )
        return
    os.umask(0o077)
    private.mkdir(mode=0o700)
    (private / "oauth-secret").write_text(connector["django_client_secret"])
    (private / "oauth-secret").chmod(0o600)
    subprocess.run(
        ["setfacl", "-m", "u:1654:rx", str(private)],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["setfacl", "-m", "u:1654:r", str(private / "oauth-secret")],
        check=True,
        capture_output=True,
    )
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
