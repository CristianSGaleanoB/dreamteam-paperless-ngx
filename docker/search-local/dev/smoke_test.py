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


def listed(client: httpx.Client, **params) -> list[int]:
    response = client.get("/documents/", params=params)
    response.raise_for_status()
    body = response.json()
    ids = sorted(result["id"] for result in body["results"])
    if body["count"] != len(ids):
        raise SystemExit(f"FAIL count {body['count']} differs from results {ids}")
    return ids


def bulk_download(client: httpx.Client, query: str) -> httpx.Response:
    """A bulk operation over "all documents matching the filters"."""
    return client.post(
        "/documents/bulk_download/",
        json={"all": True, "filters": {"query": query}, "content": "originals"},
    )


def selected(client: httpx.Client, query: str) -> list[str]:
    """Titles of the documents a bulk selection resolves to."""
    response = bulk_download(client, query)
    response.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        # Entries are named "<created date> <title>.txt".
        return sorted(
            name.split(" ", 1)[1].removesuffix(".txt") for name in archive.namelist()
        )


def titles(ids: list[int]) -> list[str]:
    return sorted(Document.objects.filter(pk__in=ids).values_list("title", flat=True))


def upload(client: httpx.Client, title: str, word: str, created: str) -> None:
    client.post(
        "/documents/post_document/",
        data={"title": title, "created": created},
        files={"document": (f"{title}.txt", f"{word} {title}\n", "text/plain")},
    ).raise_for_status()


def search_phase() -> None:
    word = f"smoke{uuid.uuid4().hex[:8]}"
    today = timezone.localdate().isoformat()
    admin = client_for(User.objects.get(username="admin"))
    clients = {name: client_for(smoke_user(name)) for name in ("alice", "bob")}

    # Each user owns one document created today and one created long ago.
    for name, client in clients.items():
        upload(client, f"{word}-{name}-today", word, today)
        upload(client, f"{word}-{name}-old", word, "2020-01-15")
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
            selected(client, word),
            titles(owned[name]),
        )

    alice = clients["alice"]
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
        selected(alice, word),
        titles([ids["alice-today"]]),
    )
    check(
        "the document itself still exists in Paperless",
        alice.get(f"/documents/{deleted}/").status_code,
        200,
    )


def unavailable_phase() -> None:
    alice = client_for(smoke_user("alice"))
    check(
        "list with Search stopped",
        alice.get("/documents/", params={"query": "anything"}).status_code,
        503,
    )
    check(
        "bulk selection with Search stopped",
        bulk_download(alice, "anything").status_code,
        503,
    )


if __name__ == "__main__":
    phases = {"search": search_phase, "unavailable": unavailable_phase}
    phases[sys.argv[1]]()
