"""
Frontend <-> Backend HTTP contract tests (Lab 7, Activity 1.1).

What these tests are
--------------------
They exercise the real Django/DRF stack (URL routing, authentication,
permissions, serializers, database) through HTTP requests, exactly as the
Angular client issues them (same paths, ``Accept: application/json;
version=10`` header, multipart upload). Every response body is validated
automatically against the OpenAPI schema that the backend itself publishes
(drf-spectacular) using ``jsonschema``, which is already installed as a
dependency of drf-spectacular, so no new dependency is introduced.

What is simulated
-----------------
* The Celery broker: ``consume_file.apply_async`` is patched on upload, so no
  task is queued and no OCR/consumption runs.
* The filesystem is redirected to pytest temporary directories.

Endpoints selected as critical (upload and query of documents, plus the
creation and deletion operations the frontend relies on):

* ``GET    /api/documents/``
* ``GET    /api/documents/{id}/``
* ``POST   /api/documents/post_document/``
* ``DELETE /api/documents/{id}/``
* ``POST   /api/tags/``
* ``DELETE /api/tags/{id}/``

Not every endpoint produces every status code. Observed behaviour that
differs from the usual REST convention is asserted as such (for example the
upload endpoint answers 200, not 201, and anonymous access answers 401).

Set ``LAB7_EVIDENCE_FILE`` to a path to append one JSON line per recorded
exchange (synthetic data only) for documentation purposes.
"""

import json
import os
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock

import celery.result
import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from drf_spectacular.generators import SchemaGenerator
from jsonschema import Draft202012Validator
from jsonschema import FormatChecker
from rest_framework.test import APIClient

from documents.models import Document
from documents.models import Tag

pytestmark = [pytest.mark.api, pytest.mark.django_db]

SAMPLE_PDF = Path(__file__).parent / "samples" / "simple.pdf"
ACCEPT_V10 = "application/json; version=10"

# --------------------------------------------------------------------------
# Schema helpers
# --------------------------------------------------------------------------

FORMAT_CHECKER = FormatChecker()


@FORMAT_CHECKER.checks("date-time", raises=ValueError)
def _is_date_time(value: object) -> bool:
    # jsonschema only checks "date-time" when an optional package is installed.
    # Check it explicitly so the format is always enforced.
    if not isinstance(value, str):
        return True
    datetime.fromisoformat(value)
    return True


def _to_json_schema(node: Any) -> Any:
    """Translate the OpenAPI 3.0 dialect used by drf-spectacular to JSON Schema."""
    if isinstance(node, list):
        return [_to_json_schema(item) for item in node]
    if not isinstance(node, dict):
        return node
    converted = {key: _to_json_schema(value) for key, value in node.items()}
    if converted.pop("nullable", False) is True:
        declared_type = converted.get("type")
        if isinstance(declared_type, str):
            converted["type"] = [declared_type, "null"]
        elif "enum" in converted:
            converted["enum"] = [*converted["enum"], None]
        else:
            converted = {"anyOf": [converted, {"type": "null"}]}
    return converted


@dataclass(frozen=True)
class KnownDeviation:
    """
    A documented difference between the published OpenAPI schema and the real
    response. It is tolerated only while it still occurs: if the backend or its
    schema is fixed, the test fails so that the entry gets removed.
    """

    keyword: str  # jsonschema keyword that failed: "required" or "type"
    field: str  # property name involved
    reason: str

    def matches(self, error: Any) -> bool:
        if error.validator != self.keyword:
            return False
        if self.keyword == "required":
            return f"'{self.field}' is a required property" in error.message
        # Only the null value is tolerated, never a wrong non-null type.
        return (
            bool(error.path) and error.path[-1] == self.field and error.instance is None
        )


