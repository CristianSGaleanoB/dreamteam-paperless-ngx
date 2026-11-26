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
from pathlib import Path

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location(
    "paperless_dev",
    Path(__file__).with_name("dev.py"),
)
dev = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dev)


def example(path):
    return dict(
        line.split("=", 1)
        for line in path.read_text().splitlines()
        if line and not line.startswith("#") and "=" in line
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ocr-state",
        type=Path,
        required=False,
        help="Explicit generated OCR state path, obtained with OCR paths.sh",
    )
    parser.add_argument("--cloud", action="store_true")
    args = parser.parse_args()
    dev.check()
    ocr_script = dev.REPO.parent / "ocr-service/scripts/dev/dev.py"
    if not args.ocr_state:
        command = [sys.executable, str(ocr_script), "paths"]
        if args.cloud:
            command.append("--cloud")
        args.ocr_state = Path(subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip())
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
    for relative, digest in record["files"].items():
        if hashlib.sha256((ocr / relative).read_bytes()).hexdigest() != digest:
            raise RuntimeError("OCR generated inputs changed; review before connecting")
    cloud = (ocr / "azure.env").is_file()
    provider = "azure-document-intelligence" if cloud else "local"
    pins = example(ocr / ("build/cloud-pins.env" if cloud else "build/deployment-pins.env"))
    pin = pins["SD6_CLOUD_MANIFEST_SHA256" if cloud else "SD6_MULTIFORMAT_MANIFEST_SHA256"].strip("'\"")
    if not re.fullmatch("[a-f0-9]{64}", pin):
        raise RuntimeError("Build OCR first to obtain the measured engine pin")
    manifest = ocr / ("build/cloud-manifest.json" if cloud else "build/multiformat-manifest.json")
    if (
        not manifest.is_file()
        or hashlib.sha256(manifest.read_bytes()).hexdigest() != pin
    ):
        raise RuntimeError("Measured OCR manifest/pin mismatch; integration withheld")
    trust_source = (
        dev.REPO.parent
        / "ocr-service/src/OcrService.Infrastructure/Trust/EventTrust.cs"
    )
    if not trust_source.is_file():
        raise RuntimeError(
            "Integration-only ACL source build requires sibling ocr-service; standalone Paperless does not",
        )
    if (dev.STATE / "integration.json").exists():
        existing = json.loads((dev.STATE / "integration.json").read_text())
        if existing["ocr_state"] != str(ocr) or existing["pin"] != pin or existing.get("provider", "local") != provider:
            raise RuntimeError(
                "Existing integration binding differs; no automatic credential or engine replacement",
            )
        dev.config()
        if args.cloud:
            prepare_cloud_networks(ocr_script)
        sys.stdout.write("Existing integration preserved; no service changed\n")
        return
    os.umask(0o077)
    private = dev.STATE / "connector"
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
    django = {
        k: v
        for k, v in example(dev.REPO / ".env.example").items()
        if k.startswith(("PAPERLESS_OCR_", "OCR_SERVICE_"))
    }
    django.update(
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
    )
    acl = example(dev.REPO / "PaperlessAcl/.env.example")
    acl.update(
        ASPNETCORE_ENVIRONMENT="Production",
        Acl__G5__Enabled="true",
        Acl__G5__Intake__Enabled="true",
        Acl__G5__Reprocess__Enabled="true",
        Acl__G5__Runtime__CatalogRoot="/app/canonical-contracts",
        Acl__G5__Runtime__EngineDigest="e45d77e84c09faf22fea6d79533451a375922ea1ddb3833f989ec963ecfb320e",
        Acl__G5__Runtime__RegistryDigest=connector["registry_sha256"],
    )
    django["PAPERLESS_OCR_SERVICE_CLOUD_POLICY_DIGEST"] = pin if cloud else ""
    if cloud:
        acl["Acl__G5__Runtime__CloudPolicyDigests__0"] = pin
    values = dict(
        SD6_OCR_INPUT_ROOT=ocr / "inputs",
        SD6_OCR_ARTIFACT_ROOT=ocr / "artifacts",
        SD6_CONNECTOR_ENV_FILE=dev.STATE / "connector.env",
        SD6_ACL_ENV_FILE=dev.STATE / "acl.env",
        SD6_CONNECTOR_SECRET_ROOT=private,
        SD6_MULTIFORMAT_MANIFEST_SHA256="" if cloud else pin,
    )
    project = connector.get("project") or (
        "sd6-ocr-cloud-" + hashlib.sha256(str(ocr).encode()).hexdigest()[:12] if cloud else "sd6-ocr-dev")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]+", project):
        raise RuntimeError("Invalid selected OCR project identity")
    values.update(SD6_OCR_G5_NETWORK=project + "_g5", SD6_OCR_IAM_NETWORK=project + "_iam")
    if cloud:
        django.update(PAPERLESS_OCR_CLEAN="none", PAPERLESS_OCR_DESKEW="false",
            PAPERLESS_OCR_ROTATE_PAGES="false", PAPERLESS_OCR_COLOR_CONVERSION_STRATEGY="RGB")
    for name, content in [
        ("connector.env", django),
        ("acl.env", acl),
        ("integration-compose.env", values),
    ]:
        if any("'" in str(v) or "\n" in str(v) for v in content.values()):
            raise RuntimeError("Configuration paths must not contain quotes/newlines")
        dev.write(name, "".join(f"{k}='{v}'\n" for k, v in content.items()))
    files = {
        name: hashlib.sha256((dev.STATE / name).read_bytes()).hexdigest()
        for name in [
            "connector.env",
            "acl.env",
            "integration-compose.env",
            "connector/oauth-secret",
        ]
    }
    dev.write(
        "integration.json",
        json.dumps(dict(ocr_state=str(ocr), provider=provider, pin=pin, files=files), indent=2) + "\n",
    )
    dev.config()
    if args.cloud:
        prepare_cloud_networks(ocr_script)
    sys.stdout.write(
        "Optional G5/I8 connection prepared. No network/container/volume changed.\n",
    )
    sys.stdout.write(
        "Build the ACL with build.sh, then explicitly run up-integrated.sh to select remote OCR.\n",
    )


def prepare_cloud_networks(ocr_script):
    cloud_spec = importlib.util.spec_from_file_location("cloud_onboarding", ocr_script.with_name("cloud_onboarding.py"))
    cloud_tools = importlib.util.module_from_spec(cloud_spec)
    cloud_spec.loader.exec_module(cloud_tools)
    cloud_tools.ensure_networks(dev, ["default", "connector"])


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        sys.stderr.write(("FAILED: " + str(error)) + "\n")
        sys.exit(1)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        sys.stderr.write(
            "FAILED: integration inputs incomplete; private output suppressed.\n",
        )
        sys.exit(1)
