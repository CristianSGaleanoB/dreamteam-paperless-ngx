"""Delegation of search to the Search ACL (US-038).

The ACL mirrors the Search Service contract
(``search-service/docs/interfaces/search/search-api.v1.yaml``). What it returns
are untrusted candidates, never authorized results: Django keeps owning
authorization, and checks anything it shows against the current database. There
is no fallback to Tantivy once delegation is enabled; a failure is raised, never
turned into an empty or partial result.

Every public function takes the local backend and only uses it while delegation
is disabled.
"""

from __future__ import annotations

import functools
import json
import logging
import re
import ssl
import time
from collections import Counter
from contextlib import ExitStack
from contextlib import contextmanager
from contextvars import ContextVar
from html import escape
from html import unescape
from time import perf_counter
from typing import TYPE_CHECKING
from typing import Any
from typing import Final
from uuid import uuid4

import httpx
from cachalot.api import cachalot_disabled
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ObjectDoesNotExist
from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.exceptions import APIException

from documents.models import Document
from documents.permissions import permitted_document_ids
from documents.search import SearchHit
from documents.search import SearchMode
from documents.search import SearchQueryError
from documents.search import ascii_fold
from documents.search import autocomplete_spellings
from documents.search import autocomplete_words
from documents.search import normalize_search_text
from documents.versioning import annotate_effective_content

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Collection
    from collections.abc import Iterator

    from django.contrib.auth.models import User
    from django.db.models import QuerySet

    from documents.search import TantivyBackend
    from paperless.settings.search_acl import SearchAclSettings

    # POSTs one operation of the ACL and returns its JSON object
    AclCall = Callable[[str, dict[str, Any]], dict[str, Any]]

logger = logging.getLogger("paperless.search_acl")

_CLIENT_ID: Final = "paperless-django-search"
_SCOPE: Final = "search.request"
_PAGE_LIMIT: Final = 1000
_HIGHLIGHT_LIMIT: Final = 100
# Above the ACL default of 4 MiB for Search responses, which highlights can reach,
# plus the JSON escaping the ACL adds when it re-serializes them.
_MAXIMUM_RESPONSE_BYTES: Final = 8 * 1024 * 1024
# Bounds a whole operation; the configured timeout only bounds each request.
_TRAVERSAL_SECONDS: Final = 30
# The match marks a highlight may carry. The UI styles <b>.
_MARK: Final = re.compile(r"(</?(?:em|b)>)")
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


# One structured line per search operation telling which engine served it, so
# operators can see whether the new Search Service or local Tantivy did the work.
# It carries no query, user or document data.
_events = logging.getLogger("paperless.search")
# The ACL session's correlation ID, read back by the operation that opened it.
_correlation: ContextVar[str | None] = ContextVar("search_correlation", default=None)