# permissions is removed by the serializer unless ``full_perms=true`` is sent
# (OwnedObjectSerializer.__init__), but the schema lists it as required.
PERMISSIONS_NOT_ALWAYS_PRESENT = KnownDeviation(
    "required",
    "permissions",
    "Serializer drops 'permissions' unless full_perms=true; schema marks it required.",
)
# root_document is a read-only PrimaryKeyRelatedField that is null for any
# document that is not a version, but the schema does not mark it nullable.
ROOT_DOCUMENT_NOT_NULLABLE = KnownDeviation(
    "type",
    "root_document",
    "Value is null for non-version documents; schema declares a plain integer.",
)
# document_count is a read-only field filled from a queryset annotation. The
# object returned right after creation is not annotated, so the key is absent.
DOCUMENT_COUNT_ABSENT_ON_CREATE = KnownDeviation(
    "required",
    "document_count",
    "Annotation only exists on queryset reads; the 201 body omits it.",
)
DOCUMENT_DEVIATIONS = (PERMISSIONS_NOT_ALWAYS_PRESENT, ROOT_DOCUMENT_NOT_NULLABLE)


def validate_schema(
    fragment: dict[str, Any],
    instance: Any,
    components: dict,
    *,
    known: tuple[KnownDeviation, ...] = (),
) -> None:
    """Raise AssertionError listing every violation of ``fragment`` by ``instance``."""
    root = {**_to_json_schema(fragment), "components": components}
    validator = Draft202012Validator(root, format_checker=FORMAT_CHECKER)
    errors = list(validator.iter_errors(instance))
    tolerated = {deviation: 0 for deviation in known}
    unexpected = []
    for error in errors:
        match = next((d for d in known if d.matches(error)), None)
        if match is None:
            unexpected.append(error)
        else:
            tolerated[match] += 1
    unexpected.sort(key=lambda e: list(e.path))
    assert not unexpected, "Schema violations:\n" + "\n".join(
        f"  at {'/'.join(map(str, e.path)) or '<root>'}: {e.message}"
        for e in unexpected
    )
    stale = [d.field for d, hits in tolerated.items() if hits == 0]
    assert not stale, f"Known deviations no longer occur, remove them: {stale}"


ERROR_DETAIL_SCHEMA = {
    "type": "object",
    "required": ["detail"],
    "properties": {"detail": {"type": "string", "minLength": 1}},
    "additionalProperties": False,
}

FIELD_ERRORS_SCHEMA = {
    "type": "object",
    "minProperties": 1,
    "additionalProperties": {
        "type": "array",
        "minItems": 1,
        "items": {"type": "string", "minLength": 1},
    },
}


@pytest.fixture(scope="session")
def openapi(django_db_setup, django_db_blocker) -> dict[str, Any]:
    """The OpenAPI document generated from the real views and serializers."""
    with django_db_blocker.unblock():
        return SchemaGenerator().get_schema(request=None, public=True)


@pytest.fixture(scope="session")
def components(openapi: dict[str, Any]) -> dict[str, Any]:
    return _to_json_schema(openapi["components"])


def declared_response(openapi: dict, path: str, method: str, status: int) -> dict:
    """
    The response object the API documents for this operation and status.

    A KeyError means the backend does not document that status for the
    operation, which is itself a contract difference worth reporting.
    """
    return openapi["paths"][path][method]["responses"][str(status)]


def declared_json_schema(
    openapi: dict,
    path: str,
    method: str,
    status: int,
) -> dict[str, Any]:
    content = declared_response(openapi, path, method, status).get("content", {})
    return content["application/json"]["schema"]


# --------------------------------------------------------------------------
# Evidence recorder and client fixtures
# --------------------------------------------------------------------------


@pytest.fixture()
def record():
    """Append a sanitized exchange to LAB7_EVIDENCE_FILE when it is set."""
    target = os.environ.get("LAB7_EVIDENCE_FILE")

    def _record(case_id: str, response, *, request: str) -> None:
        if not target:
            return
        content_type = response.headers.get("Content-Type") or ""
        body: Any
        if "json" in content_type:
            body = response.json()
        else:
            body = response.content.decode(errors="replace")[:300]
        entry = {
            "case": case_id,
            "request": request,
            "status": response.status_code,
            "content_type": response.headers.get("Content-Type"),
            "body": body,
        }
        with Path(target).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False)[:4000] + "\n")

    return _record


