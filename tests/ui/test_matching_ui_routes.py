"""Route-contract tests for the matching queue UI routes."""

from __future__ import annotations

import os
import re
import sys

import pytest

from pullbox.api.middleware import SESSION_COOKIE_NAME
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, MatchConfidence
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

    @pytest.mark.parametrize(
        "state,expected",
        [
            ("ready", "Confirm the match"),
            ("owned", "already owned"),
            ("downloading", "active download"),
            ("conflict", "ComicInfo.xml"),
            ("stale", "Reload the matching queue"),
        ],
    )
    async def test_match_review_reads_archive_without_assigning(
        self, authenticated_client, sec_db, tmp_path, state, expected
    ) -> None:  # type: ignore[no-untyped-def]
        async with sec_db() as session:
            root, _, issue, folder = await _catalog(session, tmp_path)
            number = "4" if state == "conflict" else "3"
            path = _comic(
                folder,
                "loose.cbz",
                ci=f"<Series>Harbor Lights</Series><Number>{number}</Number>",
                mi='<IDS><ID source="Metron">101</ID></IDS>',
            )
            before = path.read_bytes()
            file = await _unlinked(session, root, issue, path)
            file.has_comicinfo = False
            file.match_confidence = MatchConfidence.MEDIUM
            if state in {"owned", "downloading"}:
                issue.status = IssueStatus(state)
            await session.commit()

        page = await authenticated_client.get("/library/matching")
        revision = re.search(r'data-revision="([0-9a-f]{64})"', page.text)
        assert revision and "loose.cbz" in page.text
        assignment = await authenticated_client.get(f"/htmx/matching/assignment?file_id={file.id}")
        assert f"/library/matching?page=1#match-file-{file.id}" in assignment.text
        params = {"file_id": file.id, "revision": "0" * 64 if state == "stale" else revision[1]}
        response = await authenticated_client.get("/htmx/matching/review", params=params)
        assert response.status_code == 200
        assert expected in response.text
        assert ('data-ready="true"' in response.text) == (state == "ready")
        if state == "conflict":
            assert "issue number differs" in response.text
        if state != "stale":
            assert "ComicInfo.xml" in response.text and "MetronInfo.xml" in response.text
            assert f"#{number}" in response.text and "Metron 101" in response.text
            assert f'href="/issues/{issue.id}"' in response.text
            assert "Harbor Lights" in response.text
        async with sec_db() as session:
            saved = await session.get(LibraryFile, file.id)
            assert saved.issue_id is None and not saved.has_comicinfo
            assert (await session.get(Issue, issue.id)).status == issue.status
        assert path.read_bytes() == before

    async def test_picker_blocks_existing_primary_and_shows_linked_edition(
        self, authenticated_client, sec_db, tmp_path
    ) -> None:  # type: ignore[no-untyped-def]
        async with sec_db() as session:
            root, series, issue, folder = await _catalog(session, tmp_path)
            file = await _unlinked(session, root, issue, _comic(folder, "existing.cbz"))
            file.issue_id = issue.id
            await session.commit()
        assert "existing.cbz" not in (await authenticated_client.get("/library/matching")).text
        result = await authenticated_client.get(f"/htmx/matching/issues?series_id={series.id}")
        assert "Owned" in result.text and "Metron 101" in result.text
        assert "2026" in result.text and f'href="/issues/{issue.id}"' in result.text
        assert "data-issue-id=" not in result.text

    async def test_properties_link_to_exact_queue_page_or_assigned_copy(
        self, authenticated_client, sec_db, tmp_path, monkeypatch
    ) -> None:  # type: ignore[no-untyped-def]
        monkeypatch.setattr("pullbox.ui.matching_routes._MATCHING_PER_PAGE", 1)
        async with sec_db() as session:
            root, _, issue, folder = await _catalog(session, tmp_path)
            await _unlinked(session, root, issue, _comic(folder, "before.cbz"))
            loose = await _unlinked(session, root, issue, _comic(folder, "later.cbz"))
            copy = await _unlinked(session, root, issue, _comic(folder, "additional.cbz"))
            copy.copy_issue_id = issue.id
            copy.storage_mode = LibraryFileStorageMode.REFERENCED
            await session.commit()
        url = "/htmx/matching/assignment"
        linked = await authenticated_client.get(url, params={"file_id": copy.id})
        assert "Additional copy" in linked.text and "Referenced" in linked.text
        assert f'href="/issues/{issue.id}"' in linked.text
        unmatched = await authenticated_client.get(url, params={"file_id": loose.id})
        target = f"/library/matching?page=2#match-file-{loose.id}"
        assert target in unmatched.text
        page = await authenticated_client.get(target)
        assert "later.cbz" in page.text and "additional.cbz" not in page.text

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
