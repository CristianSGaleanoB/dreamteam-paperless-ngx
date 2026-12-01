"""Source-only Docker contract provisioning and non-destructive integration retry."""

import importlib.util
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urldefrag

REPO = Path(__file__).resolve().parents[3]
CATALOG = REPO / "contracts/ocr"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    with patch.object(sys, "path", [str(path.parent), *sys.path]):
        spec.loader.exec_module(module)
    return module


class ContractDeploymentTests(unittest.TestCase):
    def test_catalog_dependency_closure_and_vendored_identity(self):
        schemas = {
            json.loads(p.read_text())["$id"]: json.loads(p.read_text())
            for p in CATALOG.glob("*.schema.json")
        }
        self.assertEqual(len(schemas), 11)
        self.assertEqual(len(list((CATALOG / "profiles").glob("*.json"))), 6)
        self.assertEqual(len(list((CATALOG / "vectors").glob("*.json"))), 8)

        def references(value, root):
            if isinstance(value, dict):
                if "$ref" in value:
                    identifier, pointer = urldefrag(value["$ref"])
                    target = schemas[identifier] if identifier else root
                    for part in pointer.lstrip("/").split("/") if pointer else []:
                        target = target[part.replace("~1", "/").replace("~0", "~")]
                for child in value.values():
                    references(child, root)
            elif isinstance(value, list):
                for child in value:
                    references(child, root)

        for schema in schemas.values():
            references(schema, schema)
        vendor = REPO.parent / "ocr-service/contracts/catalog"
        if vendor.is_dir():
            paths = {p.relative_to(CATALOG) for p in CATALOG.rglob("*.json")}
            self.assertEqual(
                paths,
                {p.relative_to(vendor) for p in vendor.rglob("*.json")},
            )
            for relative in paths:
                self.assertEqual(
                    (CATALOG / relative).read_bytes(),
                    (vendor / relative).read_bytes(),
                )

    def fixture(self, root):
        clone = root / "paperless-ngx"
        for relative in ["scripts/docker", "docker/compose"]:
            shutil.copytree(
                REPO / relative,
                clone / relative,
                ignore=shutil.ignore_patterns("__pycache__"),
            )
        for relative in [".env.example", "PaperlessAcl/.env.example"]:
            target = clone / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(REPO / relative, target)
        state = root / "private"
        with patch.dict(
            os.environ,
            {"SD6_PAPERLESS_STATE": str(state), "SD6_WEB_PORT": "18991"},
        ):
            integration = load(
                clone / "scripts/docker/integrate.py",
                "contract_integration",
            )
        with patch.object(sys, "stdout", io.StringIO()):
            integration.dev.setup()
        return clone, state, integration

    def test_missing_bind_diagnostic_is_actionable_and_does_not_dump_environment(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, _, integration = self.fixture(root)
            dev = integration.dev
            model = {
                "services": {
                    "webserver": {
                        "environment": {"PASSWORD": "synthetic-do-not-print"},
                        "volumes": [
                            {
                                "type": "bind",
                                "source": str(root / "absent"),
                                "target": "/opt/ocr-contracts",
                            },
                        ],
                    },
                },
            }
            with patch.object(dev, "docker", return_value=json.dumps(model).encode()):
                with self.assertRaises(RuntimeError) as error:
                    dev.config()
            message = str(error.exception)
            for expected in [
                "webserver",
                str(root / "absent"),
                "/opt/ocr-contracts",
                "retry",
            ]:
                self.assertIn(expected, message)
            self.assertNotIn("synthetic-do-not-print", message)
            self.assertFalse((root / "absent").exists())

    def test_integrated_uid_has_one_source_and_reaches_the_image_build(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, _, integration = self.fixture(root)
            uid = str(integration.PAPERLESS_UID)
            pin = "a" * 64
            runtime = integration.django_config(pin, cloud=False)
            self.assertEqual(
                (runtime["USERMAP_UID"], runtime["USERMAP_GID"]),
                (uid, uid),
            )
            values = integration.integration_values(root / "ocr", pin, {})
            self.assertEqual(
                (str(values["SD6_PAPERLESS_UID"]), str(values["SD6_PAPERLESS_GID"])),
                (uid, uid),
            )

            def build_args():
                with patch.object(sys, "stdout", io.StringIO()):
                    model = integration.dev.config()
                return model["services"]["webserver"]["build"]["args"]

            # Standalone builds keep the upstream ids; integrated ones bake the
            # runtime id so startup never has to re-own the home tree.
            standalone = build_args()
            self.assertEqual(
                (standalone["PAPERLESS_UID"], standalone["PAPERLESS_GID"]),
                ("1000", "1000"),
            )
            # Compose interpolation only sees saved env files (docker() drops the
            # process environment); feed it the same values integration-compose.env
            # carries, without touching the integrity-checked generated inputs.
            extra = root / "integration-compose.env"
            extra.write_text("".join(f"{k}='{v}'\n" for k, v in values.items()))
            dev = integration.dev
            real_compose = dev.compose

            def compose_with_ids(*args):
                command = real_compose(*args)
                return [*command[:2], "--env-file", str(extra), *command[2:]]

            with patch.object(dev, "compose", compose_with_ids):
                integrated = build_args()
            self.assertEqual(
                (integrated["PAPERLESS_UID"], integrated["PAPERLESS_GID"]),
                (uid, uid),
            )

    def test_failed_integration_retry_preserves_private_state_without_specs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clone, state, integration = self.fixture(root)
            dev = integration.dev
            ocr = root / "ocr-private"
            ocr.mkdir(mode=0o700)
            for relative in ["inputs/acl", "inputs/public", "artifacts"]:
                (ocr / relative).mkdir(parents=True)
            ocr_repo = root / "ocr-service"
            trust = ocr_repo / "src/OcrService.Infrastructure/Trust/EventTrust.cs"
            trust.parent.mkdir(parents=True)
            trust.write_text("// Source presence fixture; no application build.\n")
            (ocr / "connector.json").write_text(
                json.dumps(
                    {
                        "state": str(ocr),
                        "registry_sha256": "a" * 64,
                        "django_client_secret": "synthetic-retained-credential",
                        "project": "test-ocr",
                    },
                ),
            )
            (ocr / "ready.json").write_text(
                json.dumps({"repository": str(ocr_repo), "files": {}}),
            )
            binding = dict(
                provider="local",
                pin="b" * 64,
                local_pin="b" * 64,
                cloud_pin="",
                cloud_policy_digests=[],
            )
            # Standalone validation must not require either repository's catalog.
            with patch.object(sys, "stdout", io.StringIO()):
                self.assertNotIn("acl", dev.config()["services"])
            with (
                patch.object(dev, "read_ocr_binding", return_value=binding),
                patch.object(sys, "argv", ["integrate.py", "--ocr-state", str(ocr)]),
                patch.object(sys, "stdout", io.StringIO()),
            ):
                # Only POSIX ACL application is stubbed; Compose and validation are real.
                real_run = integration.subprocess.run

                def run(args, **kwargs):
                    if args[0] == "setfacl":
                        return None
                    return real_run(args, **kwargs)

                with patch.object(integration.subprocess, "run", side_effect=run):
                    with self.assertRaisesRegex(RuntimeError, "Missing bind source"):
                        integration.main()
                before = {
                    p.relative_to(state): p.read_bytes()
                    for p in state.rglob("*")
                    if p.is_file()
                }
                self.assertIn(Path("connector/oauth-secret"), before)
                shutil.copytree(CATALOG, clone / "contracts/ocr")
                integration.main()
                model = dev.config()
                after = {
                    p.relative_to(state): p.read_bytes()
                    for p in state.rglob("*")
                    if p.is_file()
                }
                self.assertEqual(before, after)
                self.assertFalse((clone / "specs").exists())
                mount = next(
                    m
                    for m in model["services"]["webserver"]["volumes"]
                    if m["target"] == "/opt/ocr-contracts"
                )
                self.assertEqual(Path(mount["source"]), clone / "contracts/ocr")
                self.assertTrue(mount["read_only"])
                self.assertFalse(mount.get("bind", {}).get("create_host_path", False))
                # Integrity validation must still reject edits before refresh.
                secret = state / "connector/oauth-secret"
                secret.write_text("synthetic-tampered")
                with self.assertRaisesRegex(
                    RuntimeError,
                    "Integration input missing/changed",
                ):
                    integration.main()


if __name__ == "__main__":
    unittest.main()
