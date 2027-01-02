"""The dedicated search page stays cache-bound when opened from What's New."""
# ruff: noqa: F811 - owning fixtures are intentionally imported.

import re
from html import unescape
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from pullbox.api.v1 import issues
from pullbox.models.client import DownloadClientConfig
from pullbox.models.download import DownloadClientType
from pullbox.models.indexer import IndexerConfig, IndexerType
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.whats_new import WhatsNewReleaseCache
from pullbox.services.whats_new_grab import cache_fingerprint
from tests.api.test_whats_new_grab_api import selected_release  # noqa: F401
from tests.ui.test_whats_new_issue_state import actions_enabled  # noqa: F401

pytest_plugins = ["conftest_security"]


async def test_sparse_primary_shows_verified_issue_and_series_without_inventing_a_feed_link(
    authenticated_client, sec_db, selected_release
):
    from pullbox.core.metadata_identity import IdentityNamespace
    from tests.integration.metadata_identity.test_whats_new_issue_state import claim

    async with sec_db.begin() as session:
        row = await session.get(WhatsNewReleaseCache, selected_release.cache_id)
        issue = await session.get(Issue, selected_release.issue_id)
        await claim(session, issue, IdentityNamespace.LOCG, 8204875)
        source = {
            **row.payload["issues"][0],
            "series": {"title": "Badrock"},
            "locg_series_id": None,
        }
        row.payload = {**row.payload, "issues": [source]}
        series_id = issue.series_id
    page = await authenticated_client.get("/whats-new")
    assert f'href="/issues/{selected_release.issue_id}"' in page.text
    assert f'href="/series/{series_id}"' in page.text
    assert 'data-testid="whats-new-find-add"' not in page.text
    assert 'data-testid="whats-new-track"' not in page.text


@pytest.mark.parametrize("series_details", [True, False])
async def test_confirmed_missing_release_opens_shared_picker_only_with_series_details(
    authenticated_client, sec_db, selected_release, series_details, monkeypatch
):
    async with sec_db.begin() as session:
        if not series_details:
            row = await session.get(WhatsNewReleaseCache, selected_release.cache_id)
            row.payload = {**row.payload, "issues": [{**row.payload["issues"][0], "series": None}]}
            selected_release.fingerprint = cache_fingerprint(row.payload)
        session.add_all(
            [
                IndexerConfig(
                    name="Search",
                    indexer_type=IndexerType.NEWZNAB,
                    url="https://example.test",
                    api_key="test",
                ),
                DownloadClientConfig(
                    name="Client",
                    client_type=DownloadClientType.SABNZBD,
                    url="https://example.test",
                ),
            ]
        )
    response = await authenticated_client.get("/whats-new")
    if not series_details:
        assert response.status_code == 200
        assert 'data-testid="whats-new-local-series"' in response.text
        assert 'data-testid="whats-new-local-issue"' in response.text
        assert 'data-testid="whats-new-grab"' not in response.text
        search = AsyncMock()
        monkeypatch.setattr(issues, "_run_issue_search", search)
        result = await authenticated_client.get(
            f"/htmx/issues/{selected_release.issue_id}/search-results",
            params={"release_selection": selected_release.model_dump_json()},
        )
        assert result.status_code == 409
        search.assert_not_awaited()
        return
    assert 'data-testid="issue-search-modal"' not in response.text
    link = re.search(r'<a\b[^>]*data-testid="whats-new-grab"[^>]*>Manual search</a>', response.text)
    assert link and 'hx-boost="false"' in link[0]
    href = re.search(r'href="([^"]+)"', link[0])
    assert href
    destination = urlsplit(unescape(href[1]))
    assert destination.path == f"/issues/{selected_release.issue_id}/search"
    params = parse_qs(destination.query)
    assert params["origin"] == ["whats-new"]
    assert (
        type(selected_release).model_validate_json(params["release_selection"][0])
        == selected_release
    )


async def test_stale_search_never_contacts_sources(
    authenticated_client, selected_release, monkeypatch
):
    search = AsyncMock()
    monkeypatch.setattr(issues, "_run_issue_search", search)
    selected_release.fingerprint = "0" * 64
    response = await authenticated_client.get(
        f"/htmx/issues/{selected_release.issue_id}/search-results",
        params={"release_selection": selected_release.model_dump_json()},
    )
    assert response.status_code == 409, response.text
    search.assert_not_awaited()


async def test_issue_changed_during_source_search_is_not_rendered(
    authenticated_client, selected_release, monkeypatch
):
    async def change_issue(session, issue_id, **_kwargs):
        issue = await session.get(Issue, issue_id)
        issue.status = IssueStatus.SKIPPED
        await session.flush()
        return SimpleNamespace()

    search = AsyncMock(side_effect=change_issue)
    monkeypatch.setattr(issues, "_run_issue_search", search)
    response = await authenticated_client.get(
        f"/htmx/issues/{selected_release.issue_id}/search-results",
        params={"release_selection": selected_release.model_dump_json()},
    )
    assert response.status_code == 409, response.text
    assert "skipped" in response.text
    search.assert_awaited_once()


@pytest.mark.parametrize("route", ["dc-search-status", "dc-search-results"])
async def test_direct_connect_entrypoints_revalidate_same_context(
    authenticated_client, selected_release, route
):
    selected_release.fingerprint = "0" * 64
    response = await authenticated_client.get(
        f"/htmx/issues/{selected_release.issue_id}/{route}",
        params={"release_selection": selected_release.model_dump_json()},
    )
    assert response.status_code == 409, response.text
