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
from django.contrib.auth.models import Permission
from guardian.shortcuts import assign_perm
from rest_framework import status
from rest_framework.test import APIClient

from documents.search import SearchMode
from documents.search import TantivyBackend
from documents.search import get_backend
from documents.search_acl import search_document_ids
from documents.tests.factories import DocumentFactory
from documents.tests.factories import DocumentTypeFactory
from documents.tests.factories import UserFactory
from paperless.settings.search_acl import SearchAclSettings

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import Settings
    from pytest_httpx import HTTPXMock
    from pytest_mock import MockerFixture

    from documents.models import Document

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("_search_index")]

SECRET = "client-secret-value"
TOKEN = "access-token-value"
TOKEN_URL = "https://keycloak.test/realms/paperless/protocol/openid-connect/token"
CANDIDATES_URL = "https://acl.test/api/v1/search/candidates"


class FakeAcl:
    """The token endpoint and the ACL candidate route behind pytest-httpx."""

    def __init__(self) -> None:
        self.pages: list[list[int]] = [[]]
        self.override: httpx.Response | Exception | None = None
        self.token_override: httpx.Response | None = None
        self.token_requests: list[httpx.Request] = []
        self.requests: list[httpx.Request] = []

    @property
    def bodies(self) -> list[dict]:
        return [json.loads(request.content) for request in self.requests]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            self.token_requests.append(request)
            return self.token_override or httpx.Response(
                200,
                json={"access_token": TOKEN, "token_type": "Bearer"},
            )
        assert str(request.url) == CANDIDATES_URL
        self.requests.append(request)
        if isinstance(self.override, Exception):
            raise self.override
        if self.override is not None:
            return self.override
        cursor = json.loads(request.content).get("cursor")
        index = int(cursor.removeprefix("page-")) if cursor else 0
        has_more = index + 1 < len(self.pages)
        return page_response(
            self.pages[index],
            f"page-{index + 1}" if has_more else None,
        )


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
        assert len(acl.token_requests) == 1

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
    "oversized": broken_page(b" " * (1024 * 1024 + 1)),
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


class TestHighlights:
    def test_local_highlights_are_added_without_dropping_unmatched_candidates(
        self,
        acl: FakeAcl,
        admin_client: APIClient,
    ) -> None:
        indexed = DocumentFactory.create(content="a quarterly invoice")
        get_backend().add_or_update(indexed)
        not_indexed = DocumentFactory.create(content="invoice not yet indexed")
        acl.pages = [[not_indexed.pk, indexed.pk]]

        response = admin_client.get("/api/documents/", {"text": "invoice"})

        assert listed_ids(response) == [not_indexed.pk, indexed.pk]
        first, second = (r["__search_hit__"] for r in response.data["results"])
        assert (first["rank"], first["highlights"]) == (1, "")
        assert second["rank"] == 2
        assert "invoice" in second["highlights"]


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
        assert set_type_mock.call_args.args[0] == [indexed_document.pk]
        assert httpx_mock.get_requests() == []

    def test_other_search_features_stay_on_tantivy(
        self,
        acl_settings: SearchAclSettings,
        httpx_mock: HTTPXMock,
        admin_client: APIClient,
        indexed_document: Document,
        set_type_mock,
    ) -> None:
        similar = admin_client.get(
            "/api/documents/",
            {"more_like_id": indexed_document.pk},
        )
        global_search = admin_client.get("/api/search/", {"query": "invoice"})
        autocomplete = admin_client.get(
            "/api/search/autocomplete/",
            {"term": "inv"},
        )
        edit = bulk_edit(admin_client, {"more_like_id": indexed_document.pk})

        assert similar.status_code == status.HTTP_200_OK
        assert [d["id"] for d in global_search.data["documents"]] == [
            indexed_document.pk,
        ]
        assert "invoice" in autocomplete.data
        assert edit.status_code == status.HTTP_200_OK
        assert httpx_mock.get_requests() == []
