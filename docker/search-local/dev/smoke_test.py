# ruff: noqa: INP001, T201 - standalone development script
"""End-to-end smoke test, run by "bash stack.sh smoke" inside Paperless.

Users and tokens are prepared with the ORM; every search, selection and upload
goes through the public Paperless API.

    smoke_test.py search        with the whole stack running
    smoke_test.py unavailable   with Search Service stopped
"""

import io
import sys
import time
import uuid
import zipfile

# isort: off
# Importing the seed also configures Django, so it must stay first.
from seed_search_events import publish_deletes
from seed_search_events import publish_upserts
# isort: on

import httpx
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User
from django.utils import timezone
from rest_framework.authtoken.models import Token

from documents.models import Document

_API = "http://localhost:8000/api"
_SEARCH_PARAMS = ("query", "text", "title_search")


def check(label: str, actual, expected) -> None:
    if actual != expected:
        raise SystemExit(f"FAIL {label}: expected {expected!r}, got {actual!r}")
    print(f"PASS {label}: {actual}")


def wait_for(label: str, read, expected, timeout: float = 120):
    """Polls an asynchronous effect, then checks it."""
    deadline = time.monotonic() + timeout
    while (actual := read()) != expected and time.monotonic() < deadline:
        time.sleep(1)
    check(label, actual, expected)


def client_for(user: User) -> httpx.Client:
    token, _ = Token.objects.get_or_create(user=user)
    return httpx.Client(
        base_url=_API,
        headers={"Authorization": f"Token {token.key}"},
        timeout=60,
    )


def smoke_user(name: str) -> User:
    user, _ = User.objects.get_or_create(username=f"smoke-{name}")
    user.user_permissions.set(
        Permission.objects.filter(codename__in=["view_document", "add_document"]),
    )
    return user


def document_list(client: httpx.Client, **params) -> httpx.Response:
    # One page holds everything, including similar documents of earlier runs.
    return client.get("/documents/", params={"page_size": 1000, **params})


def results(client: httpx.Client, **params) -> list[dict]:
    response = document_list(client, **params)
    response.raise_for_status()
    body = response.json()
    if body["count"] != len(body["results"]):
        raise SystemExit(f"FAIL count {body['count']} differs from {body['results']}")
    return body["results"]


def listed(client: httpx.Client, **params) -> list[int]:
    return sorted(result["id"] for result in results(client, **params))


def highlighted(client: httpx.Client, word: str, param: str) -> list[int]:
    """IDs of the results whose content highlight marks ``word``."""
    return sorted(
        result["id"]
        for result in results(client, **{param: word})
        if f"<b>{word}</b>" in result["__search_hit__"]["highlights"]
    )


def global_search(client: httpx.Client, query: str) -> httpx.Response:
    return client.get("/search/", params={"query": query})


def global_documents(client: httpx.Client, query: str) -> list[int]:
    response = global_search(client, query)
    response.raise_for_status()
    return sorted(document["id"] for document in response.json()["documents"])


def autocomplete(
    client: httpx.Client,
    term: str,
    limit: int | None = None,
) -> httpx.Response:
    params = {"term": term}
    if limit is not None:
        params["limit"] = str(limit)
    return client.get("/search/autocomplete/", params=params)


def completions(
    client: httpx.Client,
    term: str,
    limit: int | None = None,
) -> list[str]:
    response = autocomplete(client, term, limit)
    response.raise_for_status()
    return response.json()


def bulk_download(client: httpx.Client, **filters) -> httpx.Response:
    """A bulk operation over "all documents matching the filters"."""
    return client.post(
        "/documents/bulk_download/",
        json={"all": True, "filters": filters, "content": "originals"},
    )


def selected(client: httpx.Client, **filters) -> list[str]:
    """Titles of the documents a bulk selection resolves to."""
    response = bulk_download(client, **filters)
    response.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        # Entries are named "<created date> <title>.txt".
        return sorted(
            name.split(" ", 1)[1].removesuffix(".txt") for name in archive.namelist()
        )


