import hashlib
import importlib.util
import json
import re
import sys
from pathlib import Path


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def read_binding(repository, state):
    ocr_repository = Path(json.loads((state / "ready.json").read_text())["repository"])
    scripts = ocr_repository / "scripts/docker"
    ocr = load("sd6_ocr_configuration", scripts / "deployment.py")
    ocr.STATE = state
    cloud = load("sd6_cloud_configuration", scripts / "cloud_onboarding.py")
    provider = ocr.selected_provider()
    local_manifest = state / "build/multiformat-manifest.json"
    local_pin = ocr.example(state / "build/deployment-pins.env").get(
        "SD6_MULTIFORMAT_MANIFEST_SHA256",
        "",
    )
    if (
        local_manifest.is_symlink()
        or not local_manifest.is_file()
        or not re.fullmatch("[a-f0-9]{64}", local_pin)
        or hashlib.sha256(local_manifest.read_bytes()).hexdigest() != local_pin
    ):
        raise RuntimeError(
            "Measured local OCR manifest/pin mismatch; run build.sh before integration",
        )
    policy = (
        cloud.accepted_policy(ocr, required=False)
        if ocr.cloud_recovery_enabled()
        else None
    )
    cloud_pin = (
        hashlib.sha256((policy / "cloud-manifest.json").read_bytes()).hexdigest()
        if policy
        else ""
    )
    if provider == "azure-document-intelligence" and not cloud_pin:
        raise RuntimeError("Azure selection requires an accepted measured policy")
    historical = {cloud_pin} if cloud_pin else set()
    policies = state / "build/cloud-policies"
    if policies.exists():
        cloud.validate_private(ocr, policies, directory=True)
        for directory in policies.iterdir():
            cloud.validate_private(ocr, directory, directory=True)
            manifest = directory / "cloud-manifest.json"
            cloud.validate_private(ocr, manifest, transport="r--")
            content = manifest.read_bytes()
            cloud.validate_manifest(content)
            digest = hashlib.sha256(content).hexdigest()
            if not directory.name.startswith(digest + "-"):
                raise RuntimeError(
                    "Historical cloud policy directory binding is invalid",
                )
            historical.add(digest)
    return dict(
        provider=provider,
        pin=cloud_pin if provider == "azure-document-intelligence" else local_pin,
        local_pin=local_pin,
        cloud_pin=cloud_pin,
        cloud_policy_digests=sorted(historical),
    )
