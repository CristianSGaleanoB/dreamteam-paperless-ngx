"""Search delegated to the Search ACL (US-038).

Candidates returned by the ACL are never authorized results: these tests pin
that Paperless applies its own permissions and ORM filters to every delegated
path, and that a delegated failure never turns into a partial or empty success.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from urllib.parse import parse_qs
from uuid import UUID

import httpx
import pytest
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from guardian.shortcuts import assign_perm
from guardian.shortcuts import remove_perm
from rest_framework import status
from rest_framework.test import APIClient

from documents.models import Document
from documents.models import Note
from documents.search import SearchMode
from documents.search import TantivyBackend
from documents.search import get_backend
from documents.search_acl import search_document_ids
from documents.tests.factories import CorrespondentFactory
from documents.tests.factories import DocumentFactory
from documents.tests.factories import DocumentTypeFactory
from documents.tests.factories import TagFactory
from documents.tests.factories import UserFactory
from paperless.settings.search_acl import SearchAclSettings
from paperless_ai.ai_classifier import _fulltext_similar_documents
from paperless_ai.ai_classifier import get_taxonomy_context

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import Settings
    from pytest_httpx import HTTPXMock
    from pytest_mock import MockerFixture

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("_search_index")]

SECRET = "client-secret-value"
TOKEN = "access-token-value"
TOKEN_URL = "https://keycloak.test/realms/paperless/protocol/openid-connect/token"
ACL_URL = "https://acl.test/api/v1/search"


class FakeAcl:
    """The token endpoint and the ACL search routes behind pytest-httpx."""

    def __init__(self) -> None:
        self.pages: list[list[int]] = [[]]
        self.highlights: dict[int, dict[str, str]] = {}
        self.suggestions: list[list[str]] = [[]]
        # Terms Search only proposes to these user IDs; any other one to anyone
        self.term_readers: dict[str, set[int]] = {}
        self.support: dict[str, list[list[int]]] = {}
        self.override: httpx.Response | Exception | None = None
        self.overrides: dict[str, httpx.Response | Exception] = {}
        self.on_request = lambda operation, body: None
        self.token_override: httpx.Response | None = None
        self.token_requests: list[httpx.Request] = []
        self.requests: list[httpx.Request] = []
        self.calls: list[tuple[str, dict]] = []

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]

    def sent(self, operation: str) -> list[dict]:
        return [body for called, body in self.calls if called == operation]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            self.token_requests.append(request)
            return self.token_override or httpx.Response(
                200,
                json={"access_token": TOKEN, "token_type": "Bearer"},
            )
        assert str(request.url).startswith(f"{ACL_URL}/")
        operation = str(request.url).removeprefix(f"{ACL_URL}/")
        body = json.loads(request.content)
        self.calls.append((operation, body))
        if operation == "candidates":
            self.requests.append(request)
        self.on_request(operation, body)
        override = self.overrides.get(operation, self.override)
        if isinstance(override, Exception):
            raise override
        if override is not None:
            return override
        if operation == "candidates":
            return page_response(*self._page(self.pages, body))
        if operation == "highlights":
            hits = [
                {"rootDocumentId": i, "highlights": self.highlights[i]}
                for i in body["rootDocumentIds"]
                if i in self.highlights
            ]
            return httpx.Response(200, json={"hits": hits})
        if operation == "suggestions":
            viewer = body["viewer"]
            words = [
                word
                for page in self.suggestions
                for word in page
                if word.startswith(body["prefix"])
                and (
                    viewer.get("unrestricted")
                    or word not in self.term_readers
                    or viewer["userId"] in self.term_readers[word]
                )
            ]
            counts = {
                word: len(
                    {root for page in self.support.get(word, []) for root in page},
                )
                for word in words
            }
            words = sorted(
                (word for word in words if counts[word]),
                key=lambda word: (-counts[word], word),
            )
            # Preserve the fixture's page boundaries while returning a valid ranked stream.
            sizes = [len(page) for page in self.suggestions]
            pages = []
            for size in sizes:
                if words:
                    pages.append(words[:size])
                    words = words[size:]
            if words:
                pages.append(words)
            words, cursor = self._page(pages or [[]], body)
            return httpx.Response(
                200,
                json={
                    "sessionToken": "session",
                    "expiresAt": "2030-01-01T00:00:00Z",
                    "suggestions": [suggestion(word, counts[word]) for word in words],
                    "hasMore": cursor is not None,
                    "nextCursor": cursor,
                },
            )
        assert operation == "suggestions/supporting-documents"
        assert body["sessionToken"] == "session"
        word = body["termToken"].removeprefix("token-")
        ids, cursor = self._page(self.support.get(word, [[]]), body)
        return httpx.Response(
            200,
            json={
                "rootDocumentIds": ids,
                "hasMore": cursor is not None,
                "nextCursor": cursor,
            },
        )

    @staticmethod
    def _page(pages: list[list], body: dict) -> tuple[list, str | None]:
        cursor = body.get("cursor")
        index = int(cursor.removeprefix("page-")) if cursor else 0
        return pages[index], f"page-{index + 1}" if index + 1 < len(pages) else None


def page_response(ids: list[int], next_cursor: str | None) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "hits": [
                {"rootDocumentId": doc_id, "candidateRank": rank}
                for rank, doc_id in enumerate(ids, start=1)
            ],
            "hasMore": next_cursor is not None,
            "nextCursor": next_cursor,
            # Deliberately wrong: it must never become a public count.
            "candidateCount": {"value": 999, "relation": "EXACT"},
        },
    )


def suggestion(word: str, document_count: object = 1) -> dict:
    return {
        "term": word,
        "termToken": f"token-{word}",
        "documentCount": document_count,
    }


def suggestion_page(*suggestions: dict) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "sessionToken": "session",
            "expiresAt": "2030-01-01T00:00:00Z",
            "suggestions": list(suggestions),
            "hasMore": False,
            "nextCursor": None,
        },
    )


def error_response(http_status: int, code: str, message: str = "Safe message."):
    return httpx.Response(
        http_status,
        json={
            "code": code,
            "message": message,
            "retryable": False,
            "correlationId": "16c915c4-fc7a-41cf-95dd-5c8768765510",
        },
    )


@pytest.fixture
def acl_settings(tmp_path: Path, settings: Settings) -> SearchAclSettings:
    secret = tmp_path / "search-secret"
    secret.write_text(f"{SECRET}\n")
    settings.SEARCH_ACL = SearchAclSettings(
        url="https://acl.test",
        authority="https://keycloak.test/realms/paperless",
        secret_file=secret,
        ca_file=None,
        timeout_seconds=2.0,
        maximum_candidates=100,
    )
    return settings.SEARCH_ACL


@pytest.fixture
def acl(acl_settings: SearchAclSettings, httpx_mock: HTTPXMock) -> FakeAcl:
    fake = FakeAcl()
    httpx_mock.add_callback(fake, is_reusable=True)
    return fake


@pytest.fixture
def no_tantivy_ids(mocker: MockerFixture):
    """Delegation must never fall back to the Tantivy candidate query."""
    return mocker.patch.object(
        TantivyBackend,
        "search_ids",
        side_effect=AssertionError("fell back to Tantivy"),
    )


@pytest.fixture
def set_type_mock(mocker: MockerFixture):
    mutation = mocker.patch(
        "documents.serialisers.bulk_edit.set_document_type",
        return_value="OK",
    )
    mutation.__name__ = "set_document_type"
    return mutation


def client_for(user) -> APIClient:
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def make_user(**kwargs):
    user = UserFactory.create(**kwargs)
    user.user_permissions.add(
        *Permission.objects.filter(content_type__app_label="documents"),
    )
    return user


def bulk_edit(client: APIClient, filters: dict):
    return client.post(
        "/api/documents/bulk_edit/",
        {
            "documents": [],
            "all": True,
            "filters": filters,
            "method": "set_document_type",
            "parameters": {"document_type": None},
        },
        format="json",
    )


@pytest.fixture
def corpus():
    """Visible and invisible documents, plus the candidate order the ACL returns."""
    user = make_user(username="reader")
    other = make_user(username="other")
    document_type = DocumentTypeFactory.create()

    def make(title: str, owner) -> Document:
        return DocumentFactory.create(
            title=title,
            owner=owner,
            document_type=document_type,
        )

    own = make("c own", user)
    unowned = make("a unowned", None)
    granted = make("b granted", other)
    assign_perm("view_document", user, granted)
    assign_perm("change_document", user, granted)
    denied = make("d denied", other)
    deleted = make("e deleted", user)
    deleted.delete()

    return {
        "user": user,
        "type": document_type,
        "visible": [own.pk, unowned.pk, granted.pk],
        "by_title": [unowned.pk, granted.pk, own.pk],
        "denied": denied.pk,
        "deleted": deleted.pk,
        "candidates": [
            denied.pk,
            own.pk,
            deleted.pk,
            unowned.pk,
            999_999,
            granted.pk,
            own.pk,
        ],
    }


def listed_ids(response) -> list[int]:
    return [item["id"] for item in response.data["results"]]


class TestCandidateContract:
    @pytest.mark.parametrize(
        ("param", "mode"),
        [("text", "TEXT"), ("title_search", "TITLE"), ("query", "ADVANCED")],
    )
    def test_each_delegated_mode_calls_the_acl(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        admin_client: APIClient,
        param: str,
        mode: str,
    ) -> None:
        first, second = DocumentFactory.create_batch(2)
        acl.pages = [[second.pk, first.pk]]

        response = admin_client.get("/api/documents/", {param: "invoice"})

        assert response.status_code == status.HTTP_200_OK
        assert listed_ids(response) == [second.pk, first.pk]
        assert acl.bodies == [{"mode": mode, "queryText": "invoice", "limit": 1000}]
        request = acl.requests[0]
        assert request.method == "POST"
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert (
            str(UUID(request.headers["X-Correlation-Id"]))
            == (request.headers["X-Correlation-Id"])
        )
        assert parse_qs(acl.token_requests[0].content.decode()) == {
            "grant_type": ["client_credentials"],
            "client_id": ["paperless-django-search"],
            "client_secret": [SECRET],
            "scope": ["search.request"],
        }

    def test_every_page_is_traversed_and_candidate_count_is_ignored(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        admin_client: APIClient,
    ) -> None:
        documents = DocumentFactory.create_batch(3)
        acl.pages = [[documents[0].pk], [documents[1].pk], [documents[2].pk]]

        response = admin_client.get(
            "/api/documents/",
            {"query": "invoice", "page_size": 1, "page": 3},
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.data["count"] == 3
        assert listed_ids(response) == [documents[2].pk]
        assert response.data["results"][0]["__search_hit__"]["rank"] == 3
        assert [body.get("cursor") for body in acl.bodies] == [
            None,
            "page-1",
            "page-2",
        ]
        assert len({r.headers["X-Correlation-Id"] for r in acl.requests}) == 1
        # One token for the candidate traversal, one for the highlights
        assert len(acl.token_requests) == 2

    @pytest.mark.parametrize(
        ("ordering", "sort"),
        [
            ("created", {"field": "CREATED", "direction": "ASC"}),
            ("-created", {"field": "CREATED", "direction": "DESC"}),
            ("added", {"field": "ADDED", "direction": "ASC"}),
            ("-modified", {"field": "MODIFIED", "direction": "DESC"}),
            (
                "archive_serial_number",
                {"field": "ARCHIVE_SERIAL_NUMBER", "direction": "ASC"},
            ),
            ("-page_count", {"field": "PAGE_COUNT", "direction": "DESC"}),
            ("num_notes", {"field": "NUM_NOTES", "direction": "ASC"}),
        ],
    )
    def test_contract_sorts_are_sent_and_their_order_is_preserved(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        admin_client: APIClient,
        ordering: str,
        sort: dict,
    ) -> None:
        first, second = DocumentFactory.create_batch(2)
        acl.pages = [[first.pk, second.pk]]

        response = admin_client.get(
            "/api/documents/",
            {"query": "invoice", "ordering": ordering},
        )

        assert response.status_code == status.HTTP_200_OK
        assert acl.bodies[0]["sort"] == sort
        assert listed_ids(response) == [first.pk, second.pk]

    @pytest.mark.parametrize(
        ("ordering", "expected"),
        [("", [0, 2, 1]), ("-score", [0, 2, 1]), ("score", [1, 2, 0])],
    )
    def test_relevance_order_comes_from_the_service(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        admin_client: APIClient,
        ordering: str,
        expected: list[int],
    ) -> None:
        documents = DocumentFactory.create_batch(3)
        acl.pages = [[documents[0].pk, documents[2].pk, documents[1].pk]]

        response = admin_client.get(
            "/api/documents/",
            {"query": "invoice", "ordering": ordering},
        )

        assert "sort" not in acl.bodies[0]
        assert listed_ids(response) == [documents[i].pk for i in expected]

    def test_other_sorts_are_applied_by_the_orm(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        corpus: dict,
    ) -> None:
        acl.pages = [corpus["candidates"]]

        response = client_for(corpus["user"]).get(
            "/api/documents/",
            {"query": "invoice", "ordering": "title"},
        )

        assert "sort" not in acl.bodies[0]
        assert listed_ids(response) == corpus["by_title"]


class TestCandidatesAreNotAuthorizedResults:
    def test_list_never_shows_or_counts_denied_or_deleted_documents(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        corpus: dict,
    ) -> None:
        acl.pages = [corpus["candidates"][:3], corpus["candidates"][3:]]

        response = client_for(corpus["user"]).get(
            "/api/documents/",
            {"query": "invoice", "include_selection_data": "true"},
            HTTP_ACCEPT="application/json; version=9",
        )

        assert response.status_code == status.HTTP_200_OK
        assert listed_ids(response) == corpus["visible"]
        assert response.data["count"] == 3
        assert list(response.data["all"]) == corpus["visible"]
        assert {
            row["id"]: row["document_count"]
            for row in response.data["selection_data"]["selected_document_types"]
        }[corpus["type"].pk] == 3

    def test_bulk_selection_never_reaches_denied_or_deleted_documents(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        set_type_mock,
        corpus: dict,
    ) -> None:
        acl.pages = [corpus["candidates"]]
        client = client_for(corpus["user"])

        edit = bulk_edit(client, {"query": "invoice"})
        selection = client.post(
            "/api/documents/selection_data/",
            {"documents": [], "all": True, "filters": {"text": "invoice"}},
            format="json",
        )

        assert edit.status_code == status.HTTP_200_OK
        set_type_mock.assert_called_once()
        assert sorted(set_type_mock.call_args.args[0]) == sorted(corpus["visible"])
        assert selection.status_code == status.HTTP_200_OK
        assert {
            row["id"]: row["document_count"]
            for row in selection.data["selected_document_types"]
        }[corpus["type"].pk] == 3
        assert [body["mode"] for body in acl.bodies] == ["ADVANCED", "TEXT"]

    def test_the_delegating_function_itself_only_returns_permitted_ids(
        self,
        acl: FakeAcl,
        corpus: dict,
    ) -> None:
        acl.pages = [corpus["candidates"]]

        ids = search_document_ids(
            get_backend(),
            "invoice",
            user=corpus["user"],
            search_mode=SearchMode.QUERY,
        )

        assert ids == corpus["visible"]

    def test_superuser_sees_every_live_document(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        set_type_mock,
        admin_client: APIClient,
        corpus: dict,
    ) -> None:
        acl.pages = [corpus["candidates"]]
        expected = sorted([*corpus["visible"], corpus["denied"]])

        response = admin_client.get("/api/documents/", {"query": "invoice"})
        edit = bulk_edit(admin_client, {"query": "invoice"})

        assert sorted(listed_ids(response)) == expected
        assert response.data["count"] == 4
        assert edit.status_code == status.HTTP_200_OK
        assert sorted(set_type_mock.call_args.args[0]) == expected

    def test_view_filters_still_apply_to_candidates(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        set_type_mock,
        corpus: dict,
    ) -> None:
        acl.pages = [corpus["candidates"]]
        client = client_for(corpus["user"])
        wanted = corpus["visible"][1]

        response = client.get(
            "/api/documents/",
            {"query": "invoice", "id__in": f"{wanted},{corpus['denied']}"},
        )
        bulk_edit(client, {"query": "invoice", "id__in": f"{wanted}"})

        assert listed_ids(response) == [wanted]
        assert response.data["count"] == 1
        assert set_type_mock.call_args.args[0] == [wanted]


class TestCandidateBudget:
    @pytest.fixture
    def budget_of_two(self, acl_settings, settings: Settings) -> None:
        settings.SEARCH_ACL = replace(acl_settings, maximum_candidates=2)

    def test_exactly_the_budget_is_accepted(
        self,
        acl: FakeAcl,
        budget_of_two,
        admin_client: APIClient,
    ) -> None:
        documents = DocumentFactory.create_batch(2)
        acl.pages = [[documents[0].pk], [documents[1].pk]]

        response = admin_client.get("/api/documents/", {"query": "invoice"})

        assert response.data["count"] == 2

    def test_exceeding_the_budget_is_an_error_and_never_a_partial_result(
        self,
        acl: FakeAcl,
        budget_of_two,
        no_tantivy_ids,
        set_type_mock,
        admin_client: APIClient,
    ) -> None:
        documents = DocumentFactory.create_batch(3)
        acl.pages = [[d.pk for d in documents[:2]], [documents[2].pk]]

        response = admin_client.get("/api/documents/", {"query": "invoice"})
        edit = bulk_edit(admin_client, {"query": "invoice"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "too many" in str(response.data["query"])
        assert edit.status_code == status.HTTP_400_BAD_REQUEST
        set_type_mock.assert_not_called()


class TestTraversalLimits:
    def test_hidden_candidates_do_not_count_against_the_budget(
        self,
        acl: FakeAcl,
        settings: Settings,
    ) -> None:
        settings.SEARCH_ACL = replace(settings.SEARCH_ACL, maximum_candidates=2)
        viewer = UserFactory.create()
        viewer.user_permissions.add(Permission.objects.get(codename="view_document"))
        hidden = DocumentFactory.create_batch(3, owner=UserFactory.create())
        own = DocumentFactory.create(owner=viewer)
        acl.pages = [[d.pk for d in hidden], [own.pk]]
        client = APIClient()
        client.force_authenticate(viewer)

        response = client.get("/api/documents/", {"query": "invoice"})

        assert response.status_code == status.HTTP_200_OK
        assert listed_ids(response) == [own.pk]

    def test_a_traversal_over_its_total_time_is_a_503(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        admin_client: APIClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The clock jumps past the limit once the first page has been requested.
        monkeypatch.setattr(
            "documents.search_acl.time",
            SimpleNamespace(monotonic=lambda: 31.0 * len(acl.requests)),
        )
        acl.pages = [[DocumentFactory.create().pk], [DocumentFactory.create().pk]]

        response = admin_client.get("/api/documents/", {"query": "invoice"})

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert len(acl.requests) == 1


def broken_page(payload: object) -> httpx.Response:
    return httpx.Response(
        200,
        content=payload if isinstance(payload, bytes) else json.dumps(payload).encode(),
    )


EMPTY_PAGE = {"hits": [], "hasMore": False, "nextCursor": None}

FAILURES = {
    "unauthenticated": error_response(401, "UNAUTHENTICATED_SERVICE"),
    "cursor-expired": error_response(410, "CURSOR_EXPIRED"),
    "invalid-cursor": error_response(400, "INVALID_CURSOR"),
    "internal": error_response(500, "INTERNAL_ERROR"),
    "unavailable": error_response(503, "SERVICE_UNAVAILABLE"),
    "bad-request-without-body": httpx.Response(400, content=b"nope"),
    "redirect": httpx.Response(302, headers={"Location": "https://evil.test/"}),
    "connect-error": httpx.ConnectError("refused"),
    "read-timeout": httpx.ReadTimeout("slow"),
    "not-json": broken_page(b"<html>"),
    "wrong-shape": broken_page({"results": []}),
    "boolean-id": broken_page(
        {**EMPTY_PAGE, "hits": [{"rootDocumentId": True, "candidateRank": 1}]},
    ),
    "negative-id": broken_page(
        {**EMPTY_PAGE, "hits": [{"rootDocumentId": -1, "candidateRank": 1}]},
    ),
    "more-without-cursor": broken_page(
        {**EMPTY_PAGE, "hits": [{"rootDocumentId": 1}], "hasMore": True},
    ),
    "more-without-progress": broken_page(
        {"hits": [], "hasMore": True, "nextCursor": "again"},
    ),
    "repeated-cursor": broken_page(
        {"hits": [{"rootDocumentId": 1}], "hasMore": True, "nextCursor": "again"},
    ),
    "oversized": broken_page(b" " * (8 * 1024 * 1024 + 1)),
}


class TestDependencyFailures:
    @pytest.mark.parametrize("failure", FAILURES)
    def test_failure_is_a_503_without_fallback_or_mutation(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        set_type_mock,
        admin_client: APIClient,
        failure: str,
    ) -> None:
        acl.override = FAILURES[failure]

        response = admin_client.get("/api/documents/", {"query": "invoice"})
        edit = bulk_edit(admin_client, {"query": "invoice"})

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert set(response.data) == {"detail"}
        assert edit.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        set_type_mock.assert_not_called()
        no_tantivy_ids.assert_not_called()

    @pytest.mark.parametrize(
        "token_response",
        [
            httpx.Response(401, json={"error": "invalid_client"}),
            httpx.Response(400, json={"error": "invalid_scope"}),
            httpx.Response(200, json={}),
        ],
    )
    def test_token_failure_is_a_503_and_the_acl_is_not_called(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        admin_client: APIClient,
        token_response: httpx.Response,
    ) -> None:
        acl.token_override = token_response

        response = admin_client.get("/api/documents/", {"query": "invoice"})

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert acl.requests == []

    def test_unreadable_secret_is_a_503(
        self,
        acl_settings: SearchAclSettings,
        no_tantivy_ids,
        admin_client: APIClient,
    ) -> None:
        acl_settings.secret_file.unlink()

        response = admin_client.get("/api/documents/", {"query": "invoice"})

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    def test_failure_logs_nothing_sensitive(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        acl.override = error_response(503, "SERVICE_UNAVAILABLE", "private detail")
        logger = logging.getLogger("paperless.search_acl")
        logger.addHandler(caplog.handler)
        try:
            admin_client.get("/api/documents/", {"query": "very-private-query"})
        finally:
            logger.removeHandler(caplog.handler)

        assert "search returned 503" in caplog.text
        for secret in (SECRET, TOKEN, "very-private-query", "private detail"):
            assert secret not in caplog.text


class TestQueryErrors:
    @pytest.mark.parametrize(
        ("code", "message"),
        [
            ("INVALID_QUERY", "The search query is not supported."),
            ("QUERY_TOO_LONG", "The search query is too long."),
            ("INVALID_DATE", "Invalid date value in the search query."),
            ("INVALID_NUMBER", "Invalid number value in the search query."),
        ],
    )
    def test_service_query_error_is_the_same_400_as_today(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        set_type_mock,
        admin_client: APIClient,
        code: str,
        message: str,
    ) -> None:
        # The ACL replaces the service message with a generic one.
        acl.override = error_response(400, code, "The search request was rejected.")

        response = admin_client.get("/api/documents/", {"query": "created:nope"})
        edit = bulk_edit(admin_client, {"query": "created:nope"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.data == {"query": [message]}
        assert edit.status_code == status.HTTP_400_BAD_REQUEST
        assert edit.data == {"query": [message]}
        set_type_mock.assert_not_called()

    def test_too_long_query_is_rejected_before_calling_the_acl(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
        httpx_mock: HTTPXMock,
    ) -> None:
        httpx_mock.reset()

        response = admin_client.get("/api/documents/", {"query": "a" * 4097})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert httpx_mock.get_requests() == []


def hit_of(response, index: int = 0) -> dict:
    return response.data["results"][index]["__search_hit__"]


class TestHighlights:
    def test_a_large_highlight_response_is_not_a_failure(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        # The ACL accepts several MiB from Search, far more than a candidate page.
        content = "invoice " * 200_000
        document = DocumentFactory.create(content=content)
        acl.pages = [[document.pk]]
        acl.highlights = {document.pk: {"content": content}}

        response = admin_client.get("/api/documents/", {"text": "invoice"})

        assert response.status_code == status.HTTP_200_OK
        assert hit_of(response)["highlights"]

    @pytest.mark.parametrize(
        ("param", "mode"),
        [("text", "TEXT"), ("title_search", "TITLE"), ("query", "ADVANCED")],
    )
    def test_only_the_authorized_page_is_requested(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        corpus: dict,
        mocker: MockerFixture,
        param: str,
        mode: str,
    ) -> None:
        local = mocker.patch.object(TantivyBackend, "highlight_hits")
        acl.pages = [corpus["candidates"]]

        response = client_for(corpus["user"]).get(
            "/api/documents/",
            {param: "invoice", "page_size": 2, "page": 2},
        )

        assert response.status_code == status.HTTP_200_OK
        assert acl.sent("highlights") == [
            {
                "mode": mode,
                "queryText": "invoice",
                "rootDocumentIds": corpus["visible"][2:],
            },
        ]
        local.assert_not_called()

    def test_hit_keeps_its_shape_and_only_the_match_marks(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        document = DocumentFactory.create(content="an <script> invoice & more")
        Note.objects.create(document=document, note="pay the invoice")
        bare = DocumentFactory.create()
        acl.pages = [[document.pk, bare.pk]]
        acl.highlights = {
            document.pk: {
                "content": "an <script> <em>invoice</em> &amp; more",
                "notes": "pay the <b>invoice</b>",
            },
        }

        response = admin_client.get("/api/documents/", {"query": "invoice"})

        assert hit_of(response) == {
            "score": 0.0,
            "rank": 1,
            "highlights": "an &lt;script&gt; <b>invoice</b> &amp; more",
            "note_highlights": "pay the <b>invoice</b>",
        }
        assert hit_of(response, 1) == {
            "score": 0.0,
            "rank": 2,
            "highlights": "",
            "note_highlights": None,
        }

    def test_text_the_document_no_longer_contains_is_not_shown(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        document = DocumentFactory.create(content="the current invoice")
        acl.pages = [[document.pk]]
        acl.highlights = {
            document.pk: {
                "content": "removed secret <em>invoice</em>",
                "notes": "deleted note about the <em>invoice</em>",
            },
        }

        response = admin_client.get("/api/documents/", {"text": "invoice"})

        assert hit_of(response)["highlights"] == ""
        assert hit_of(response)["note_highlights"] is None

    def test_the_newest_version_is_the_current_text(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        root = DocumentFactory.create(content="old words")
        DocumentFactory.create(root_document=root, content="new words")
        acl.pages = [[root.pk]]
        acl.highlights = {root.pk: {"content": "<em>new</em> words"}}

        response = admin_client.get("/api/documents/", {"text": "new"})

        assert hit_of(response)["highlights"] == "<b>new</b> words"

    def test_requests_hold_at_most_100_ids(
        self,
        acl: FakeAcl,
        acl_settings: SearchAclSettings,
        settings: Settings,
        admin_client: APIClient,
    ) -> None:
        settings.SEARCH_ACL = replace(acl_settings, maximum_candidates=1000)
        ids = [d.pk for d in DocumentFactory.create_batch(101)]
        acl.pages = [ids]

        response = admin_client.get(
            "/api/documents/",
            {"query": "invoice", "page_size": 101},
        )

        assert response.status_code == status.HTTP_200_OK
        assert [body["rootDocumentIds"] for body in acl.sent("highlights")] == [
            ids[:100],
            ids[100:],
        ]

    def test_an_empty_page_requests_nothing(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        response = admin_client.get("/api/documents/", {"query": "invoice"})

        assert response.data["count"] == 0
        assert acl.sent("highlights") == []

    @pytest.mark.parametrize(
        "failure",
        [
            error_response(503, "SERVICE_UNAVAILABLE"),
            httpx.ReadTimeout("slow"),
            httpx.Response(200, json={}),
            httpx.Response(200, json={"hits": [{"rootDocumentId": 1}]}),
        ],
        ids=["unavailable", "timeout", "no-hits", "no-fields"],
    )
    def test_failure_is_a_503_without_local_highlights(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
        mocker: MockerFixture,
        failure,
    ) -> None:
        local = mocker.patch.object(TantivyBackend, "highlight_hits")
        acl.pages = [[DocumentFactory.create().pk]]
        acl.overrides["highlights"] = failure

        response = admin_client.get("/api/documents/", {"query": "invoice"})

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        local.assert_not_called()


def similar(client: APIClient, seed: int, **params):
    return client.get("/api/documents/", {"more_like_id": seed, **params})


class TestMoreLikeThis:
    @pytest.fixture
    def no_local_similarity(self, mocker: MockerFixture):
        return mocker.patch.object(
            TantivyBackend,
            "more_like_this_ids",
            side_effect=AssertionError("fell back to Tantivy"),
        )

    def test_list_and_selection_delegate_and_authorize_candidates(
        self,
        acl: FakeAcl,
        no_local_similarity,
        set_type_mock,
        corpus: dict,
    ) -> None:
        seed = DocumentFactory.create(owner=corpus["user"]).pk
        acl.pages = [[seed, *corpus["candidates"]]]
        client = client_for(corpus["user"])

        response = similar(client, seed, ordering="title")
        edit = bulk_edit(client, {"more_like_id": seed})

        assert response.status_code == status.HTTP_200_OK
        assert listed_ids(response) == corpus["visible"]
        assert response.data["count"] == 3
        assert hit_of(response)["highlights"] == ""
        assert edit.status_code == status.HTTP_200_OK
        assert sorted(set_type_mock.call_args.args[0]) == sorted(corpus["visible"])
        assert acl.sent("candidates") == 2 * [
            {"mode": "MORE_LIKE", "seedRootDocumentId": seed, "limit": 1000},
        ]
        assert acl.sent("highlights") == []

    @pytest.mark.httpx_mock(assert_all_responses_were_requested=False)
    @pytest.mark.parametrize("seed", ["denied", "deleted"])
    def test_an_unauthorized_seed_is_never_sent(
        self,
        acl: FakeAcl,
        set_type_mock,
        corpus: dict,
        seed: str,
    ) -> None:
        client = client_for(corpus["user"])

        response = similar(client, corpus[seed])
        edit = bulk_edit(client, {"more_like_id": corpus[seed]})

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert edit.status_code == status.HTTP_403_FORBIDDEN
        assert acl.calls == []
        set_type_mock.assert_not_called()

    def test_failure_is_a_503_without_fallback_or_mutation(
        self,
        acl: FakeAcl,
        no_local_similarity,
        set_type_mock,
        admin_client: APIClient,
    ) -> None:
        seed = DocumentFactory.create().pk
        acl.override = error_response(503, "SERVICE_UNAVAILABLE")

        response = similar(admin_client, seed)
        edit = bulk_edit(admin_client, {"more_like_id": seed})

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert edit.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        set_type_mock.assert_not_called()


class TestAiSimilarDocuments:
    def test_delegated_ids_are_authorized_limited_and_ranked(
        self,
        acl: FakeAcl,
        corpus: dict,
    ) -> None:
        seed = DocumentFactory.create(owner=corpus["user"])
        acl.pages = [[seed.pk, *corpus["candidates"]], [999_998]]

        found = _fulltext_similar_documents(seed, corpus["user"], top_k=2)

        assert found == [
            {"document_id": corpus["visible"][0], "weight": 2.0},
            {"document_id": corpus["visible"][1], "weight": 1.0},
        ]
        # Enough candidates in the first page: the second is not requested
        assert acl.sent("candidates") == [
            {"mode": "MORE_LIKE", "seedRootDocumentId": seed.pk, "limit": 1000},
        ]

    @pytest.mark.httpx_mock(assert_all_responses_were_requested=False)
    def test_a_seed_the_user_cannot_view_is_never_sent(
        self,
        acl: FakeAcl,
        corpus: dict,
    ) -> None:
        seed = Document.objects.get(pk=corpus["denied"])

        assert _fulltext_similar_documents(seed, corpus["user"], top_k=5) == []
        assert acl.calls == []

    def test_failure_leaves_classification_without_context_or_fallback(
        self,
        acl: FakeAcl,
        mocker: MockerFixture,
    ) -> None:
        local = mocker.patch.object(TantivyBackend, "more_like_this_ids")
        mocker.patch(
            "paperless_ai.ai_classifier.AIConfig",
        ).return_value = SimpleNamespace(llm_embedding_backend=None)
        acl.override = error_response(503, "SERVICE_UNAVAILABLE")

        candidates, context = get_taxonomy_context(DocumentFactory.create())

        assert context == ""
        assert not any(candidates.values())
        assert len(acl.sent("candidates")) == 1
        local.assert_not_called()


def global_search(client: APIClient, **params):
    response = client.get("/api/search/", {"query": "invoice", **params})
    return response, [d["id"] for d in response.data.get("documents", [])]


class TestGlobalSearch:
    def test_delegates_and_returns_the_first_authorized_documents(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        corpus: dict,
    ) -> None:
        acl.pages = [corpus["candidates"]]

        response, ids = global_search(client_for(corpus["user"]))

        assert response.status_code == status.HTTP_200_OK
        assert ids == corpus["visible"]
        assert acl.sent("candidates") == [
            {"mode": "TEXT", "queryText": "invoice", "limit": 1000},
        ]

    def test_stops_as_soon_as_it_has_enough(
        self,
        acl: FakeAcl,
        acl_settings: SearchAclSettings,
        settings: Settings,
        admin_client: APIClient,
    ) -> None:
        # A broad query must not fail for exceeding the candidate budget
        settings.SEARCH_ACL = replace(acl_settings, maximum_candidates=9)
        ids = [d.pk for d in DocumentFactory.create_batch(10)]
        acl.pages = [ids, [999_999]]

        response, listed = global_search(admin_client)

        assert response.status_code == status.HTTP_200_OK
        assert listed == ids[:3]
        assert len(acl.sent("candidates")) == 1

    @pytest.mark.httpx_mock(assert_all_responses_were_requested=False)
    def test_database_only_search_calls_nothing(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        response, _ = global_search(admin_client, db_only=True)

        assert response.status_code == status.HTTP_200_OK
        assert acl.calls == []

    @pytest.mark.parametrize(
        ("failure", "expected"),
        [
            (error_response(503, "SERVICE_UNAVAILABLE"), 503),
            (error_response(400, "INVALID_QUERY"), 400),
        ],
        ids=["unavailable", "invalid-query"],
    )
    def test_failure_is_controlled_without_fallback(
        self,
        acl: FakeAcl,
        no_tantivy_ids,
        admin_client: APIClient,
        failure,
        expected: int,
    ) -> None:
        acl.override = failure

        response, _ = global_search(admin_client)

        assert response.status_code == expected
        no_tantivy_ids.assert_not_called()


def suggest(client: APIClient, term: str = "inv", **params):
    return client.get("/api/search/autocomplete/", {"term": term, **params})


def verified_terms(acl: FakeAcl) -> list[str]:
    """The terms whose supporting documents were asked for, in order."""
    return [
        body["termToken"].removeprefix("token-")
        for body in acl.sent("suggestions/supporting-documents")
    ]


class TestAutocomplete:
    def test_suggestions_keep_the_accents_they_are_written_with(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        accented = DocumentFactory.create(title="Factura", content="El niño y la niña")
        plain = DocumentFactory.create(title="Nota", content="nino")
        acl.suggestions = [["nina", "nino"]]
        acl.support = {"nino": [[accented.pk, plain.pk]], "nina": [[accented.pk]]}

        response = suggest(admin_client, "niñ")

        assert response.status_code == status.HTTP_200_OK
        # Ranked by the folded word; the tie between "niño" and "nino" keeps the accent.
        assert response.data == ["niño", "niña"]
        # Matching still uses the folded prefix, so unaccented input finds them too.
        assert acl.sent("suggestions")[0]["prefix"] == "nin"

    def test_unaccented_corpus_suggests_its_own_spelling(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        document = DocumentFactory.create(content="Nino Invoice")
        acl.suggestions = [["invoice", "nino"]]
        acl.support = {"invoice": [[document.pk]], "nino": [[document.pk]]}

        assert suggest(admin_client, "in").data == ["invoice"]
        assert suggest(admin_client, "niñ").data == ["nino"]

    def test_content_change_during_final_revalidation_fails_closed(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
        mocker: MockerFixture,
    ) -> None:
        from documents import search_acl

        document = DocumentFactory.create(content="invoice")
        acl.suggestions = [["invoice"]]
        acl.support = {"invoice": [[document.pk]]}
        original = search_acl._current_words
        calls = 0

        def change_before_second_read(user, ids):
            nonlocal calls
            calls += 1
            if calls == 2:
                Document.objects.filter(pk=document.pk).update(content="changed")
            return original(user, ids)

        mocker.patch.object(
            search_acl,
            "_current_words",
            side_effect=change_before_second_read,
        )
        assert suggest(admin_client).status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    @pytest.mark.parametrize(
        ("budget", "value"),
        [
            ("autocomplete_terms", 1),
            ("autocomplete_calls", 1),
            ("autocomplete_roots", 1),
        ],
    )
    def test_exhausted_budget_fails_closed(
        self,
        acl: FakeAcl,
        acl_settings: SearchAclSettings,
        settings: Settings,
        admin_client: APIClient,
        budget: str,
        value: int,
    ) -> None:
        document = DocumentFactory.create(content="invoice inventory")
        acl.suggestions = [["invoice", "inventory"]]
        acl.support = {word: [[document.pk]] for word in acl.suggestions[0]}
        settings.SEARCH_ACL = replace(acl_settings, **{budget: value})
        assert suggest(admin_client).status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    @pytest.mark.parametrize("change", ["none", "owner", "group", "deadline", "count"])
    def test_strict_bound_revalidates_before_skipping_support(
        self,
        acl,
        mocker,
        change,
    ):
        from documents import search_acl

        reader = make_user(username="reader")
        other = make_user(username="other")
        group = Group.objects.create(name="readers")
        reader.groups.add(group)
        docs = DocumentFactory.create_batch(2, owner=reader, content="invoice invoice")
        acl.suggestions = [["invoice"], ["inventory"]]
        acl.support = {
            "invoice": [[docs[0].pk, docs[0].pk, docs[1].pk]],
            "inventory": [[docs[0].pk]],
        }
        clock = mocker.patch.object(search_acl, "time", wraps=search_acl.time)
        clock.monotonic.return_value = 1

        def hook(operation, body):
            if operation == "suggestions/supporting-documents" and change == "count":
                acl.support["invoice"] = [[docs[0].pk]]
            if operation == "suggestions" and "cursor" in body:
                if change == "owner":
                    Document.objects.filter(pk=docs[0].pk).update(owner=other)
                if change == "group":
                    reader.groups.remove(group)
                if change == "deadline":
                    clock.monotonic.return_value = 100

        acl.on_request = hook
        response = suggest(client_for(reader), limit=1)
        if change == "none":
            assert response.data == ["invoice"]
        else:
            assert response.status_code == 503
        assert verified_terms(acl) == ["invoice"]

    def test_newly_visible_support_of_losing_term_invalidates_cutoff(self, acl):
        reader = make_user(username="reader")
        other = make_user(username="other")
        denied = DocumentFactory.create(owner=other, content="invoice")
        docs = DocumentFactory.create_batch(
            3,
            owner=reader,
            content="inventory invoice",
        )
        acl.suggestions = [["invoice", "inventory"], ["invite"]]
        acl.support = {
            "invoice": [[denied.pk, docs[0].pk, docs[1].pk]],
            "inventory": [[d.pk for d in docs]],
            "invite": [[docs[0].pk]],
        }

        def grant(operation, body):
            if operation == "suggestions" and "cursor" in body:
                assign_perm("view_document", reader, denied)

        acl.on_request = grant
        assert suggest(client_for(reader), limit=1).status_code == 503
        assert "invite" not in verified_terms(acl)

    @pytest.mark.django_db(transaction=True)
    def test_authoritative_query_bypasses_enabled_read_cache(
        self,
        acl,
        settings,
        mocker,
    ):
        from cachalot.settings import cachalot_settings
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from documents import search_acl

        settings.CACHES = {
            **settings.CACHES,
            "read-cache": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "autocomplete",
            },
        }
        settings.CACHALOT_ENABLED = True
        cachalot_settings.reload()
        reader = make_user(username="reader")
        doc = DocumentFactory.create(owner=reader, content="invoice")
        acl.suggestions = [["invoice"]]
        acl.support = {"invoice": [[doc.pk]]}

        def probe():
            return list(
                Document.objects.filter(pk=doc.pk).values_list("content", flat=True),
            )

        probe()
        with CaptureQueriesContext(connection) as cached:
            probe()
        assert len(cached) == 0
        original = search_acl._current_words

        def observe(user, ids):
            with CaptureQueriesContext(connection) as authoritative:
                probe()
            assert len(authoritative) > 0
            return original(user, ids)

        mocker.patch.object(search_acl, "_current_words", side_effect=observe)
        assert suggest(client_for(reader)).data == ["invoice"]

    def test_later_candidate_page_failure_discards_provisional_result(
        self,
        acl,
        admin_client,
    ):
        document = DocumentFactory.create(content="invoice inventory")
        acl.suggestions = [["invoice"], ["inventory"]]
        acl.support = {word: [[document.pk]] for word in ["invoice", "inventory"]}

        def fail(operation, body):
            if operation == "suggestions" and "cursor" in body:
                raise httpx.ReadTimeout("timeout")

        acl.on_request = fail
        assert suggest(admin_client, limit=1).status_code == 503

    def test_authorized_frequency_reorders_stale_indexed_counts(
        self,
        acl: FakeAcl,
    ) -> None:
        user = make_user(username="reader")
        other = make_user(username="other")
        mine = DocumentFactory.create(owner=user, content="invoice inventory")
        second = DocumentFactory.create(owner=user, content="inventory inventory")
        hidden = DocumentFactory.create_batch(2, owner=other, content="invoice")
        acl.suggestions = [["invoice"], ["inventory"]]
        acl.support = {
            "invoice": [[mine.pk, *(doc.pk for doc in hidden)]],
            "inventory": [[mine.pk, second.pk]],
        }

        response = suggest(client_for(user), limit=1)

        assert response.status_code == 200
        assert response.data == ["inventory"]
        assert len(acl.sent("suggestions")) == 2

    @pytest.fixture
    def no_local_terms(self, mocker: MockerFixture):
        return mocker.patch.object(
            TantivyBackend,
            "autocomplete",
            side_effect=AssertionError("fell back to Tantivy"),
        )

    @pytest.mark.parametrize("group_count", [0, 2])
    def test_the_current_viewer_is_sent(
        self,
        acl: FakeAcl,
        group_count: int,
    ) -> None:
        user = make_user(username="reader")
        groups = [Group.objects.create(name=f"g{i}") for i in range(group_count)]
        Group.objects.create(name="not-a-member")
        user.groups.set(groups)

        suggest(client_for(user), limit=3)

        [request] = acl.sent("suggestions")
        request["viewer"]["groupIds"].sort()
        assert request == {
            "prefix": "inv",
            "limit": 100,
            "viewer": {"userId": user.pk, "groupIds": [g.pk for g in groups]},
        }

    def test_a_superuser_is_an_unrestricted_viewer(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        suggest(admin_client, limit=5000)

        assert acl.sent("suggestions") == [
            {"prefix": "inv", "limit": 100, "viewer": {"unrestricted": True}},
        ]

    def test_only_current_terms_of_viewable_documents_are_disclosed(
        self,
        acl: FakeAcl,
        no_local_terms,
    ) -> None:
        user = make_user(username="reader")
        other = make_user(username="other")
        mine = DocumentFactory.create(title="a", content="Invoice", owner=user)
        hidden = DocumentFactory.create(title="b", content="invsecret", owner=other)
        gone = DocumentFactory.create(title="c", content="invdeleted", owner=user)
        gone.delete()
        edited = DocumentFactory.create(title="d", content="rewritten", owner=user)
        acl.suggestions = [
            ["invdeleted", "invoice", "invremoved"],
            ["invsecret", "invunsupported", "unrelated"],
        ]
        acl.support = {
            "invoice": [[hidden.pk], [mine.pk]],
            "invsecret": [[hidden.pk]],
            "invdeleted": [[gone.pk, 999_999]],
            "invremoved": [[edited.pk]],
            "unrelated": [[mine.pk]],
        }

        response = suggest(client_for(user), "Inv")

        assert response.status_code == status.HTTP_200_OK
        assert response.data == ["invoice"]
        first = {
            "prefix": "inv",
            "limit": 100,
            "viewer": {"userId": user.pk, "groupIds": []},
        }
        assert acl.sent("suggestions") == [
            first,
            first | {"cursor": "page-1", "sessionToken": "session"},
        ]
        # A term that does not start with the prefix is not even verified
        assert "unrelated" not in verified_terms(acl)

    def test_ranks_all_candidates_before_applying_limit(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        words = ["invoice", "inventory", "invitation", "invest"]
        document = DocumentFactory.create(content=" ".join(words))
        acl.suggestions = [words[:3], words[3:]]
        acl.support = {word: [[document.pk]] for word in words}

        response = suggest(admin_client, limit=2)

        assert response.data == ["inventory", "invest"]
        assert len(verified_terms(acl)) == 4
        assert len(acl.sent("suggestions")) == 2

    def test_a_rejected_term_is_replaced_by_the_next_one(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        document = DocumentFactory.create(content="invoice inventory invitation")
        acl.suggestions = [["invstale", "invoice"], ["inventory", "invitation"]]
        acl.support = {
            word: [[document.pk]] for words in acl.suggestions for word in words
        }

        response = suggest(admin_client, limit=2)

        assert response.data == ["inventory", "invitation"]
        assert len(verified_terms(acl)) == 4

    def test_counts_supports_on_all_pages(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        documents = DocumentFactory.create_batch(2, content="invoice")
        acl.suggestions = [["invoice"]]
        acl.support = {"invoice": [[d.pk] for d in documents]}

        assert suggest(admin_client).data == ["invoice"]
        assert verified_terms(acl) == ["invoice", "invoice"]

    def test_calls_do_not_depend_on_terms_the_user_cannot_see(
        self,
        acl: FakeAcl,
    ) -> None:
        user = make_user(username="reader")
        other = make_user(username="other")
        mine = DocumentFactory.create(owner=user, content="invoice")
        theirs = DocumentFactory.create(owner=other, content="secret")

        def calls_with(hidden: int) -> list[str]:
            secrets = [f"invsecret{i}" for i in range(hidden)]
            acl.suggestions = [[*secrets, "invoice"]]
            acl.term_readers = {word: {other.pk} for word in secrets}
            acl.support = {word: [[theirs.pk]] for word in secrets}
            acl.support["invoice"] = [[mine.pk]]
            acl.calls.clear()
            assert suggest(client_for(user)).data == ["invoice"]
            return [operation for operation, _ in acl.calls]

        assert (
            calls_with(0)
            == calls_with(50)
            == ["suggestions", "suggestions/supporting-documents"]
        )

    @pytest.mark.parametrize("change", ["revoked", "rewritten", "deleted"])
    def test_a_stale_projection_discloses_nothing(
        self,
        acl: FakeAcl,
        change: str,
    ) -> None:
        user = make_user(username="reader")
        other = make_user(username="other")
        document = DocumentFactory.create(owner=other, content="invstale")
        assign_perm("view_document", user, document)
        # Search still proposes the term, as before the change was republished
        acl.suggestions = [["invstale"]]
        acl.support = {"invstale": [[document.pk]]}
        client = client_for(user)
        assert suggest(client).data == ["invstale"]

        if change == "revoked":
            remove_perm("view_document", user, document)
        elif change == "rewritten":
            Document.objects.filter(pk=document.pk).update(content="new text")
        else:
            document.delete()

        assert suggest(client).data == []

    def test_every_word_the_local_index_completes_can_be_verified(
        self,
        acl: FakeAcl,
        acl_settings: SearchAclSettings,
        settings: Settings,
        admin_client: APIClient,
    ) -> None:
        documents = [
            DocumentFactory.create(
                title="Invoices",
                content="invoice INVÖICE inventory",
                correspondent=CorrespondentFactory.create(name="Invest Bank"),
            ),
            DocumentFactory.create(title="invoice", content="inventory"),
            DocumentFactory.create(
                title="x",
                content="invoice",
                document_type=DocumentTypeFactory.create(name="invitation"),
            ),
        ]
        documents[2].tags.add(TagFactory.create(name="involved"))
        for document in documents:
            get_backend().add_or_update(document)
        settings.SEARCH_ACL = None
        local = suggest(admin_client).data
        settings.SEARCH_ACL = acl_settings
        acl.suggestions = [local]
        acl.support = {word: [[d.pk for d in documents]] for word in local}

        delegated = suggest(admin_client).data

        assert len(local) == 6
        assert delegated == local

    @pytest.mark.httpx_mock(assert_all_responses_were_requested=False)
    def test_empty_prefix_calls_nothing(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        assert suggest(admin_client, " ").data == []
        assert acl.calls == []

    @pytest.mark.parametrize(
        ("operation", "failure"),
        [
            ("suggestions", error_response(503, "SERVICE_UNAVAILABLE")),
            ("suggestions", httpx.Response(200, json={"suggestions": []})),
            ("suggestions", suggestion_page(suggestion("invoice", 0))),
            ("suggestions", suggestion_page(suggestion("invoice", None))),
            ("suggestions/supporting-documents", error_response(410, "CURSOR_EXPIRED")),
            ("suggestions/supporting-documents", httpx.ReadTimeout("slow")),
            (
                "suggestions/supporting-documents",
                httpx.Response(
                    200,
                    json={
                        "rootDocumentIds": [True],
                        "hasMore": False,
                        "nextCursor": None,
                    },
                ),
            ),
        ],
        ids=[
            "unavailable",
            "invalid-page",
            "zero-count",
            "no-count",
            "expired",
            "timeout",
            "invalid-id",
        ],
    )
    def test_failure_is_a_503_never_a_partial_answer(
        self,
        acl: FakeAcl,
        no_local_terms,
        admin_client: APIClient,
        operation: str,
        failure,
    ) -> None:
        document = DocumentFactory.create(content="invoice")
        acl.suggestions = [["invoice"]]
        acl.support = {"invoice": [[document.pk]]}
        acl.overrides[operation] = failure

        response = suggest(admin_client)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert set(response.data) == {"detail"}

    def test_a_later_failure_discards_the_verified_terms(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        document = DocumentFactory.create(content="invoice inventory")
        acl.suggestions = [["invoice", "inventory"]]
        acl.support = {word: [[document.pk]] for word in acl.suggestions[0]}

        def fail(operation: str, body: dict) -> None:
            if body.get("termToken") == "token-inventory":
                raise httpx.ReadTimeout("slow")

        acl.on_request = fail

        response = suggest(admin_client)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert set(response.data) == {"detail"}

    def test_a_rejected_prefix_is_a_400(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        acl.override = error_response(400, "INVALID_QUERY")

        assert suggest(admin_client).status_code == status.HTTP_400_BAD_REQUEST


def revoke(document: Document, user) -> None:
    remove_perm("view_document", user, document)
    remove_perm("change_document", user, document)


def delete(document: Document, user) -> None:
    document.delete()


@pytest.mark.parametrize("change", [revoke, delete])
class TestAccessChangesDuringATraversal:
    @pytest.fixture
    def shared(self) -> SimpleNamespace:
        user = make_user(username="reader")
        other = make_user(username="other")
        kept = DocumentFactory.create(owner=user, content="invoice invkept")
        lost = DocumentFactory.create(owner=other, content="invoice invlost")
        assign_perm("view_document", user, lost)
        assign_perm("change_document", user, lost)
        return SimpleNamespace(user=user, kept=kept, lost=lost)

    @staticmethod
    def when(acl: FakeAcl, operation: str, page: str | None, action) -> None:
        """Run ``action`` while the ACL answers one page of ``operation``."""

        def hook(called: str, body: dict) -> None:
            if called == operation and body.get("cursor") == page:
                action()

        acl.on_request = hook

    def test_list_does_not_disclose_it(
        self,
        acl: FakeAcl,
        shared: SimpleNamespace,
        change,
    ) -> None:
        acl.pages = [[shared.lost.pk], [shared.kept.pk]]
        self.when(acl, "candidates", "page-1", lambda: change(shared.lost, shared.user))

        response = client_for(shared.user).get("/api/documents/", {"text": "invoice"})

        assert listed_ids(response) == [shared.kept.pk]
        assert response.data["count"] == 1

    def test_bulk_selection_does_not_mutate_it(
        self,
        acl: FakeAcl,
        set_type_mock,
        shared: SimpleNamespace,
        change,
    ) -> None:
        acl.pages = [[shared.lost.pk], [shared.kept.pk]]
        self.when(acl, "candidates", "page-1", lambda: change(shared.lost, shared.user))

        bulk_edit(client_for(shared.user), {"text": "invoice"})

        assert set_type_mock.call_args.args[0] == [shared.kept.pk]

    def test_highlights_are_not_shown(
        self,
        acl: FakeAcl,
        shared: SimpleNamespace,
        change,
    ) -> None:
        acl.pages = [[shared.lost.pk, shared.kept.pk]]
        acl.highlights = {shared.lost.pk: {"content": "<em>invoice</em> invlost"}}
        self.when(acl, "highlights", None, lambda: change(shared.lost, shared.user))

        response = client_for(shared.user).get("/api/documents/", {"text": "invoice"})

        assert response.status_code == status.HTTP_200_OK
        assert listed_ids(response) == [shared.kept.pk]
        assert "invlost" not in str(response.data["results"])

    @pytest.mark.parametrize("limit", [2, 10])
    def test_autocomplete_does_not_disclose_its_terms(
        self,
        acl: FakeAcl,
        shared: SimpleNamespace,
        change,
        limit: int,
    ) -> None:
        acl.suggestions = [["invlost", "invoice", "invkept"]]
        acl.support = {
            "invlost": [[shared.lost.pk]],
            "invoice": [[shared.kept.pk]],
            "invkept": [[shared.kept.pk]],
        }

        # After the term it alone supports was already verified
        def hook(operation: str, body: dict) -> None:
            if body.get("termToken") == "token-invoice":
                change(shared.lost, shared.user)

        acl.on_request = hook

        response = suggest(client_for(shared.user), limit=limit)

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert set(response.data) == {"detail"}


class TestLegacyBehaviourIsKept:
    def test_disabled_delegation_searches_tantivy_without_any_call(
        self,
        settings: Settings,
        httpx_mock: HTTPXMock,
        admin_client: APIClient,
        indexed_document: Document,
        set_type_mock,
    ) -> None:
        settings.SEARCH_ACL = None

        response = admin_client.get("/api/documents/", {"query": "invoice"})
        bulk_edit(admin_client, {"query": "invoice"})

        assert listed_ids(response) == [indexed_document.pk]
        assert hit_of(response)["score"] > 0  # a local hit
        assert set_type_mock.call_args.args[0] == [indexed_document.pk]
        assert httpx_mock.get_requests() == []

    def test_disabled_delegation_keeps_the_other_features_local(
        self,
        settings: Settings,
        httpx_mock: HTTPXMock,
        admin_client: APIClient,
        indexed_document: Document,
        set_type_mock,
    ) -> None:
        settings.SEARCH_ACL = None

        listed = similar(admin_client, indexed_document.pk)
        _, found = global_search(admin_client)
        terms = suggest(admin_client)
        edit = bulk_edit(admin_client, {"more_like_id": indexed_document.pk})
        ai = _fulltext_similar_documents(indexed_document, None, top_k=5)

        assert listed.status_code == status.HTTP_200_OK
        assert found == [indexed_document.pk]
        assert "invoice" in terms.data
        assert edit.status_code == status.HTTP_200_OK
        assert ai == []
        assert httpx_mock.get_requests() == []


def backend_events(caplog: pytest.LogCaptureFixture) -> list[dict]:
    return [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "paperless.search"
    ]


class TestSearchBackendEvent:
    """One structured event per search says which engine served it (Lab 9)."""

    def test_delegated_search_reports_search_service(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        document = DocumentFactory.create(content="invoice")
        acl.suggestions = [["invoice"]]
        acl.support = {"invoice": [[document.pk]]}

        with caplog.at_level(logging.INFO, logger="paperless.search"):
            assert suggest(admin_client).status_code == status.HTTP_200_OK

        [event] = backend_events(caplog)
        assert event["event"] == "search.backend.selected"
        assert event["backend"] == "search-service"
        assert event["operation"] == "autocomplete"
        assert event["outcome"] == "ok"
        assert event["duration_ms"] >= 0
        # The same ID the ACL calls carried, so Loki can join both sides.
        assert event["correlation_id"] == str(UUID(event["correlation_id"]))

    def test_failed_delegation_is_reported(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        acl.override = error_response(503, "SERVICE_UNAVAILABLE")

        with caplog.at_level(logging.INFO, logger="paperless.search"):
            assert suggest(admin_client).status_code == 503

        [event] = backend_events(caplog)
        assert (event["backend"], event["outcome"]) == ("search-service", "failed")

    def test_local_search_reports_tantivy(
        self,
        settings: Settings,
        admin_client: APIClient,
        mocker: MockerFixture,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        settings.SEARCH_ACL = None
        mocker.patch.object(TantivyBackend, "autocomplete", return_value=["invoice"])

        with caplog.at_level(logging.INFO, logger="paperless.search"):
            assert suggest(admin_client).data == ["invoice"]

        [event] = backend_events(caplog)
        assert (event["backend"], event["operation"], event["outcome"]) == (
            "tantivy",
            "autocomplete",
            "ok",
        )
        assert "correlation_id" not in event