def _observed(operation: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Log ``search.backend.selected`` with backend, outcome and duration."""

    def decorate(function: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(function)
        def observed(*args: Any, **kwargs: Any) -> Any:
            backend = "tantivy" if settings.SEARCH_ACL is None else "search-service"
            scope = _correlation.set(None)
            started = perf_counter()
            outcome = "failed"
            try:
                result = function(*args, **kwargs)
                outcome = "ok"
                return result
            except SearchQueryError:
                outcome = "invalid_query"
                raise
            finally:
                record: dict[str, Any] = {
                    "event": "search.backend.selected",
                    "backend": backend,
                    "operation": operation,
                    "outcome": outcome,
                    "duration_ms": round((perf_counter() - started) * 1000, 1),
                }
                if (correlation_id := _correlation.get()) is not None:
                    record["correlation_id"] = correlation_id
                _correlation.reset(scope)
                _events.info(json.dumps(record, sort_keys=True))

        return observed

    return decorate


@_observed("search")
def search_document_ids(
    backend: TantivyBackend,
    query: str,
    *,
    user: User | None,
    search_mode: SearchMode,
    sort_field: str | None = None,
    sort_reverse: bool = False,
    limit: int | None = None,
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
            limit=limit,
        )

    request: dict[str, Any] = {
        "mode": _contract_mode(search_mode),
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
    return _candidate_ids(config, request, user, limit)


@_observed("similar")
def similar_document_ids(
    backend: TantivyBackend,
    seed_id: int,
    *,
    user: User | None,
    limit: int | None = None,
) -> list[int]:
    """Documents similar to ``seed_id``, best first and without the seed.

    Same contract as ``TantivyBackend.more_like_this_ids``, with ``user`` as in
    ``search_document_ids``. A seed the user may not view is never sent.
    """
    config = settings.SEARCH_ACL
    if config is None:
        return backend.more_like_this_ids(seed_id, user=user, limit=limit)
    if user is not None and not _permitted(user, [seed_id]):
        return []
    request = {
        "mode": "MORE_LIKE",
        "seedRootDocumentId": seed_id,
        "limit": _PAGE_LIMIT,
    }
    # One more than asked for, in case the seed is among the candidates
    ids = _candidate_ids(config, request, user, None if limit is None else limit + 1)
    return [doc_id for doc_id in ids if doc_id != seed_id][:limit]


@_observed("highlight")
def highlight_page(
    backend: TantivyBackend,
    query: str,
    doc_ids: list[int],
    *,
    user: User,
    search_mode: SearchMode,
    rank_start: int,
) -> list[SearchHit]:
    """Hits for one page of documents ``user`` has been authorized to view.

    When delegated, access is checked again after the call, and a fragment is
    only shown if the document still contains its text.
    """
    config = settings.SEARCH_ACL
    if config is None:
        return backend.highlight_hits(
            query,
            doc_ids,
            search_mode=search_mode,
            rank_start=rank_start,
        )
    request = {"mode": _contract_mode(search_mode), "queryText": query}
    fragments = _highlight_fragments(config, request, doc_ids) if doc_ids else {}
    current = {
        document.pk: document
        for document in annotate_effective_content(
            _viewable(user, doc_ids),
        ).prefetch_related("notes")
    }
    return [
        SearchHit(
            id=doc_id,
            score=0.0,
            rank=rank,
            highlights=_current_highlights(current[doc_id], fragments.get(doc_id, {})),
        )
        for rank, doc_id in enumerate(doc_ids, start=rank_start)
        if doc_id in current
    ]


@_observed("autocomplete")
def autocomplete(
    backend: TantivyBackend,
    term: str,
    limit: int,
    user: User,
) -> list[str]:
    """Words starting with ``term``, as ``TantivyBackend.autocomplete``.

    Count current support until exhaustion or a strictly smaller upper bound.
    Revalidate all examined frequencies before applying the public limit.
    """
    config = settings.SEARCH_ACL
    if config is None:
        return backend.autocomplete(term, limit, user)
    prefix = ascii_fold(term.lower())
    if not prefix:
        return []
    deadline = time.monotonic() + config.autocomplete_seconds

    def fresh_user() -> User:
        try:
            current = get_user_model()._default_manager.get(pk=user.pk)
        except ObjectDoesNotExist:
            raise _DependencyFailure("autocomplete viewer changed") from None
        if not current.is_active or not current.has_perm("documents.view_document"):
            raise _DependencyFailure("autocomplete viewer changed")
        return current

    terms: dict[str, set[int]] = {}
    seen_terms: set[str] = set()
    previous: tuple[int, str] | None = None
    root_references = 0

    def check_deadline() -> None:
        if time.monotonic() >= deadline:
            raise _DependencyFailure("autocomplete deadline exceeded")

    def parse_term(item: Any) -> tuple[str, str, int]:
        nonlocal previous
        check_deadline()
        word, token = _suggestion(item)
        count = _positive_int(item.get("documentCount"), "documentCount")
        if not word.startswith(prefix) or word in seen_terms:
            raise _DependencyFailure("invalid suggestion ordering")
        if previous is not None and (
            count > previous[0] or (count == previous[0] and word <= previous[1])
        ):
            raise _DependencyFailure("invalid suggestion ordering")
        seen_terms.add(word)
        if len(seen_terms) > config.autocomplete_terms:
            raise _DependencyFailure("autocomplete term budget exceeded")
        previous = (count, word)
        return word, token, count

    def parse_root(value: Any) -> int:
        nonlocal root_references
        check_deadline()
        root_references += 1
        if root_references > config.autocomplete_roots:
            raise _DependencyFailure("autocomplete root budget exceeded")
        return _document_id(value)

    provisional: dict[str, int] = {}

    def finish(bound: int) -> list[str]:
        # Include all indexed references, even roots that did not initially qualify.
        by_root: dict[int, set[str]] = {}
        for word, roots in terms.items():
            for root in roots:
                by_root.setdefault(root, set()).add(word)
        current = fresh_user()
        if _viewer(current) != viewer:
            raise _DependencyFailure("autocomplete viewer changed")
        counts = dict.fromkeys(terms, 0)
        ids = list(by_root)
        for start in range(0, len(ids), _PAGE_LIMIT):
            check_deadline()
            for root, vocabulary in _current_words(
                current,
                ids[start : start + _PAGE_LIMIT],
            ):
                for word in by_root[root].intersection(vocabulary):
                    counts[word] += 1
                check_deadline()
        if counts != provisional or _viewer(fresh_user()) != viewer:
            raise _DependencyFailure("autocomplete state changed")
        result = sorted(
            (word for word in counts if counts[word]),
            key=lambda word: (-counts[word], word),
        )[:limit]
        if bound and (len(result) < limit or counts[result[-1]] <= bound):
            raise _DependencyFailure("autocomplete ranking changed")
        check_deadline()
        return _written_forms(current, result, by_root, check_deadline)

    with (
        _acl_session(
            config,
            deadline=deadline,
            maximum_calls=config.autocomplete_calls,
        ) as call,
        ExitStack() as reads,
    ):
        # Cachalot restores its thread-local flag after a normal context exit.
        # Run that cleanup even when validation raises inside this request.
        if settings.CACHALOT_ENABLED:
            cache_scope = ExitStack()
            cache_scope.enter_context(cachalot_disabled())
            reads.callback(cache_scope.close)
        current = fresh_user()
        viewer = _viewer(current)
        request = {"prefix": prefix, "limit": 100, "viewer": viewer}
        for body, candidates in _pages(
            call,
            "suggestions",
            request,
            "suggestions",
            parse_term,
            echo=("sessionToken",),
        ):
            session = _string(body, "sessionToken")
            for word, token, indexed_count in candidates:
                if (
                    sum(count > indexed_count for count in provisional.values())
                    >= limit
                ):
                    return finish(indexed_count)
                roots: set[int] = set()
                support = {
                    "sessionToken": session,
                    "termToken": token,
                    "limit": _PAGE_LIMIT,
                }
                for _page, ids in _pages(
                    call,
                    "suggestions/supporting-documents",
                    support,
                    "rootDocumentIds",
                    parse_root,
                ):
                    roots.update(ids)
                    check_deadline()
                if len(roots) != indexed_count:
                    raise _DependencyFailure("inconsistent suggestion support")
                terms[word] = roots
                frequency = 0
                ids = list(roots)
                for start in range(0, len(ids), _PAGE_LIMIT):
                    check_deadline()
                    for _, vocabulary in _current_words(
                        current,
                        ids[start : start + _PAGE_LIMIT],
                    ):
                        frequency += word in vocabulary
                        check_deadline()
                provisional[word] = frequency
        return finish(0)


def _contract_mode(search_mode: SearchMode) -> str:
    return "ADVANCED" if search_mode is SearchMode.QUERY else search_mode.name


def _viewable(user: User, doc_ids: Collection[int]) -> QuerySet[Document]:
    """The documents among ``doc_ids`` that ``user`` may view right now."""
    return Document.objects.filter(pk__in=doc_ids).filter(
        pk__in=permitted_document_ids(user),
    )


def _permitted(user: User, doc_ids: list[int]) -> list[int]:
    """The IDs of one page that the user may view, in the same order."""
    allowed = set(_viewable(user, doc_ids).values_list("pk", flat=True))
    return [doc_id for doc_id in doc_ids if doc_id in allowed]


def _candidate_ids(
    config: SearchAclSettings,
    request: dict[str, Any],
    user: User | None,
    limit: int | None = None,
) -> list[int]:
    """The candidates ``user`` may view, in service order and without repeats.

    Permissions are applied page by page, so the configured maximum only counts
    documents the user can see and never reveals how many are hidden. With a
    ``limit``, the traversal stops as soon as it has that many.
    """
    visible: list[int] = []
    with _acl_session(config) as call:
        for _body, new in _pages(call, "candidates", request, "hits", _hit_id):
            visible += new if user is None else _permitted(user, new)
            if limit is not None and len(visible) >= limit:
                return visible[:limit]
            if len(visible) > config.maximum_candidates:
                raise SearchQueryError(
                    "The search matched too many documents. Refine the query.",
                )
    return visible


def _highlight_fragments(
    config: SearchAclSettings,
    request: dict[str, Any],
    doc_ids: list[int],
) -> dict[int, dict[str, str]]:
    """The service's fragments for ``doc_ids``, by document and field."""
    unique = list(dict.fromkeys(doc_ids))
    fragments: dict[int, dict[str, str]] = {}
    with _acl_session(config) as call:
        for start in range(0, len(unique), _HIGHLIGHT_LIMIT):
            batch = unique[start : start + _HIGHLIGHT_LIMIT]
            hits = call("highlights", request | {"rootDocumentIds": batch}).get("hits")
            if not isinstance(hits, list):
                raise _DependencyFailure("invalid highlights")
            for hit in hits:
                doc_id = _hit_id(hit)
                fields = hit.get("highlights")
                if not isinstance(fields, dict) or not all(
                    isinstance(value, str) for value in fields.values()
                ):
                    raise _DependencyFailure("invalid highlights")
                fragments[doc_id] = fields
    return fragments


def _current_highlights(
    document: Document,
    fields: dict[str, str],
) -> dict[str, str]:
    """The fragments whose text the document still has, safe to render as HTML."""

    def collapsed(text: str) -> str:
        return " ".join(normalize_search_text(text).split())

    sources = {
        "content": document.get_effective_content() or "",
        "notes": " ".join(note.note for note in document.notes.all()),
    }
    highlights = {}
    for name, source in sources.items():
        # Text at even positions, match marks at odd ones
        parts = _MARK.split(fields.get(name, ""))
        parts[::2] = [unescape(part) for part in parts[::2]]
        text = collapsed("".join(parts[::2]))
        if text and text in collapsed(source):
            highlights[name] = "".join(
                ("</b>" if part[1] == "/" else "<b>") if index % 2 else escape(part)
                for index, part in enumerate(parts)
            )
    return highlights


def _viewer(user: User) -> dict[str, Any]:
    """Who Search may count documents for, as ``build_permission_filter``."""
    if user.is_superuser:
        return {"unrestricted": True}
    groups = list(user.groups.order_by("pk").values_list("pk", flat=True)[:1001])
    if len(groups) > 1000:
        raise _DependencyFailure("autocomplete viewer exceeds group limit")
    return {"userId": user.pk, "groupIds": groups}


def _current_words(
    user: User,
    doc_ids: Collection[int],
) -> Iterator[tuple[int, set[str]]]:
    """The words of each root document among ``doc_ids`` the user may view now."""
    for document, content in _root_documents(user, doc_ids):
        yield document.pk, autocomplete_words(document, content)


def _root_documents(
    user: User,
    doc_ids: Collection[int],
) -> Iterator[tuple[Document, str]]:
    """Each root document among ``doc_ids`` the user may view now, with its effective content."""
    documents = (
        annotate_effective_content(
            _viewable(user, doc_ids).filter(root_document__isnull=True),
        )
        .select_related("correspondent", "document_type")
        .prefetch_related("tags")
    )
    # Small chunks: a caller stops at the first document that has its word
    for document in documents.iterator(chunk_size=20):
        yield document, document.get_effective_content() or ""


# Supporting documents read per suggestion to find how its word is written.
_SPELLING_ROOTS = 3


def _written_forms(
    user: User,
    words: list[str],
    by_root: dict[int, set[str]],
    check_deadline: Callable[[], None],
) -> list[str]:
    """Show each folded suggestion as the user's visible documents write it.

    Ranking, validation and matching stay on the folded word; only the shown text
    changes, so ``niñ`` and ``nin`` both suggest ``niño``. The spelling used by most
    of a few supporting documents wins, a tie keeps the accented form, and a word
    with no visible spelling is shown folded.
    """
    remaining = dict.fromkeys(words, _SPELLING_ROOTS)
    wanted: dict[int, set[str]] = {}
    for root in sorted(by_root):
        needed = {word for word in by_root[root] if remaining.get(word)}
        if needed:
            wanted[root] = needed
            for word in needed:
                remaining[word] -= 1
        if not any(remaining.values()):
            break
    votes: dict[str, Counter[str]] = {word: Counter() for word in words}
    for document, content in _root_documents(user, list(wanted)):
        check_deadline()
        for word, spellings in autocomplete_spellings(
            document,
            content,
            wanted[document.pk],
        ).items():
            votes[word].update(spellings)
    return [
        min(
            votes[word],
            key=lambda spelling: (-votes[word][spelling], spelling.isascii(), spelling),
        )
        if votes[word]
        else word
        for word in words
    ]


@contextmanager
def _acl_session(
    config: SearchAclSettings,
    *,
    deadline: float | None = None,
    maximum_calls: int | None = None,
) -> Iterator[AclCall]:
    """Authenticated ACL calls sharing one correlation ID and one deadline.

    Whatever fails while the session is open ends as ``SearchUnavailable``,
    except an error the user can fix by editing the query.
    """
    correlation_id = str(uuid4())
    _correlation.set(correlation_id)
    deadline = (
        deadline if deadline is not None else time.monotonic() + _TRAVERSAL_SECONDS
    )
    calls = 0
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

            def call(operation: str, request: dict[str, Any]) -> dict[str, Any]:
                nonlocal calls
                calls += 1
                if maximum_calls is not None and calls > maximum_calls:
                    raise _DependencyFailure("autocomplete call budget exceeded")
                http_status, body = _post(
                    client,
                    f"{config.url}/api/v1/search/{operation}",
                    headers=headers,
                    json=request,
                    deadline=deadline,
                )
                if http_status != status.HTTP_200_OK:
                    _raise_error(http_status, body)
                payload = json.loads(body)
                if not isinstance(payload, dict):
                    raise _DependencyFailure("invalid response")
                return payload

            yield call
        return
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
    raise SearchUnavailable from None


def _pages(
    call: AclCall,
    operation: str,
    request: dict[str, Any],
    field: str,
    parse: Callable[[Any], Any],
    *,
    echo: tuple[str, ...] = (),
) -> Iterator[tuple[dict[str, Any], list[Any]]]:
    """Each page of ``operation`` with its items not seen on an earlier one.

    ``echo`` names response fields a continuation request has to repeat.
    """
    seen: set[Any] = set()
    continuation: dict[str, Any] = {}
    while True:
        body = call(operation, request | continuation)
        items = body.get(field)
        has_more = body.get("hasMore")
        cursor = body.get("nextCursor")
        if not isinstance(items, list) or not isinstance(has_more, bool):
            raise _DependencyFailure("invalid page")
        # A cursor that contradicts hasMore would silently truncate the result
        if has_more != (cursor is not None) or not isinstance(cursor, str | None):
            raise _DependencyFailure("invalid page cursor")
        new = [item for item in dict.fromkeys(map(parse, items)) if item not in seen]
        seen.update(new)
        yield body, new
        if cursor is None:
            return
        # Guarantees that the traversal ends
        if not new:
            raise _DependencyFailure("pagination made no progress")
        continuation = {"cursor": cursor} | {name: _string(body, name) for name in echo}


def _positive_int(value: Any, name: str) -> int:
    # type() rather than isinstance(): a JSON true is not a number here
    if type(value) is not int or not 0 < value < 2**63:
        raise _DependencyFailure(f"invalid {name}")
    return value


def _document_id(value: Any) -> int:
    return _positive_int(value, "candidate ID")


def _hit_id(hit: Any) -> int:
    return _document_id(hit.get("rootDocumentId") if isinstance(hit, dict) else None)


def _string(payload: Any, name: str) -> str:
    value = payload.get(name) if isinstance(payload, dict) else None
    if not isinstance(value, str) or not value:
        raise _DependencyFailure(f"invalid {name}")
    return value


def _suggestion(item: Any) -> tuple[str, str]:
    term, token = _string(item, "term"), _string(item, "termToken")
    # The order relies on it, and only a permission-aware Search sends it
    _positive_int(item.get("documentCount"), "documentCount")
    return term, token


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
        timeout=min(
            client.timeout.connect or 30.0,
            max(0.001, deadline - time.monotonic()),
        ),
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
    return _string(json.loads(body), "access_token")


def _raise_error(http_status: int, body: bytes) -> None:
    """Raise the user's query error, or a dependency failure for anything else."""
    if http_status == status.HTTP_400_BAD_REQUEST:
        error = json.loads(body)
        code = str(error.get("code")) if isinstance(error, dict) else ""
        if code in _QUERY_ERRORS:
            raise SearchQueryError(str(_QUERY_ERRORS[code]))
    raise _DependencyFailure(f"search returned {http_status}")
