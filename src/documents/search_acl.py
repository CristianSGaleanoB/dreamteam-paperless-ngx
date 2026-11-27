"""Delegation of text, title and advanced search to the Search ACL (US-038).

The ACL mirrors the Search Service candidate contract
(``search-service/docs/interfaces/search/search-api.v1.yaml``). What it returns
are candidates, never authorized results: Django keeps owning authorization.
There is no fallback to Tantivy once delegation is enabled; a failure is raised,
never turned into an empty or partial result.

Highlights stay local, and so do the other search features (more like this,
autocomplete, global search).
"""

from __future__ import annotations

import json
import logging
import ssl
import time
from typing import TYPE_CHECKING
from typing import Any
from typing import Final
from uuid import uuid4

import httpx
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.exceptions import APIException

from documents.models import Document
from documents.permissions import permitted_document_ids
from documents.search import SearchHit
from documents.search import SearchMode
from documents.search import SearchQueryError

if TYPE_CHECKING:
    from django.contrib.auth.models import User

    from documents.search import TantivyBackend
    from paperless.settings.search_acl import SearchAclSettings

logger = logging.getLogger("paperless.search_acl")

_CLIENT_ID: Final = "paperless-django-search"
_SCOPE: Final = "search.request"
_PAGE_LIMIT: Final = 1000
_MAXIMUM_RESPONSE_BYTES: Final = 1024 * 1024
# Bounds a whole traversal; the configured timeout only bounds each operation.
_TRAVERSAL_SECONDS: Final = 30
# The 400 codes the user can fix by editing the query. Any other error, an
# invalid cursor included, is a failure of the integration.
# The ACL sends a generic message, so the user-facing text comes from the code.
_QUERY_ERRORS = {
    "INVALID_QUERY": _("The search query is not supported."),
    "QUERY_TOO_LONG": _("The search query is too long."),
    "INVALID_DATE": _("Invalid date value in the search query."),
    "INVALID_NUMBER": _("Invalid number value in the search query."),
}


class SearchUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = _("Search is temporarily unavailable.")
    default_code = "search_unavailable"


class _DependencyFailure(Exception):
    """Carries a reason that is safe to log: no query, secret, token or body."""


def search_document_ids(
    backend: TantivyBackend,
    query: str,
    *,
    user: User | None,
    search_mode: SearchMode,
    sort_field: str | None = None,
    sort_reverse: bool = False,
) -> list[int]:
    """Ordered IDs matching ``query``, from the ACL or the local Tantivy index.

    Same contract as ``TantivyBackend.search_ids``: ``user`` is None for a
    superuser, and otherwise only documents the user may view are returned.
    Callers still intersect the result with their own ORM queryset, which also
    drops candidates that no longer exist.
    """
    config = settings.SEARCH_ACL
    if config is None:
        return backend.search_ids(
            query,
            user=user,
            sort_field=sort_field,
            sort_reverse=sort_reverse,
            search_mode=search_mode,
        )

    request: dict[str, Any] = {
        "mode": "ADVANCED" if search_mode is SearchMode.QUERY else search_mode.name,
        "queryText": query,
        "limit": _PAGE_LIMIT,
    }
    # Callers only pass TantivyBackend.SORTABLE_FIELDS, which the contract names
    # in upper case. Every other ordering is applied by the ORM.
    if sort_field is not None:
        request["sort"] = {
            "field": sort_field.upper(),
            "direction": "DESC" if sort_reverse else "ASC",
        }
    return _candidate_ids(config, request, user)


def _permitted(user: User, doc_ids: list[int]) -> list[int]:
    """The IDs of one page that the user may view, in the same order."""
    allowed = set(
        Document.objects.filter(pk__in=doc_ids)
        .filter(pk__in=permitted_document_ids(user))
        .values_list("pk", flat=True),
    )
    return [doc_id for doc_id in doc_ids if doc_id in allowed]


def highlight_page(
    backend: TantivyBackend,
    query: str,
    doc_ids: list[int],
    *,
    search_mode: SearchMode,
    rank_start: int,
) -> list[SearchHit]:
    """Hits for one authorized page, with highlights from the local index."""
    hits = backend.highlight_hits(
        query,
        doc_ids,
        search_mode=search_mode,
        rank_start=rank_start,
    )
    if settings.SEARCH_ACL is None:
        return hits
    # The local index need not agree with the service about what matches: a
    # document it cannot highlight must still be on the page.
    local = {hit["id"]: hit for hit in hits}
    return [
        local.get(doc_id) or SearchHit(id=doc_id, score=0.0, rank=rank, highlights={})
        for rank, doc_id in enumerate(doc_ids, start=rank_start)
    ]


