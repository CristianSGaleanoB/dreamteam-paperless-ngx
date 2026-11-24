"""Safety/reporting regressions for the isolated laboratory harness, not service contracts."""

import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

directory = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location(
    "lab_contract_runner",
    directory / "run.py",
)
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
spec = importlib.util.spec_from_file_location(
    "lab_http_runner",
    directory.parent / "e2e/ocr_http.py",
)
http = importlib.util.module_from_spec(spec)
spec.loader.exec_module(http)
spec = importlib.util.spec_from_file_location(
    "lab_runtime_evidence",
    directory.parent / "e2e/runtime_evidence.py",
)
with patch.dict(sys.modules, {"ocr_http": http}):
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)


class ReportingSafetyTests(unittest.TestCase):
    def report(self, xml, kind):
        with tempfile.TemporaryDirectory() as folder:
            report = Path(folder) / "result.xml"
            report.write_text(xml)
            return runner.counts(report, kind)

    def test_trx_preserves_failed_and_skipped_counts(self):
        value = self.report(
            '<TestRun xmlns="urn:test"><ResultSummary><Counters total="7" passed="4" failed="1"/></ResultSummary></TestRun>',
            "trx",
        )
        self.assertEqual(value, dict(passed=4, failed=1, skipped=2, discovered=7))

    def test_junit_setup_errors_are_failures(self):
        value = self.report(
            "<testsuites><testsuite><testcase/><testcase><error/></testcase><testcase><skipped/></testcase></testsuite></testsuites>",
            "junit",
        )
        self.assertEqual(value, dict(passed=1, failed=1, skipped=1, discovered=3))

    def test_empty_discovery_has_no_passes(self):
        self.assertEqual(self.report("<testsuites/>", "junit")["discovered"], 0)

    def test_redirects_are_not_followed_with_credentials(self):
        self.assertIsNone(
            http.NoRedirect().redirect_request(
                None,
                None,
                302,
                "",
                {},
                "https://other.invalid/",
            ),
        )

    def test_http_credentials_never_allow_untrusted_plaintext_origins(self):
        with self.assertRaises(ValueError):
            http.HttpClient("http://other.invalid", {"token": "synthetic"}, [])

    def test_credentials_in_origin_are_rejected(self):
        with self.assertRaises(ValueError):
            http.HttpClient(
                "https://synthetic:synthetic@other.invalid",
                {"token": "synthetic"},
                [],
            )

    def test_upload_without_disposable_authorization_is_skipped_offline(self):
        with tempfile.TemporaryDirectory() as folder:
            result = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(directory.parent / "e2e/ocr_http.py"),
                    "--output",
                    folder,
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 0)
            report = json.loads((Path(folder) / "ocr-http.json").read_text())
            self.assertEqual(
                [row["result"] for row in report["records"]],
                ["skipped", "skipped"],
            )
            self.assertEqual(report["http"], [])

    def test_service_observation_uses_peer_mapped_identity_and_read_only_sql(self):
        evidence = {
            "found": True,
            "request_id": "e8a3b499-db3a-4a4a-aeb9-28cc47839c80",
            "generation": 1,
            "receipts": [],
        }

        def database(command, **kwargs):
            self.assertEqual(command[command.index("--user") + 1], "postgres")
            self.assertIn("default_transaction_read_only=on", command[-1])
            self.assertIn("ON_ERROR_STOP=1", command[-1])
            self.assertTrue(kwargs["input"].startswith("SELECT "))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with (
            patch.object(runtime, "observe", return_value=evidence),
            patch.object(runtime.subprocess, "run", side_effect=database),
        ):
            self.assertIsNone(
                runtime.collect("bcd65740-77f3-40b5-a8ee-86908c6081c8")["service"],
            )

    def test_service_query_failure_is_not_treated_as_absent_job(self):
        evidence = {
            "found": True,
            "request_id": "e8a3b499-db3a-4a4a-aeb9-28cc47839c80",
            "generation": 1,
        }
        with (
            patch.object(runtime, "observe", return_value=evidence),
            patch.object(
                runtime.subprocess,
                "run",
                return_value=SimpleNamespace(returncode=2),
            ),
        ):
            with self.assertRaisesRegex(
                RuntimeError,
                "^SERVICE_LOCAL_METADATA_UNAVAILABLE$",
            ):
                runtime.collect("bcd65740-77f3-40b5-a8ee-86908c6081c8")

    def run_existing_task_verification(
        self,
        *,
        original_matches=True,
        collector_error=None,
    ):
        content = b"synthetic retained fixture"
        evidence = {
            "found": True,
            "state": "applied",
            "mutation_state": "complete",
            "canonical_id": 594,
            "service": {
                "state": "completed",
                "published_at": "recorded",
                "outcome_event_id": "outcome",
            },
            "broker": {"pending_test_deliveries": 0},
            "receipts": [{"disposition": "received", "event_id": "outcome"}],
        }
        collector = Mock(return_value=evidence, side_effect=collector_error)
        client = Mock()

        def request(path, **kwargs):
            self.assertFalse(kwargs, "Verification must never submit a request body")
            if path == "/api/ui_settings/":
                return 200, b"{}"
            if path == "/api/documents/594/":
                return 200, b'{"content":"SD6 LAB EIGHT 12345"}'
            if path == "/api/documents/594/download/?original=true":
                return 200, content if original_matches else b"changed original"
            self.fail("Unexpected HTTP path: " + path)

        client.request.side_effect = request
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "fixture.pdf").write_bytes(content)
            (root / "auth.json").write_text('{"token":"synthetic"}')
            argv = [
                "ocr_http.py",
                "--scenario",
                "positive",
                "--verify-task-id",
                "bcd65740-77f3-40b5-a8ee-86908c6081c8",
                "--fixture",
                str(root / "fixture.pdf"),
                "--credentials-file",
                str(root / "auth.json"),
                "--output",
                str(root / "output"),
                "--execute",
                "--confirm-disposable-environment",
            ]
            with (
                patch.object(sys, "argv", argv),
                patch.object(http, "HttpClient", return_value=client),
                patch.object(http, "wait_task", return_value={"status": "success"}),
                patch.dict(
                    sys.modules,
                    {"runtime_evidence": SimpleNamespace(collect=collector)},
                ),
                redirect_stdout(io.StringIO()),
            ):
                code = http.main()
            record = json.loads((root / "output/ocr-http.json").read_text())["records"][
                0
            ]
        return code, record

    def test_existing_task_verification_never_uploads_or_claims_new_e2e_latency(self):
        code, record = self.run_existing_task_verification()
        self.assertEqual((code, record["result"]), (0, "passed"))
        self.assertIn("verification_seconds", record)
        self.assertNotIn("total_e2e_seconds", record)
        self.assertNotIn("http_admission_seconds", record)

    def test_existing_task_verification_still_rejects_changed_original(self):
        code, record = self.run_existing_task_verification(original_matches=False)
        self.assertEqual(
            (code, record["result"], record["safe_code"]),
            (1, "failed", "ORIGINAL_INTEGRITY"),
        )

    def test_collector_error_is_preserved_as_safe_code(self):
        code, record = self.run_existing_task_verification(
            collector_error=RuntimeError("BROKER_METADATA_UNAVAILABLE"),
        )
        self.assertEqual(
            (code, record["result"], record["safe_code"]),
            (1, "failed", "BROKER_METADATA_UNAVAILABLE"),
        )

    def run_negative_scenario(
        self,
        task_response,
        *,
        verify_existing=False,
        fixture_matches=True,
    ):
        content = b"%PDF" + b"x" * 60
        evidence = {
            "found": True,
            "state": "quarantined",
            "canonical_id": None,
            "receipts": [],
            "service": None,
            "send_count": 1,
            "hold_reason": "PUBLICATION_REJECTED",
            "input_sha256": hashlib.sha256(
                content if fixture_matches else b"other input",
            ).hexdigest(),
        }
        client = Mock()
        client.request.side_effect = (
            [(200, b"{}")]
            if verify_existing
            else [(200, b"{}"), (200, b'"bcd65740-77f3-40b5-a8ee-86908c6081c8"')]
        )
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "truncated.pdf").write_bytes(content)
            (root / "auth.json").write_text('{"token":"synthetic"}')
            argv = [
                "ocr_http.py",
                "--scenario",
                "negative",
                "--negative-fixture",
                str(root / "truncated.pdf"),
                "--credentials-file",
                str(root / "auth.json"),
                "--output",
                str(root / "output"),
                "--execute",
                "--confirm-disposable-environment",
            ]
            if verify_existing:
                argv.extend(
                    ["--verify-task-id", "df2fb788-3432-48dc-afa0-7e8cd4c7ae5e"],
                )
            with (
                patch.object(sys, "argv", argv),
                patch.object(http, "HttpClient", return_value=client),
                patch.object(http, "wait_task", return_value=task_response),
                patch.dict(
                    sys.modules,
                    {
                        "runtime_evidence": SimpleNamespace(
                            collect=Mock(return_value=evidence),
                        ),
                    },
                ),
                redirect_stdout(io.StringIO()),
            ):
                code = http.main()
            records = json.loads((root / "output/ocr-http.json").read_text())["records"]
        return code, records, client

    def test_negative_selection_submits_only_one_malformed_fixture(self):
        code, records, client = self.run_negative_scenario(
            {"status": "failure", "result": "OCR_PUBLICATION_REJECTED:INPUT_CONTENT"},
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            [record["test"] for record in records],
            ["ocr-http-truncated-pdf"],
        )
        self.assertEqual(
            [call.args[0] for call in client.request.call_args_list],
            ["/api/ui_settings/", "/api/documents/post_document/"],
        )

    def test_negative_v10_uses_structured_error_message(self):
        code, records, _ = self.run_negative_scenario(
            {
                "status": "failure",
                "result_data": {
                    "error_message": "OCR_PUBLICATION_REJECTED:INPUT_CONTENT",
                },
            },
        )
        self.assertEqual(
            (code, records[0]["result"], records[0]["safe_code"]),
            (0, "passed", "OCR_PUBLICATION_REJECTED:INPUT_CONTENT"),
        )
        self.assertEqual(records[0]["diagnostic_source"], "result_data.error_message")

    def test_negative_verification_never_uploads(self):
        code, records, client = self.run_negative_scenario(
            {
                "status": "failure",
                "result_data": {
                    "error_message": "OCR_PUBLICATION_REJECTED:INPUT_CONTENT",
                },
            },
            verify_existing=True,
        )
        self.assertEqual((code, records[0]["result"]), (0, "passed"))
        self.assertEqual(
            [call.args[0] for call in client.request.call_args_list],
            ["/api/ui_settings/"],
        )
        self.assertIn("verification_seconds", records[0])
        self.assertNotIn("total_e2e_seconds", records[0])
        self.assertNotIn("http_admission_seconds", records[0])

    def test_negative_missing_or_different_diagnostic_still_fails(self):
        for details in (
            None,
            {},
            {"error_message": "OCR_PUBLICATION_REJECTED:OTHER_CODE"},
        ):
            with self.subTest(details=details):
                code, records, _ = self.run_negative_scenario(
                    {"status": "failure", "result_data": details},
                )
                self.assertEqual(
                    (code, records[0]["safe_code"]),
                    (1, "EXPECTED_INPUT_CONTENT_DIAGNOSTIC"),
                )

    def test_negative_diagnostic_in_traceback_or_obsolete_field_is_insufficient(self):
        code, records, _ = self.run_negative_scenario(
            {
                "status": "failure",
                "result": "OCR_PUBLICATION_REJECTED:INPUT_CONTENT",
                "result_data": {
                    "error_message": "different failure",
                    "traceback": "OCR_PUBLICATION_REJECTED:INPUT_CONTENT",
                },
            },
        )
        self.assertEqual(
            (code, records[0]["safe_code"]),
            (1, "EXPECTED_INPUT_CONTENT_DIAGNOSTIC"),
        )

    def test_negative_verification_rejects_different_fixture(self):
        code, records, _ = self.run_negative_scenario(
            {
                "status": "failure",
                "result_data": {
                    "error_message": "OCR_PUBLICATION_REJECTED:INPUT_CONTENT",
                },
            },
            verify_existing=True,
            fixture_matches=False,
        )
        self.assertEqual((code, records[0]["safe_code"]), (1, "INPUT_FIXTURE_BINDING"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