def titles(ids: list[int]) -> list[str]:
    return sorted(Document.objects.filter(pk__in=ids).values_list("title", flat=True))


def upload(client: httpx.Client, title: str, words: str, created: str) -> None:
    client.post(
        "/documents/post_document/",
        data={"title": title, "created": created},
        files={"document": (f"{title}.txt", f"{words} {title}\n", "text/plain")},
    ).raise_for_status()


def owners(document_ids: list[int]) -> set[str]:
    documents = Document.objects.filter(pk__in=document_ids)
    return set(documents.values_list("owner__username", flat=True))


def grant_view(
    admin: httpx.Client,
    document_id: int,
    users: list[int] | None = None,
    groups: list[int] | None = None,
) -> None:
    """Replaces who, besides the owner, may view the document."""
    permissions = {
        "view": {"users": users or [], "groups": groups or []},
        "change": {"users": [], "groups": []},
    }
    admin.patch(
        f"/documents/{document_id}/",
        json={"set_permissions": permissions},
    ).raise_for_status()


def check_isolation(admin: httpx.Client, clients: dict, word: str, ids: dict) -> None:
    """Highlights, global search, autocomplete and similar documents per user."""
    for name, other in (("alice", "bob"), ("bob", "alice")):
        client = clients[name]
        own = sorted([ids[f"{name}-today"], ids[f"{name}-old"]])
        for param in ("text", "query"):
            check(
                f"{name} ?{param}= highlights the match in own documents",
                highlighted(client, word, param),
                own,
            )
        check(
            f"{name} global search returns only own documents",
            global_documents(client, word),
            own,
        )
        check(
            f"{name} global search finds nothing for a word only {other} has",
            global_documents(client, f"{word}{other}"),
            [],
        )
        check(
            f"{name} autocomplete suggests own terms only",
            completions(client, word),
            [word, f"{word}{name}"],
        )
        check(
            f"{name} autocomplete never suggests the term only {other} has",
            completions(client, f"{word}{other}"),
            [],
        )
    check(
        "superuser autocomplete has the private terms of both users",
        completions(admin, word),
        [word, f"{word}alice", f"{word}bob"],
    )

    alice, seed = clients["alice"], ids["alice-today"]
    from_bob = {ids["bob-today"], ids["bob-old"]}
    check(
        "superuser more_like_id reaches the documents of the other user",
        sorted(from_bob & set(listed(admin, more_like_id=seed))),
        sorted(from_bob),
    )
    similar = listed(alice, more_like_id=seed)
    check(
        "alice more_like_id returns only permitted documents",
        owners(similar),
        {"smoke-alice"},
    )
    check(
        "alice more_like_id has the other own document and not the seed",
        sorted({seed, ids["alice-old"]} & set(similar)),
        [ids["alice-old"]],
    )
    check(
        "alice bulk selection with more_like_id matches the permitted list",
        selected(alice, more_like_id=seed),
        titles(similar),
    )
    for label, send in (("list", document_list), ("bulk selection", bulk_download)):
        check(
            f"alice {label} refuses a more_like_id seed she cannot view",
            send(alice, more_like_id=ids["bob-today"]).status_code,
            403,
        )


def exposure(client: httpx.Client, word: str, seed: int, other: int) -> dict:
    """Which search paths reveal document ``other``, one that has ``word``.

    As a similarity seed the answer is the status code: 200 or 403.
    """
    [title] = titles([other])
    return {
        "list": other in listed(client, text=word),
        "highlights": other in highlighted(client, word, "text"),
        "global search": other in global_documents(client, word),
        "autocomplete": word in completions(client, word),
        "more_like_id": other in listed(client, more_like_id=seed),
        "as more_like_id seed": document_list(client, more_like_id=other).status_code,
        "bulk selection": title in selected(client, text=word),
        "bulk more_like_id": title in selected(client, more_like_id=seed),
    }