def _candidate_ids(
    config: SearchAclSettings,
    request: dict[str, Any],
    user: User | None,
) -> list[int]:
    """The candidates ``user`` may view, in service order and without repeats.

    Permissions are applied page by page, so the configured maximum only counts
    documents the user can see and never reveals how many are hidden.
    """
    correlation_id = str(uuid4())
    deadline = time.monotonic() + _TRAVERSAL_SECONDS
    try:
        with httpx.Client(
            verify=ssl.create_default_context(cafile=config.ca_file),
            timeout=config.timeout_seconds,
            follow_redirects=False,
            trust_env=False,
        ) as client:
            headers = {
                "Authorization": f"Bearer {_access_token(client, config, deadline)}",
                "X-Correlation-Id": correlation_id,
            }
            seen: set[int] = set()
            visible: list[int] = []
            cursor = None
            while True:
                http_status, body = _post(
                    client,
                    f"{config.url}/api/v1/search/candidates",
                    headers=headers,
                    json=request if cursor is None else request | {"cursor": cursor},
                    deadline=deadline,
                )
                if http_status != status.HTTP_200_OK:
                    _raise_error(http_status, body)
                page, cursor = _parse_page(body)
                new = [i for i in dict.fromkeys(page) if i not in seen]
                seen.update(new)
                visible += new if user is None else _permitted(user, new)
                if len(visible) > config.maximum_candidates:
                    raise SearchQueryError(
                        "The search matched too many documents. Refine the query.",
                    )
                if cursor is None:
                    return visible
                # Guarantees that the traversal ends
                if not new:
                    raise _DependencyFailure("pagination made no progress")
    except SearchQueryError:
        raise
    except _DependencyFailure as e:
        reason = str(e)
    except (OSError, ValueError, httpx.HTTPError) as e:
        # Only the type: messages can carry URLs or response content
        reason = type(e).__name__
    logger.warning(
        "Delegated search failed: %s (correlation ID %s)",
        reason,
        correlation_id,
    )
    raise SearchUnavailable


def _post(
    client: httpx.Client,
    url: str,
    *,
    deadline: float,
    headers: dict[str, str] | None = None,
    **kwargs: Any,
) -> tuple[int, bytes]:
    """POST and read a response of bounded size within the deadline."""

    def check_deadline() -> None:
        if time.monotonic() >= deadline:
            raise _DependencyFailure("traversal deadline exceeded")

    check_deadline()
    body = bytearray()
    with client.stream(
        "POST",
        url,
        # Uncompressed, so that the size bound is the size in memory
        headers={**(headers or {}), "Accept-Encoding": "identity"},
        **kwargs,
    ) as response:
        for chunk in response.iter_raw():
            check_deadline()
            body += chunk
            if len(body) > _MAXIMUM_RESPONSE_BYTES:
                raise _DependencyFailure("response too large")
    return response.status_code, bytes(body)


def _access_token(
    client: httpx.Client,
    config: SearchAclSettings,
    deadline: float,
) -> str:
    http_status, body = _post(
        client,
        f"{config.authority}/protocol/openid-connect/token",
        deadline=deadline,
        data={
            "grant_type": "client_credentials",
            "client_id": _CLIENT_ID,
            "client_secret": config.secret_file.read_text().strip(),
            "scope": _SCOPE,
        },
    )
    if http_status != status.HTTP_200_OK:
        raise _DependencyFailure(f"token request returned {http_status}")
    payload = json.loads(body)
    token = payload.get("access_token") if isinstance(payload, dict) else None
    if not isinstance(token, str) or not token:
        raise _DependencyFailure("token response invalid")
    return token


def _raise_error(http_status: int, body: bytes) -> None:
    """Raise the user's query error, or a dependency failure for anything else."""
    if http_status == status.HTTP_400_BAD_REQUEST:
        error = json.loads(body)
        code = str(error.get("code")) if isinstance(error, dict) else ""
        if code in _QUERY_ERRORS:
            raise SearchQueryError(str(_QUERY_ERRORS[code]))
    raise _DependencyFailure(f"search returned {http_status}")


def _parse_page(body: bytes) -> tuple[list[int], str | None]:
    """The candidate IDs of a page and the cursor of the next one, if any."""
    page = json.loads(body)
    if not isinstance(page, dict):
        raise _DependencyFailure("invalid page")
    hits = page.get("hits")
    has_more = page.get("hasMore")
    cursor = page.get("nextCursor")
    if not isinstance(hits, list) or not isinstance(has_more, bool):
        raise _DependencyFailure("invalid page")
    # A cursor that contradicts hasMore would silently truncate the result
    if has_more != (cursor is not None) or not isinstance(cursor, str | None):
        raise _DependencyFailure("invalid page cursor")

    ids = [hit.get("rootDocumentId") if isinstance(hit, dict) else None for hit in hits]
    # type() rather than isinstance(): a JSON true is not a document ID
    if not all(type(doc_id) is int and 0 < doc_id < 2**63 for doc_id in ids):
        raise _DependencyFailure("invalid candidate ID")
    return ids, cursor
