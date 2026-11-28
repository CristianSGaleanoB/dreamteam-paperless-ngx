import json
from unittest.mock import patch
from urllib.error import URLError
from uuid import uuid4

from django.contrib.auth.models import User
from django.test import SimpleTestCase
from django.test import override_settings
from rest_framework.test import APITestCase

from documents.ocr_azure_configuration import accepted_policy
from documents.ocr_coordination import CoordinationConflict
from documents.tests.utils import DirectoriesMixin
from paperless.models import ApplicationConfiguration


@override_settings(OCR_SERVICE_MICROSERVICE=True)
class AzureConfigurationApiTests(DirectoriesMixin, APITestCase):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_superuser(username="azure_test_admin")
        self.client.force_authenticate(user=self.admin)
        self.config, _ = ApplicationConfiguration.objects.get_or_create()
        self.endpoint = f"/api/config/{self.config.pk}/"
        self.status = {
            "revision": 1,
            "configured": True,
            "authorized": False,
            "policy_digest": "a" * 64,
            "endpoint": "https://synthetic.cognitiveservices.azure.com/",
            "policy_digests": ["a" * 64],
        }
        self.env = patch.dict(
            "os.environ",
            {"PAPERLESS_OCR_AZURE_ADMINISTRATION_ENABLED": "true"},
        )
        self.env.start()
        self.addCleanup(self.env.stop)
        self.call = patch(
            "documents.ocr_azure_configuration.call_configuration",
            return_value=self.status,
        ).start()
        self.addCleanup(patch.stopall)

    def payload(self, **changes):
        return {
            "remote_ocr_engine": "azureai",
            "remote_ocr_endpoint": self.status["endpoint"],
            "remote_ocr_api_key": "synthetic-key-never-real",
            "remote_ocr_configuration_revision": 0,
            "remote_ocr_configuration_operation": str(uuid4()),
            "remote_ocr_cloud_authorized": False,
            **changes,
        }

    def test_first_save_persists_only_metadata_and_never_returns_key(self):
        response = self.client.patch(self.endpoint, self.payload(), format="json")
        self.assertEqual(200, response.status_code, response.data)
        self.config.refresh_from_db()
        self.assertIsNone(self.config.remote_ocr_api_key)
        self.assertEqual(1, self.config.remote_ocr_service_configuration["revision"])
        self.assertEqual("********", response.data["remote_ocr_api_key"])
        self.assertNotIn("synthetic-key-never-real", json.dumps(response.data))
        payload = self.call.call_args_list[0].args[0]
        self.assertEqual("synthetic-key-never-real", payload["api_key"])
        self.assertFalse(payload["authorized"])

    def test_masked_key_preservation_and_mode_changes_do_not_replace_credentials(self):
        self.client.patch(self.endpoint, self.payload(), format="json")
        self.call.reset_mock()
        self.status["revision"] = 2
        response = self.client.patch(
            self.endpoint,
            self.payload(
                remote_ocr_api_key="********",
                remote_ocr_mode="always",
                remote_ocr_configuration_revision=1,
            ),
            format="json",
        )
        self.assertEqual(200, response.status_code, response.data)
        self.assertNotIn("api_key", self.call.call_args_list[0].args[0])

    def test_uncertain_save_preserves_database_and_same_operation_can_be_retried(self):
        payload = self.payload()
        self.call.side_effect = URLError("synthetic unavailable")
        response = self.client.patch(self.endpoint, payload, format="json")
        self.assertEqual(400, response.status_code)
        self.config.refresh_from_db()
        self.assertEqual({}, self.config.remote_ocr_service_configuration)
        self.call.side_effect = None
        response = self.client.patch(self.endpoint, payload, format="json")
        self.assertEqual(200, response.status_code, response.data)
        self.assertEqual(
            self.call.call_args_list[0].args[0],
            self.call.call_args_list[1].args[0],
        )

    def test_explicit_authorization_choice_is_required(self):
        payload = self.payload()
        del payload["remote_ocr_cloud_authorized"]
        response = self.client.patch(self.endpoint, payload, format="json")
        self.assertEqual(400, response.status_code)
        self.call.assert_not_called()

    def test_non_administrator_cannot_forward_credentials(self):
        user = User.objects.create_user(username="azure_test_user")
        self.client.force_authenticate(user=user)
        response = self.client.patch(self.endpoint, self.payload(), format="json")
        self.assertEqual(403, response.status_code)
        self.call.assert_not_called()

    def test_cloud_policy_requires_both_authorization_and_synchronization(self):
        self.config.remote_ocr_service_configuration = self.status.copy()
        self.config.save()
        with self.assertRaises(CoordinationConflict):
            accepted_policy()
        self.status["authorized"] = True
        self.config.remote_ocr_service_configuration = self.status.copy()
        self.config.save()
        self.assertEqual("a" * 64, accepted_policy())
        self.status["revision"] = 2
        with self.assertRaises(CoordinationConflict):
            accepted_policy()

    @override_settings(REMOTE_OCR_ENGINE="azureai", REMOTE_OCR_MODE="always")
    def test_local_selection_revokes_cloud_without_deleting_saved_credentials(self):
        self.client.patch(self.endpoint, self.payload(), format="json")
        self.status["revision"] = 2
        response = self.client.patch(
            self.endpoint,
            self.payload(
                remote_ocr_engine="",
                remote_ocr_api_key="********",
                remote_ocr_configuration_revision=1,
            ),
            format="json",
        )
        self.assertEqual(200, response.status_code, response.data)
        payload = self.call.call_args_list[-2].args[0]
        self.assertEqual("", payload["endpoint"])
        self.assertFalse(payload["authorized"])
        self.assertNotIn("api_key", payload)
        from documents.ocr_general import effective_cloud_engine
        from paperless.config import RemoteOCRConfig

        self.assertEqual("azureai", RemoteOCRConfig().remote_ocr_engine)
        self.assertIsNone(effective_cloud_engine())


