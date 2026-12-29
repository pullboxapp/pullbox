"""Route-contract tests for the matching queue UI routes."""

from __future__ import annotations

import os
import re
import sys

import pytest

from pullbox.api.middleware import SESSION_COOKIE_NAME
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.services.auth_service import AuthService
from tests.integration.metadata_identity.test_library_matching import _unlinked
from tests.integration.metadata_identity.test_rescan_identity import _catalog, _comic

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytest_plugins = ["conftest_security"]

os.environ.setdefault("PULLBOX_SECRET_KEY", "test-secret-key-for-matching-ui")


@pytest.mark.asyncio
class TestMatchingRouteContracts:
    """Verify the matching page and HTMX partials keep stable contracts."""

    async def test_matching_queue_renders_page_shell(
        self,
        authenticated_client,
    ) -> None:  # type: ignore[no-untyped-def]
        response = await authenticated_client.get("/library/matching")

        assert response.status_code == 200
        assert 'id="matching-queue-app"' in response.text
        assert "Matching Queue" in response.text
        assert "Manual matching" in response.text
        assert "No action is needed right now." in response.text
        assert "Everything in the library is matched." in response.text

    async def test_matching_series_search_requires_a_query(
        self,
        authenticated_client,
    ) -> None:  # type: ignore[no-untyped-def]
        response = await authenticated_client.get("/htmx/matching/series")

        assert response.status_code == 200
        assert 'id="matching-queue-app"' not in response.text
        assert "No series found" not in response.text

    async def test_queue_selection_round_trip(self, authenticated_client, sec_db, tmp_path) -> None:  # type: ignore[no-untyped-def]
        async with sec_db() as session:
            root, _, issue, folder = await _catalog(session, tmp_path)
            file = await _unlinked(session, root, issue, _comic(folder, "loose.cbz"))
            await session.commit()
        page = await authenticated_client.get("/library/matching")
        revision = re.search(r'data-revision="([0-9a-f]{64})"', page.text)
        assert revision and "loose.cbz" in page.text
        token = authenticated_client.cookies.get(SESSION_COOKIE_NAME)
        headers = {"X-CSRF-Token": AuthService.get_csrf_token_from_session(token) or ""}
        payload = {"library_file_id": file.id, "issue_id": issue.id, "revision": revision[1]}
        url = "/api/v1/library/match"
        matched = await authenticated_client.post(url, json=payload, headers=headers)
        assert matched.status_code == 200, matched.text
        assert matched.json()["issue_id"] == issue.id
        repeat = await authenticated_client.post(url, json=payload, headers=headers)
        assert repeat.status_code == 422
        assert "loose.cbz" not in (await authenticated_client.get("/library/matching")).text
        async with sec_db() as session:
            assert (await session.get(Issue, issue.id)).status == IssueStatus.OWNED
            assert (await session.get(LibraryFile, file.id)).issue_id == issue.id

    async def test_matching_series_search_returns_empty_result_message(
        self,
        authenticated_client,
    ) -> None:  # type: ignore[no-untyped-def]
        response = await authenticated_client.get("/htmx/matching/series?q=zz-no-series")

        assert response.status_code == 200
        assert 'id="matching-queue-app"' not in response.text
        assert 'No series found for "zz-no-series".' in response.text

    async def test_matching_issues_returns_unknown_empty_state(
        self,
        authenticated_client,
    ) -> None:  # type: ignore[no-untyped-def]
        response = await authenticated_client.get("/htmx/matching/issues?series_id=999999")

        assert response.status_code == 200
        assert 'id="matching-queue-app"' not in response.text
        assert "No issues were found for this series." in response.text