@pytest.fixture()
def anonymous_client() -> APIClient:
    client = APIClient()
    client.credentials(HTTP_ACCEPT=ACCEPT_V10)
    return client


@pytest.fixture()
def consume_file_mock():
    with mock.patch("documents.tasks.consume_file.apply_async") as patched:
        patched.return_value = celery.result.AsyncResult(id=str(uuid.uuid4()))
        yield patched


@pytest.fixture()
def scratch_dir(tmp_path, settings, _media_settings):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    settings.SCRATCH_DIR = scratch
    return scratch


def upload_payload(name: str = "contract-sample.pdf") -> SimpleUploadedFile:
    return SimpleUploadedFile(
        name,
        SAMPLE_PDF.read_bytes(),
        content_type="application/pdf",
    )


# --------------------------------------------------------------------------
# Positive responses: 200, 201, 204
# --------------------------------------------------------------------------


def test_fb01_list_documents_returns_200_and_paginated_schema(
    admin_client,
    sample_doc,
    openapi,
    components,
    record,
):
    response = admin_client.get("/api/documents/")

    assert response.status_code == 200
    assert response.headers["Content-Type"].startswith("application/json")
    schema = declared_json_schema(openapi, "/api/documents/", "get", 200)
    validate_schema(
        schema,
        response.json(),
        components,
        known=DOCUMENT_DEVIATIONS,
    )
    body = response.json()
    assert body["count"] == 1
    assert [item["id"] for item in body["results"]] == [sample_doc.pk]
    record("FB-01", response, request="GET /api/documents/")


def test_fb02_retrieve_document_returns_200_and_document_schema(
    admin_client,
    sample_doc,
    openapi,
    components,
    record,
):
    response = admin_client.get(f"/api/documents/{sample_doc.pk}/")

    assert response.status_code == 200
    schema = declared_json_schema(openapi, "/api/documents/{id}/", "get", 200)
    validate_schema(schema, response.json(), components, known=DOCUMENT_DEVIATIONS)
    assert response.json()["title"] == "test"
    record("FB-02", response, request="GET /api/documents/{id}/")


def test_fb03_create_tag_returns_201_and_tag_schema(
    admin_client,
    openapi,
    components,
    record,
):
    response = admin_client.post(
        "/api/tags/",
        {"name": "lab7-contract-tag", "is_inbox_tag": False},
        format="json",
    )

    assert response.status_code == 201
    schema = declared_json_schema(openapi, "/api/tags/", "post", 201)
    validate_schema(
        schema,
        response.json(),
        components,
        known=(DOCUMENT_COUNT_ABSENT_ON_CREATE,),
    )
    assert response.json()["name"] == "lab7-contract-tag"
    assert Tag.objects.filter(name="lab7-contract-tag").count() == 1
    record("FB-03", response, request='POST /api/tags/ {"name": "lab7-contract-tag"}')


def test_fb04_upload_document_answers_200_with_task_id_not_201(
    admin_client,
    scratch_dir,
    consume_file_mock,
    openapi,
    components,
    record,
):
    """
    Observed contract: the upload endpoint queues work and answers 200 with the
    Celery task id as a bare JSON string. It does not answer 201 because no
    resource exists yet at response time. The Angular client reads it as
    ``event.body['task_id'] ?? event.body.toString()``.
    """
    response = admin_client.post(
        "/api/documents/post_document/",
        {"document": upload_payload(), "title": "Contract sample"},
    )

    assert response.status_code == 200
    with pytest.raises(KeyError):
        declared_response(openapi, "/api/documents/post_document/", "post", 201)
    schema = declared_json_schema(
        openapi,
        "/api/documents/post_document/",
        "post",
        200,
    )
    task_id = response.json()
    validate_schema(schema, task_id, components)
    assert str(uuid.UUID(task_id)) == task_id
    consume_file_mock.assert_called_once()
    record(
        "FB-04",
        response,
        request="POST /api/documents/post_document/ multipart(document=<pdf>, title)",
    )


