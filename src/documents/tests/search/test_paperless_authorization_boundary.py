"""Paperless remains the final authorization boundary for search candidates."""

from __future__ import annotations

from unittest import mock

import pytest
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User
from guardian.shortcuts import assign_perm
from rest_framework import status
from rest_framework.test import APIClient

from documents.models import Document
from documents.search import get_backend

pytestmark = [
    pytest.mark.search,
    pytest.mark.django_db,
    pytest.mark.usefixtures("_search_index"),
]


class TestPaperlessAuthorizationBoundary:
    def test_search_response_filters_untrusted_candidates_by_paperless_permissions(
        self,
    ) -> None:
        """
        GIVEN a candidate source that returns every matching document ID
        WHEN each relationship searches through Paperless
        THEN Paperless exposes only the documents that relationship may view

        This intentionally bypasses the backend permission optimization. It
        characterizes the final ORM permission filter that remains required
        when a future Search service returns candidates.
        """
        view_document = Permission.objects.get(codename="view_document")
        owner = User.objects.create_user(username="owner")
        shared_owner = User.objects.create_user(username="shared_owner")
        direct_viewer = User.objects.create_user(username="direct_viewer")
        group_viewer = User.objects.create_user(username="group_viewer")
        stranger = User.objects.create_user(username="stranger")
        for user in (owner, direct_viewer, group_viewer, stranger):
            user.user_permissions.add(view_document)

        viewers = Group.objects.create(name="search-viewers")
        group_viewer.groups.add(viewers)

        owner_document = Document.objects.create(
            title="Owner candidate",
            content="boundary candidate",
            checksum="search-boundary-owner",
            owner=owner,
        )
        direct_document = Document.objects.create(
            title="Direct candidate",
            content="boundary candidate",
            checksum="search-boundary-direct",
            owner=shared_owner,
        )
        group_document = Document.objects.create(
            title="Group candidate",
            content="boundary candidate",
            checksum="search-boundary-group",
            owner=shared_owner,
        )
        unowned_document = Document.objects.create(
            title="Unowned candidate",
            content="boundary candidate",
            checksum="search-boundary-unowned",
        )
        assign_perm("view_document", direct_viewer, direct_document)
        assign_perm("view_document", viewers, group_document)

        backend = get_backend()
        missing_candidate_id = (
            max(
                owner_document.pk,
                direct_document.pk,
                group_document.pk,
                unowned_document.pk,
            )
            + 1
        )
        candidate_ids = [
            unowned_document.pk,
            missing_candidate_id,
            owner_document.pk,
            direct_document.pk,
            group_document.pk,
        ]
        for document in (
            owner_document,
            direct_document,
            group_document,
            unowned_document,
        ):
            backend.add_or_update(document)

        expected_ids = {
            owner: [unowned_document.pk, owner_document.pk],
            direct_viewer: [unowned_document.pk, direct_document.pk],
            group_viewer: [unowned_document.pk, group_document.pk],
            stranger: [unowned_document.pk],
        }
        client = APIClient()
        with mock.patch.object(backend, "search_ids", return_value=candidate_ids):
            for user, expected in expected_ids.items():
                client.force_authenticate(user=user)
                response = client.get("/api/documents/", {"query": "candidate"})

                assert response.status_code == status.HTTP_200_OK
                assert [item["id"] for item in response.data["results"]] == expected
