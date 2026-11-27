"""Evaluate real Django settings and routing gates in fresh, network-free processes."""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path


def main():
    with tempfile.TemporaryDirectory(prefix="lab08-toggles-") as temporary:
        root = Path(temporary)
        conf = root / "empty.conf"
        conf.touch()
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("PAPERLESS_", "OCR_SERVICE_", "DJANGO_"))
        }
        source = Path(
            os.environ.get(
                "LAB8_SOURCE",
                str(Path(__file__).resolve().parents[2] / "src"),
            ),
        )
        env["PYTHONPATH"] = os.pathsep.join([str(source), *sys.path])
        env.update(
            {
                "DJANGO_SETTINGS_MODULE": "paperless.settings",
                "PAPERLESS_CONFIGURATION_PATH": str(conf),
                "PAPERLESS_SECRET_KEY": "lab08-synthetic-only",
                "PAPERLESS_OCR_G1_ENABLED": "true",
                "PAPERLESS_OCR_G5_CONNECTOR_ENABLED": "true",
                "PAPERLESS_OCR_SERVICE_PROFILE": "general-multiformat",
                "PAPERLESS_OCR_I8_ENVIRONMENT": "lab08-disposable",
                "PAPERLESS_OCR_I7_ARTIFACT_ROOT": str(root),
                "PAPERLESS_OCR_I7_WAIT_SECONDS": "180",
                "PAPERLESS_OCR_I7_EXECUTION_DEADLINE_SECONDS": "120",
                "PAPERLESS_OCR_I7_MAXIMUM_TEXT_BYTES": "1024",
                "PAPERLESS_OCR_I7_MAXIMUM_PDF_BYTES": "1024",
                "PAPERLESS_OCR_I7_MAXIMUM_RESPONSE_BYTES": "131072",
                "PAPERLESS_OCR_I8_INTAKE_ENABLED": "false",
            },
        )
        for key in (
            "DATA_DIR",
            "MEDIA_ROOT",
            "CONSUMPTION_DIR",
            "SCRATCH_DIR",
            "LOGGING_DIR",
            "STATICDIR",
        ):
            directory = root / key.lower()
            directory.mkdir()
            env["PAPERLESS_" + key] = str(directory)
        script = """import json,os
from django.conf import settings as s
from documents.ocr_backend import admission_enabled,existing_application_enabled
before=s.OCR_SERVICE_MICROSERVICE
os.environ['OCR_SERVICE_MICROSERVICE']='false' if before else 'true'
print(json.dumps(dict(public=before,configured=s.OCR_SERVICE_MICROSERVICE_CONFIGURED,
 profile=s.OCR_SERVICE_PROFILE,g1=s.OCR_G1_ENABLED,
 reprocess=admission_enabled('OCR_I7_APPLICATION_ENABLED'),
 intake=admission_enabled('OCR_I8_INTAKE_ENABLED'),
 retained_application=existing_application_enabled(),
 same_process_unchanged=s.OCR_SERVICE_MICROSERVICE==before)))"""
        records = []
        for name, value in [
            ("capture_initial", "false"),
            ("enable", "true"),
            ("disable", "false"),
            ("restore_initial", "false"),
        ]:
            env["OCR_SERVICE_MICROSERVICE"] = value
            result = subprocess.run(
                [sys.executable, "-B", "-c", script],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode:
                raise RuntimeError("SETTINGS_PROCESS_FAILED")
            actual = json.loads(result.stdout)
            assert actual["intake"] == actual["reprocess"] == (value == "true")
            assert actual["retained_application"] and actual["same_process_unchanged"]
            records.append(
                {"stage": name, "actual": actual, "exit_code": result.returncode},
            )
        assert records[0]["actual"] == records[-1]["actual"]
        for key, value in [
            ("PAPERLESS_OCR_G1_ENABLED", "false"),
            ("PAPERLESS_OCR_G5_CONNECTOR_ENABLED", "false"),
            ("PAPERLESS_OCR_SERVICE_PROFILE", "invalid"),
        ]:
            invalid = {**env, "OCR_SERVICE_MICROSERVICE": "true", key: value}
            result = subprocess.run(
                [sys.executable, "-B", "-c", script],
                env=invalid,
                capture_output=True,
                text=True,
                timeout=30,
            )
            assert result.returncode != 0
            records.append(
                {
                    "stage": "reject_invalid_configuration",
                    "setting": key,
                    "exit_code": result.returncode,
                    "raw_error_retained": False,
                },
            )
        sys.stdout.write(
            json.dumps(
                {
                    "scope": "actual settings and backend gates; no job or network I/O",
                    "passed": len(records),
                    "failed": 0,
                    "stages": records,
                },
                indent=2,
            )
            + "\n",
        )


if __name__ == "__main__":
    main()