def check_sharing(
    admin: httpx.Client,
    alice: httpx.Client,
    word: str,
    ids: dict,
) -> None:
    """Sharing with a user or a group, then revoking, on every search path."""
    alice_user = User.objects.get(username="smoke-alice")
    group, _ = Group.objects.get_or_create(name="smoke-group")
    alice_user.groups.add(group)
    private = f"{word}bob"
    # Search keeps the viewers of the last publication, so each case needs its
    # own document: only publishing it can make its word reach alice.
    for target, name, grant in (
        ("user", "bob-today", {"users": [alice_user.pk]}),
        ("group", "bob-old", {"groups": [group.pk]}),
    ):
        grant_view(admin, ids[name], **grant)
        publish_upserts(Document.objects.filter(pk=ids[name]))
        wait_for(
            f"a document shared with a {target} gets its word suggested to alice",
            lambda: completions(alice, private),
            [private],
        )
        for label, visible in (
            (f"sharing with a {target} shows the document", True),
            # Nothing is republished: Paperless applies the revocation itself
            (f"revoking from the {target} removes the document", False),
        ):
            if not visible:
                grant_view(admin, ids[name])
            revealed = exposure(alice, private, ids["alice-today"], ids[name])
            expected = dict.fromkeys(revealed, visible)
            expected["as more_like_id seed"] = 200 if visible else 403
            check(f"{label} on every path", revealed, expected)


def search_phase() -> None:
    word = f"smoke{uuid.uuid4().hex[:8]}"
    today = timezone.localdate().isoformat()
    admin = client_for(User.objects.get(username="admin"))
    clients = {name: client_for(smoke_user(name)) for name in ("alice", "bob")}

    # Each user owns one document created today and one created long ago.
    for name, client in clients.items():
        # The second word is one that only this user's documents have.
        words = f"{word} {word}{name}"
        upload(client, f"{word}-{name}-today", words, today)
        upload(client, f"{word}-{name}-old", words, "2020-01-15")
    documents = Document.objects.filter(title__startswith=word)
    wait_for("uploads consumed by Paperless", documents.count, 4)

    ids = {doc.title.removeprefix(f"{word}-"): doc.pk for doc in documents}
    owned = {
        name: sorted([ids[f"{name}-today"], ids[f"{name}-old"]]) for name in clients
    }
    check(
        "nothing is searchable before publishing (so the local index is not used)",
        listed(admin, query=word),
        [],
    )

    publish_upserts(documents)
    wait_for(
        "superuser sees the candidates of both users",
        lambda: listed(admin, query=word),
        sorted(ids.values()),
    )
    for name, client in clients.items():
        for param in _SEARCH_PARAMS:
            check(
                f"{name} list ?{param}= returns only own documents",
                listed(client, **{param: word}),
                owned[name],
            )
        check(
            f"{name} bulk selection returns only own documents",
            selected(client, query=word),
            titles(owned[name]),
        )

    check_isolation(admin, clients, word, ids)
    alice = clients["alice"]
    check_sharing(admin, alice, word, ids)
    check(
        "relative date query 'created:today'",
        listed(alice, query=f"{word} created:today"),
        [ids["alice-today"]],
    )

    deleted = ids["alice-old"]
    publish_deletes([deleted])
    wait_for(
        "deleted event removes the result from the list",
        lambda: listed(alice, query=word),
        [ids["alice-today"]],
    )
    check(
        "deleted event removes it from bulk selection",
        selected(alice, query=word),
        titles([ids["alice-today"]]),
    )
    check(
        "the document itself still exists in Paperless",
        alice.get(f"/documents/{deleted}/").status_code,
        200,
    )