class AzureConfigurationTransportTests(SimpleTestCase):
    def test_configuration_and_policy_calls_use_distinct_scopes_and_correlated_https(
        self,
    ):
        from io import BytesIO
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        from urllib.parse import parse_qs

        from documents.ocr_event_connector import OcrConnectorHttpClient

        for policy, scope in [(False, "ocr.config.manage"), (True, "ocr.dispatch")]:
            with (
                self.subTest(policy=policy),
                TemporaryDirectory(prefix="azure-admin-transport-") as root,
            ):
                secret = Path(root) / "synthetic-secret"
                secret.write_text("synthetic-machine-secret")
                client = OcrConnectorHttpClient.__new__(OcrConnectorHttpClient)
                client.secret_file = secret
                client.authority = "https://keycloak.test/realms/ocr-svc6"
                client.timeout = 1
                client.maximum_response_bytes = 65536
                client.opener = Mock()
                client.opener.open.side_effect = [
                    BytesIO(b'{"access_token":"synthetic-bearer"}'),
                    BytesIO(b'{"revision":1}'),
                ]
                endpoint = "https://acl.test/api/ocr/configuration" + (
                    "/policy" if policy else ""
                )
                payload = None if policy else {"api_key": "synthetic-azure-key"}
                self.assertEqual(
                    {"revision": 1},
                    client.configuration_call(endpoint, payload, policy=policy),
                )
                token_request = client.opener.open.call_args_list[0].args[0]
                forward = client.opener.open.call_args_list[1].args[0]
                self.assertEqual(
                    [scope],
                    parse_qs(token_request.data.decode())["scope"],
                )
                self.assertEqual(
                    "Bearer synthetic-bearer",
                    forward.get_header("Authorization"),
                )
                self.assertEqual(
                    token_request.get_header("X-correlation-id"),
                    forward.get_header("X-correlation-id"),
                )
                self.assertEqual(endpoint, forward.full_url)
                self.assertEqual("GET" if policy else "PUT", forward.method)
                if payload:
                    self.assertEqual(payload, json.loads(forward.data))