def test_fb05_delete_tag_returns_204_without_body(admin_client, openapi, record):
    tag = Tag.objects.create(name="lab7-delete-me")

    response = admin_client.delete(f"/api/tags/{tag.pk}/")

    assert response.status_code == 204
    assert response.content == b""
    assert "content" not in declared_response(openapi, "/api/tags/{id}/", "delete", 204)
    assert not Tag.objects.filter(pk=tag.pk).exists()
    record("FB-05", response, request="DELETE /api/tags/{id}/")


@pytest.mark.usefixtures("_search_index")
def test_fb06_delete_document_returns_204_then_resource_is_404(
    admin_client,
    sample_doc,
    openapi,
    record,
):
    response = admin_client.delete(f"/api/documents/{sample_doc.pk}/")

    assert response.status_code == 204
    assert response.content == b""
    assert "content" not in declared_response(
        openapi,
        "/api/documents/{id}/",
        "delete",
        204,
    )
    follow_up = admin_client.get(f"/api/documents/{sample_doc.pk}/")
    assert follow_up.status_code == 404
    record("FB-06", response, request="DELETE /api/documents/{id}/")


# --------------------------------------------------------------------------
# Negative responses: 400, 401, 403 (observed), 404
# --------------------------------------------------------------------------


def test_fb07_create_tag_without_name_returns_400_field_errors(admin_client, record):
    response = admin_client.post("/api/tags/", {"colour": 1}, format="json")

    assert response.status_code == 400
    validate_schema(FIELD_ERRORS_SCHEMA, response.json(), {})
    assert "name" in response.json()
    assert Tag.objects.count() == 0
    record("FB-07", response, request='POST /api/tags/ {"colour": 1} (name missing)')


def test_fb08_upload_without_file_returns_400_and_queues_nothing(
    admin_client,
    scratch_dir,
    consume_file_mock,
    record,
):
    response = admin_client.post("/api/documents/post_document/", {"title": "no file"})

    assert response.status_code == 400
    validate_schema(FIELD_ERRORS_SCHEMA, response.json(), {})
    assert "document" in response.json()
    consume_file_mock.assert_not_called()
    record("FB-08", response, request="POST /api/documents/post_document/ (no file)")


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        pytest.param("get", "/api/documents/", None, id="list-documents"),
        pytest.param("get", "/api/documents/1/", None, id="retrieve-document"),
        pytest.param("post", "/api/documents/post_document/", {}, id="upload"),
        pytest.param("post", "/api/tags/", {"name": "x"}, id="create-tag"),
        pytest.param("delete", "/api/tags/1/", None, id="delete-tag"),
    ],
)
def test_fb09_anonymous_access_returns_401_with_detail(
    anonymous_client,
    method,
    path,
    payload,
    record,
):
    """
    Anonymous requests are answered 401 (not 403): PaperlessBasicAuthentication
    always provides an authenticate header, so DRF chooses 401.
    """
    call = getattr(anonymous_client, method)
    response = call(path, payload, format="json") if payload is not None else call(path)

    assert response.status_code == 401
    validate_schema(ERROR_DETAIL_SCHEMA, response.json(), {})
    assert response.headers["WWW-Authenticate"] == "Token"
    record("FB-09", response, request=f"{method.upper()} {path} (no credentials)")


def test_fb09b_invalid_token_returns_401(anonymous_client, record):
    anonymous_client.credentials(
        HTTP_ACCEPT=ACCEPT_V10,
        HTTP_AUTHORIZATION="Token 0000000000000000000000000000000000000000",
    )

    response = anonymous_client.get("/api/documents/")

    assert response.status_code == 401
    validate_schema(ERROR_DETAIL_SCHEMA, response.json(), {})
    record("FB-09b", response, request="GET /api/documents/ (invalid token)")