def ranking_phase() -> None:
    """Verify authorized ranking despite stale indexed permissions."""
    prefix = f"rank{uuid.uuid4().hex[:8]}"
    alpha = f"{prefix}alpha"
    beta = f"{prefix}beta"
    today = timezone.localdate().isoformat()

    alice_user = smoke_user("alice")
    bob_user = smoke_user("bob")

    with (
        client_for(User.objects.get(username="admin")) as admin,
        client_for(alice_user) as alice,
        client_for(bob_user) as bob,
    ):
        fixtures = (
            (alice, "alpha-one", alpha),
            (bob, "alpha-two", alpha),
            (bob, "alpha-three", alpha),
            (alice, "beta-one", beta),
            (alice, "beta-two", beta),
        )

        # Titles must not introduce additional terms matching the prefix.
        title_prefix = f"fixture-{uuid.uuid4().hex}"

        for client, name, word in fixtures:
            upload(
                client,
                f"{title_prefix}-{name}",
                word,
                today,
            )

        documents = Document.objects.filter(
            title__startswith=title_prefix,
        )

        wait_for(
            "ranking fixtures consumed by Paperless",
            documents.count,
            5,
        )

        ids = {doc.title.removeprefix(f"{title_prefix}-"): doc.pk for doc in documents}

        shared = [
            ids["alpha-two"],
            ids["alpha-three"],
        ]

        for document_id in shared:
            grant_view(
                admin,
                document_id,
                users=[alice_user.pk],
            )

        check(
            "ranking fixtures published",
            publish_upserts(documents),
            5,
        )

        wait_for(
            "all alpha roots indexed and visible to Alice",
            lambda: listed(alice, text=alpha),
            sorted(
                [
                    ids["alpha-one"],
                    ids["alpha-two"],
                    ids["alpha-three"],
                ],
            ),
        )

        wait_for(
            "all beta roots indexed and visible to Alice",
            lambda: listed(alice, text=beta),
            sorted(
                [
                    ids["beta-one"],
                    ids["beta-two"],
                ],
            ),
        )

        check(
            "initial authorized ranking",
            completions(alice, prefix, limit=2),
            [alpha, beta],
        )

        check(
            "initial top-1 suggestion",
            completions(alice, prefix, limit=1),
            [alpha],
        )

        # Deliberately leave the indexed permission projection stale.
        for document_id in shared:
            grant_view(admin, document_id)

        check(
            "Alice retains exactly one authorized alpha root",
            listed(alice, text=alpha),
            [ids["alpha-one"]],
        )

        check(
            "Alice retains both authorized beta roots",
            listed(alice, text=beta),
            sorted(
                [
                    ids["beta-one"],
                    ids["beta-two"],
                ],
            ),
        )

        check(
            "authorized frequencies reorder both suggestions",
            completions(alice, prefix, limit=2),
            [beta, alpha],
        )

        check(
            "top-1 uses authorized rather than indexed frequency",
            completions(alice, prefix, limit=1),
            [beta],
        )

        check(
            "superuser retains the original ranking",
            completions(admin, prefix, limit=2),
            [alpha, beta],
        )

    print(f"RANKING_PREFIX={prefix}")


def routing_phase() -> None:
    """Verify authorized results under the selected search backend."""
    prefix = sys.argv[2]
    alpha = f"{prefix}alpha"
    beta = f"{prefix}beta"

    with client_for(smoke_user("alice")) as alice:
        check(
            "routing returns one authorized alpha document",
            len(listed(alice, text=alpha)),
            1,
        )

        check(
            "routing returns two authorized beta documents",
            len(listed(alice, text=beta)),
            2,
        )

        check(
            "routing preserves authorized autocomplete",
            completions(alice, prefix, limit=2),
            [beta, alpha],
        )


def unavailable_phase() -> None:
    user = smoke_user("alice")
    alice = client_for(user)
    # A seed alice may view, left by the search phase.
    seed = Document.objects.filter(owner=user).latest("pk").pk
    # Highlights are part of the text and query lists.
    responses = {
        "list": document_list(alice, query="anything"),
        "text list with highlights": document_list(alice, text="anything"),
        "global search": global_search(alice, "anything"),
        "autocomplete": autocomplete(alice, "any"),
        "more_like_id list": document_list(alice, more_like_id=seed),
        "bulk selection": bulk_download(alice, query="anything"),
        "bulk selection with more_like_id": bulk_download(alice, more_like_id=seed),
    }
    for label, response in responses.items():
        check(f"{label} with Search stopped", response.status_code, 503)


if __name__ == "__main__":
    phases = {
        "search": search_phase,
        "unavailable": unavailable_phase,
        "ranking": ranking_phase,
        "routing": routing_phase,
    }
    phases[sys.argv[1]]()