@pytest.mark.parametrize(
    "path",
    ["/api/documents/999999/", "/api/tags/999999/"],
    ids=["document", "tag"],
)
def test_fb10_unknown_resource_returns_404_with_detail(admin_client, path, record):
    response = admin_client.get(path)

    assert response.status_code == 404
    validate_schema(ERROR_DETAIL_SCHEMA, response.json(), {})
    record("FB-10", response, request=f"GET {path}")


def test_fb11_authenticated_user_without_permission_gets_403_on_upload(
    user_client,
    scratch_dir,
    consume_file_mock,
    record,
):
    """Observed: authenticated but unauthorized is 403 (plain text), distinct from 401."""
    response = user_client.post(
        "/api/documents/post_document/",
        {"document": upload_payload()},
    )

    assert response.status_code == 403
    assert response.content == b"Insufficient permissions"
    consume_file_mock.assert_not_called()
    record(
        "FB-11",
        response,
        request="POST /api/documents/post_document/ (no add_document)",
    )


# --------------------------------------------------------------------------
# Controlled failure: 500
# --------------------------------------------------------------------------

SECRET_MARKER = "lab7-simulated-db-failure-with-secret-marker"


def test_fb12_induced_server_error_returns_safe_500(admin_user, sample_doc, record):
    """
    A failure is injected inside the test process only (patched queryset), so
    no real data is touched. ``raise_request_exception=False`` lets the test
    client behave like a real HTTP client and receive Django's 500 response
    instead of the re-raised exception.
    """
    client = APIClient(raise_request_exception=False)
    client.force_authenticate(user=admin_user)
    client.credentials(HTTP_ACCEPT=ACCEPT_V10)

    with mock.patch(
        "documents.views.DocumentViewSet.get_queryset",
        side_effect=RuntimeError(SECRET_MARKER),
    ):
        response = client.get("/api/documents/")

    assert response.status_code == 500
    body = response.content.decode(errors="replace")
    assert SECRET_MARKER not in body
    assert "Traceback" not in body
    assert "RuntimeError" not in body
    assert "/src/" not in body
    assert Document.objects.count() == 1
    record("FB-12", response, request="GET /api/documents/ (induced internal error)")


# --------------------------------------------------------------------------
# The validator itself must be able to fail
# --------------------------------------------------------------------------


def test_fb13_validator_detects_missing_fields_wrong_types_and_bad_formats(
    admin_client,
    sample_doc,
    openapi,
    components,
):
    schema = declared_json_schema(openapi, "/api/documents/{id}/", "get", 200)
    valid = admin_client.get(f"/api/documents/{sample_doc.pk}/").json()

    # Baseline: the real payload passes (apart from the documented deviations).
    validate_schema(schema, valid, components, known=DOCUMENT_DEVIATIONS)

    def violations(payload: dict[str, Any]) -> str:
        with pytest.raises(AssertionError) as excinfo:
            validate_schema(schema, payload, components, known=DOCUMENT_DEVIATIONS)
        return str(excinfo.value)

    assert "'mime_type' is a required property" in violations(
        {k: v for k, v in valid.items() if k != "mime_type"},
    )
    assert "at id: 'not-an-integer' is not of type 'integer'" in violations(
        {**valid, "id": "not-an-integer"},
    )
    assert "at created:" in violations({**valid, "created": "31/12/2026"})
    assert "at modified:" in violations({**valid, "modified": "yesterday"})
    assert "at root_document:" in violations({**valid, "root_document": "abc"})
    assert "at correspondent:" in violations(
        {**valid, "correspondent": "not-an-integer"},
    )
    # A deviation that stops occurring must be reported so the entry is removed.
    with pytest.raises(AssertionError, match="no longer occur"):
        validate_schema(
            schema,
            {**valid, "permissions": {}, "root_document": 1},
            components,
            known=DOCUMENT_DEVIATIONS,
        )
