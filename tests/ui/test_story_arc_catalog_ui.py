"""Provider-backed Story Arc discovery remains explicit and source preserving."""

from __future__ import annotations

import os
import re
import sys
from dataclasses import replace
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from pullbox.models.config import SystemConfig
from pullbox.models.library import LibraryRoot
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.story_arc import IssueStoryArc, StoryArc
from pullbox.providers.metadata.comicvine import ComicVineError, ComicVineProvider
from pullbox.providers.story_arcs import StoryArcSearchResult
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from pullbox.services.story_arc_catalog import StoryArcCatalogService
from tests.sqlite_schema import create_test_schema
from tests.story_arc_catalog_fixtures import CatalogProvider

if TYPE_CHECKING:
    from pathlib import Path

    from httpx import AsyncClient
    from sqlalchemy.ext.asyncio import AsyncSession

pytest_plugins = ["conftest_security"]


class _CatalogLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.nodes: list[tuple[str, dict[str, str | None]]] = []
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.nodes.append((tag, dict(attrs)))

    def handle_data(self, data: str) -> None:
        self.text.append(data)


@pytest.fixture
async def sec_db(tmp_path_factory):
    # Cache/account sessions must not invalidate the request's shared StaticPool connection.
    path = tmp_path_factory.mktemp("arc-catalog-db") / "database.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with engine.begin() as connection:
            await create_test_schema(connection)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
async def catalog_provider(monkeypatch: pytest.MonkeyPatch, sec_db) -> CatalogProvider:
    # Match the source-settings migration, not an unmigrated create_all-only DB.
    async with sec_db.begin() as session:
        session.add(
            MetadataSourceConfig(source="comicvine_api", enabled=True, priority=20, revision=1)
        )
    provider = CatalogProvider()
    monkeypatch.setattr(
        "pullbox.core.comicvine_key.get_comicvine_api_key", AsyncMock(return_value="test")
    )
    monkeypatch.setattr(
        "pullbox.providers.metadata.comicvine.ComicVineProvider", lambda **_: provider
    )
    monkeypatch.setattr(
        "pullbox.services.metadata_sources.get_comicvine_api_key", AsyncMock(return_value="test")
    )
    monkeypatch.setattr(
        "pullbox.providers.metadata.sources.ComicVineProvider", lambda *_args, **_kw: provider
    )
    return provider


async def _root(factory: async_sessionmaker[AsyncSession], path: str) -> int:
    async with factory() as session:
        root = LibraryRoot(name="Canonical library", path=path, enabled=True)
        session.add(root)
        await session.commit()
        return root.id


def _csrf(client: AsyncClient) -> dict[str, str]:
    token = client.cookies.get(SESSION_COOKIE_NAME) or ""
    return {"X-CSRF-Token": AuthService.get_csrf_token_from_session(token) or ""}


def _review_fields(response) -> dict[str, str]:
    return {
        name: match[1]
        for name in ("fingerprint", "source_revision", "file_defaults_fingerprint")
        if (match := re.search(rf'name="{name}" value="([^"]+)"', response.text))
    }


async def test_arc_catalog_sessions_survive_peer_connection_invalidation(sec_db):
    async with sec_db() as reader, sec_db() as peer:
        assert await reader.scalar(select(func.count()).select_from(StoryArc)) == 0
        connection = await peer.connection()
        await connection.invalidate()
        await peer.rollback()
        assert await reader.scalar(select(func.count()).select_from(StoryArc)) == 0


async def test_registry_links_to_dedicated_comicvine_add_page(
    authenticated_client: AsyncClient,
):
    registry = await authenticated_client.get("/story-arcs")

    assert registry.status_code == 200
    assert 'data-testid="story-arcs-add-link"' in registry.text
    assert 'href="/story-arcs/add"' in registry.text
    assert 'data-testid="story-arc-catalog-search"' not in registry.text

    response = await authenticated_client.get("/story-arcs/add")

    assert response.status_code == 200
    assert 'data-testid="story-arc-add-page"' in response.text
    assert 'data-testid="story-arc-add-header"' in response.text
    assert 'data-testid="story-arc-add-title"' in response.text
    assert "ADD <span>STORY ARC</span>" in response.text
    assert 'data-testid="story-arc-catalog-search"' in response.text
    assert 'hx-get="/story-arcs/add"' in response.text
    assert 'hx-target="#story-arc-add-results"' in response.text
    assert 'data-search-field-contract="baseline-v2"' in response.text
    assert 'data-testid="story-arc-add-results"' in response.text
    assert 'data-comicvine-search-loading-contract="v1"' in response.text
    assert re.search(
        (
            r'data-testid="story-arc-add-results-loading"[^>]*'
            r'role="status"[^>]*aria-live="polite"'
        ),
        response.text,
    )
    assert 'class="h-5 w-5 animate-spin"' in response.text
    assert "Searching metadata sources" in response.text
    assert "Large catalogs can take a moment." in response.text
    assert 'data-testid="story-arc-add-footer-dock"' in response.text
    assert "Search Story Arcs" in response.text
    assert 'data-testid="story-arcs-create-form"' not in response.text


async def test_catalog_empty_query_does_not_search_provider(authenticated_client: AsyncClient):
    response = await authenticated_client.get("/story-arcs/catalog", headers={"HX-Request": "true"})

    assert response.status_code == 200
    assert "Enter at least two characters" in response.text
    assert "<!DOCTYPE" not in response.text


async def test_provider_arc_detail_offers_review_before_refresh(
    authenticated_client: AsyncClient, sec_db: async_sessionmaker[AsyncSession]
):
    async with sec_db() as session:
        arc = StoryArc(name="Provider event", normalized_name="provider event", comicvine_id=42)
        session.add(arc)
        await session.commit()
        arc_id = arc.id

    response = await authenticated_client.get(f"/story-arcs/{arc_id}")

    assert response.status_code == 200
    assert f'hx-get="/story-arcs/{arc_id}/catalog-refresh"' in response.text
    assert 'aria-controls="arc-chapter-review"' in response.text
    assert "Review chapter changes" in response.text
    assert 'data-testid="story-arc-action-provider-review"' in response.text
    assert '@htmx:before-request="checking = true"' in response.text
    assert ':aria-busy="checking.toString()"' in response.text
    assert "Checking Comic Vine for updates" in response.text
    assert f'action="/story-arcs/{arc_id}/search"' in response.text
    assert "Search missing issues" in response.text
    assert 'href="https://comicvine.gamespot.com/story-arc/4045-42/"' in response.text


async def test_catalog_search_marks_already_added_and_does_not_create(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    catalog_provider: CatalogProvider,
):
    async with sec_db() as session:
        arc = StoryArc(name="Already Here", normalized_name="already here", comicvine_id=43)
        session.add(arc)
        await session.commit()
        arc_id = arc.id
    response = await authenticated_client.get(
        "/story-arcs/catalog?q=event", headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert 'href="/story-arcs/catalog/comicvine_api/42"' in response.text
    assert 'href="https://comicvine.gamespot.com/story-arc/4045-42/"' in response.text
    assert 'href="https://comicvine.gamespot.com/story-arc/4045-43/"' in response.text
    assert f'href="/story-arcs/{arc_id}"' in response.text
    assert 'class="pill pill-success"' in response.text
    assert "In Library" in response.text
    assert 'data-testid="story-arc-existing-cover-link"' in response.text
    assert 'data-testid="story-arc-existing-title-link"' in response.text
    assert "Already added" not in response.text
    assert catalog_provider.searches == [("event", 100, 0)]
    assert catalog_provider.closed == 1
    async with sec_db() as session:
        assert len(list(await session.scalars(select(StoryArc)))) == 1


async def test_catalog_search_renders_provider_cover_and_missing_cover_fallback(
    authenticated_client: AsyncClient,
    catalog_provider: CatalogProvider,
):
    response = await authenticated_client.get(
        "/story-arcs/add?q=event",
        headers={"HX-Request": "true"},
    )

    assert response.status_code == 200
    assert 'src="https://comicvine.gamespot.com/a/uploads/story-arcs/42.jpg"' in response.text
    assert 'alt="Numbering Event"' in response.text
    assert 'loading="lazy"' in response.text
    assert response.text.count('class="add-series-result-cover-empty"') == 1


@pytest.mark.parametrize(
    "title",
    ["Numbering Event", 'Event" onfocus="alert(1)"><i data-label-x>&'],
    ids=["normal", "escaped"],
)
async def test_catalog_preview_link_name_includes_visible_label_and_escapes_title(
    authenticated_client: AsyncClient,
    catalog_provider: CatalogProvider,
    monkeypatch: pytest.MonkeyPatch,
    title: str,
) -> None:
    monkeypatch.setattr(
        catalog_provider,
        "search_story_arcs_page",
        AsyncMock(return_value=([StoryArcSearchResult(provider_id="42", title=title)], 1)),
    )
    response = await authenticated_client.get(
        "/story-arcs/add?q=event", headers={"HX-Request": "true"}
    )

    assert response.status_code == 200
    parser = _CatalogLinkParser()
    parser.feed(response.text)
    links = [
        attrs
        for tag, attrs in parser.nodes
        if tag == "a" and "add-series-result-add" in (attrs.get("class") or "").split()
    ]
    assert len(links) == 1
    assert links[0]["aria-label"] == f"Preview members of {title}"
    assert links[0]["href"] == "/story-arcs/catalog/comicvine_api/42"
    assert "Preview members" in parser.text
    assert "onfocus" not in links[0]
    assert not any("data-label-x" in attrs for _, attrs in parser.nodes)


async def test_catalog_preview_uses_review_workspace_and_separate_canonical_root(
    authenticated_client: AsyncClient, catalog_provider: CatalogProvider
):
    response = await authenticated_client.get("/story-arcs/catalog/42")
    assert response.status_code == 200
    assert "Issues are listed in ComicVine API's returned order." in response.text
    assert "Every issue needs a different positive position." not in response.text
    assert "reading order unverified" not in response.text
    assert "1000000" in response.text and "1AU" in response.text
    assert 'name="order_reviewed"' not in response.text
    assert "I reviewed the reading order" not in response.text
    assert 'type="number"' not in response.text
    assert "data-order-controls" in response.text
    assert "Library root for new series" in response.text
    assert 'name="library_root_id"' in response.text
    assert 'name="target_library_root_id"' not in response.text
    assert 'name="file_defaults_fingerprint"' in response.text
    assert "No separate folder" in response.text
    assert 'href="/settings?tab=media#story-arc-files"' in response.text
    assert 'data-testid="story-arc-preview-table"' in response.text
    assert 'data-testid="story-arc-preview-footer-dock"' in response.text
    assert 'data-testid="story-arc-preview-page-size"' in response.text
    assert 'aria-label="Breadcrumb"' in response.text
    assert "<select " not in response.text
    assert 'role="switch"' in response.text
    assert 'class="btn-secondary"' not in response.text
    assert '<main class="mx-auto' not in response.text


async def test_catalog_preview_lists_only_managed_roots_with_default_first(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    catalog_provider: CatalogProvider,
    tmp_path: Path,
):
    default_path = tmp_path / "default"
    managed_path = tmp_path / "managed"
    reference_path = tmp_path / "reference"
    disabled_path = tmp_path / "disabled"
    default_path.mkdir()
    managed_path.mkdir()
    reference_path.mkdir()
    disabled_path.mkdir()
    async with sec_db() as session:
        default = LibraryRoot(
            name="Zulu default managed",
            path=str(default_path),
            enabled=True,
            allow_managed_writes=True,
            is_default_managed_destination=True,
        )
        managed = LibraryRoot(
            name="Alpha managed",
            path=str(managed_path),
            enabled=True,
            allow_managed_writes=True,
        )
        reference_only = LibraryRoot(
            name="Reference only",
            path=str(reference_path),
            enabled=True,
            allow_referenced_registrations=True,
            allow_managed_writes=False,
        )
        disabled = LibraryRoot(
            name="Disabled managed",
            path=str(disabled_path),
            enabled=False,
            allow_managed_writes=True,
        )
        offline = LibraryRoot(
            name="Offline managed",
            path=str(tmp_path / "offline"),
            enabled=True,
            allow_managed_writes=True,
        )
        session.add_all([default, managed, reference_only, disabled, offline])
        await session.commit()

    response = await authenticated_client.get("/story-arcs/catalog/42")

    assert response.status_code == 200
    assert response.text.count("Zulu default managed") == 1
    assert response.text.count("Alpha managed") == 1
    assert response.text.index("Zulu default managed") < response.text.index("Alpha managed")
    assert "Reference only" not in response.text
    assert "Disabled managed" not in response.text
    assert "Offline managed" not in response.text


async def test_partial_catalog_blocks_add_and_retains_retry(
    authenticated_client: AsyncClient, catalog_provider: CatalogProvider
):
    catalog_provider.metadata = replace(
        catalog_provider.metadata, membership_complete=False, declared_issue_count=3
    )
    response = await authenticated_client.get("/story-arcs/catalog/42")
    assert response.status_code == 200
    assert "Incomplete member list" in response.text
    assert 'data-preview-ready="false"' in response.text
    assert "Retry preview" in response.text


async def test_provider_failure_is_safe_and_retryable(
    authenticated_client: AsyncClient, catalog_provider: CatalogProvider
):
    catalog_provider.fail = True
    response = await authenticated_client.get(
        "/story-arcs/catalog?q=event", headers={"HX-Request": "true"}
    )
    assert response.status_code == 200
    assert "Story Arc search failed" in response.text
    assert "secret-bearing" not in response.text
    assert 'role="alert"' in response.text


@pytest.mark.parametrize("invalid", ["empty-order", "stale", "duplicate-order", "missing-member"])
async def test_add_rejects_empty_stale_or_invalid_member_set(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    catalog_provider: CatalogProvider,
    tmp_path,
    invalid: str,
):
    root_id = await _root(sec_db, str(tmp_path))
    response = await authenticated_client.get("/story-arcs/catalog/42")
    assert response.status_code == 200
    token = re.search(r'name="fingerprint" value="([^"]+)"', response.text)
    assert token is not None
    data = {
        **_review_fields(response),
        "library_root_id": str(root_id),
        "issue_provider_ids": ["101", "102"],
        "reading_orders": ["2", "1"],
    }
    if invalid == "empty-order":
        data.pop("reading_orders")
    elif invalid == "stale":
        data["fingerprint"] = "old"
    elif invalid == "duplicate-order":
        data["reading_orders"] = ["1", "1"]
    else:
        data["issue_provider_ids"] = ["101"]
        data["reading_orders"] = ["1"]
    response = await authenticated_client.post(
        "/story-arcs/catalog/42",
        data=data,
        headers=_csrf(authenticated_client),
        follow_redirects=False,
    )
    assert response.status_code in (303, 409)
    async with sec_db() as session:
        assert list(await session.scalars(select(StoryArc))) == []


async def test_add_persists_reviewed_order_and_independent_copy_settings(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    catalog_provider: CatalogProvider,
    tmp_path,
):
    root_id = await _root(sec_db, str(tmp_path))
    saved = await authenticated_client.put(
        "/api/v1/config",
        json={
            "values": {
                "story_arc_files_enabled": "true",
                "story_arc_files_library_root_id": str(root_id),
                "story_arc_files_destination": str(tmp_path),
                "story_arc_files_prefix_reading_order": "true",
            }
        },
        headers=_csrf(authenticated_client),
    )
    assert saved.status_code == 200
    response = await authenticated_client.get("/story-arcs/catalog/42")
    assert response.status_code == 200
    token = re.search(r'name="fingerprint" value="([^"]+)"', response.text)
    assert token is not None
    response = await authenticated_client.post(
        "/story-arcs/catalog/42",
        data={
            **_review_fields(response),
            "library_root_id": str(root_id),
            "issue_provider_ids": ["101", "102"],
            "reading_orders": ["2", "1"],
            "mode": "symlink",  # obsolete browser storage fields cannot override defaults
            "destination_root": "/not-approved",
        },
        headers=_csrf(authenticated_client),
        follow_redirects=False,
    )
    assert response.status_code == 303
    async with sec_db() as session:
        arc = await session.scalar(select(StoryArc).where(StoryArc.comicvine_id == 42))
        assert arc is not None
        members = list(
            await session.scalars(
                select(IssueStoryArc)
                .where(IssueStoryArc.story_arc_id == arc.id)
                .order_by(IssueStoryArc.sequence_number)
            )
        )
        assert [member.source_issue_id for member in members] == ["102", "101"]
        assert arc.policy_snapshot["file_template"] == "{ReadingOrder:02d} - {OriginalFilename}"
        assert arc.policy_snapshot["mode"] == "copy"
    assert list(tmp_path.iterdir()) == []


async def test_changed_file_defaults_require_repreview_before_adding(
    authenticated_client: AsyncClient, sec_db, catalog_provider: CatalogProvider, tmp_path: Path
):
    root_id = await _root(sec_db, str(tmp_path))
    preview = await authenticated_client.get("/story-arcs/catalog/42")
    token = re.search(r'name="fingerprint" value="([^"]+)"', preview.text)
    defaults = re.search(r'name="file_defaults_fingerprint" value="([^"]+)"', preview.text)
    assert token and defaults
    saved = await authenticated_client.put(
        "/api/v1/config",
        json={"values": {"story_arc_files_prefix_reading_order": "true"}},
        headers=_csrf(authenticated_client),
    )
    assert saved.status_code == 200
    added = await authenticated_client.post(
        "/story-arcs/catalog/42",
        data={
            **_review_fields(preview),
            "file_defaults_fingerprint": defaults.group(1),
            "library_root_id": str(root_id),
            "issue_provider_ids": ["101", "102"],
            "reading_orders": ["1", "2"],
        },
        headers=_csrf(authenticated_client),
        follow_redirects=False,
    )
    assert added.status_code == 303
    assert added.headers["location"].endswith("?error=file_defaults_changed")
    async with sec_db() as session:
        assert list(await session.scalars(select(StoryArc))) == []


async def test_failed_provider_cleanup_cannot_report_failure_after_committing_add(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    catalog_provider: CatalogProvider,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    root_id = await _root(sec_db, str(tmp_path))
    response = await authenticated_client.get("/story-arcs/catalog/42")
    token = re.search(r'name="fingerprint" value="([^"]+)"', response.text)
    assert token is not None
    monkeypatch.setattr(
        catalog_provider, "close", AsyncMock(side_effect=ComicVineError(500, "close failed"))
    )
    response = await authenticated_client.post(
        "/story-arcs/catalog/42",
        data={
            **_review_fields(response),
            "library_root_id": str(root_id),
            "issue_provider_ids": ["101", "102"],
            "reading_orders": ["1", "2"],
        },
        headers=_csrf(authenticated_client),
        follow_redirects=False,
    )
    assert response.status_code == 303
    async with sec_db() as session:
        assert list(await session.scalars(select(StoryArc))) == []


@pytest.mark.parametrize(
    "global_enabled,arc_monitored,search_missing,expected",
    [
        (False, True, True, False),
        (True, False, True, False),
        (True, True, False, True),
        (True, True, True, True),
    ],
)
async def test_add_auto_search_requires_monitoring_and_global_default_and_runs_after_commit(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    catalog_provider: CatalogProvider,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    global_enabled: bool,
    arc_monitored: bool,
    search_missing: bool,
    expected: bool,
):
    root_id = await _root(sec_db, str(tmp_path))
    async with sec_db() as session:
        session.add(
            SystemConfig(
                key="search_on_add_default", value=str(global_enabled).lower(), value_type="bool"
            )
        )
        await session.commit()
    schedule = Mock(return_value=True)
    monkeypatch.setattr("pullbox.tasks.story_arc_search_task.schedule_story_arc_search", schedule)
    response = await authenticated_client.get("/story-arcs/catalog/42")
    token = re.search(r'name="fingerprint" value="([^"]+)"', response.text)
    assert token is not None
    response = await authenticated_client.post(
        "/story-arcs/catalog/42",
        data={
            **_review_fields(response),
            "library_root_id": str(root_id),
            "issue_provider_ids": ["101", "102"],
            "reading_orders": ["1", "2"],
            "monitored": str(arc_monitored).lower(),
            "search_missing": str(search_missing).lower(),
        },
        headers=_csrf(authenticated_client),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert schedule.call_count == int(expected)
    async with sec_db() as session:
        arc = await session.scalar(select(StoryArc))
        assert arc is not None
        if expected:
            schedule.assert_called_once_with(arc.id)


async def test_refresh_reviews_additions_and_preserves_removed_members_and_order(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    catalog_provider: CatalogProvider,
    tmp_path,
):
    root_id = await _root(sec_db, str(tmp_path))
    service = StoryArcCatalogService(catalog_provider)
    preview = await service.preview("42")
    async with sec_db() as session:
        arc = await service.add(
            session, preview, ordered_issue_provider_ids=["102", "101"], library_root_id=root_id
        )
        await session.commit()
        arc_id = arc.id
    catalog_provider.metadata = replace(
        catalog_provider.metadata, issue_provider_ids=("101", "103")
    )
    response = await authenticated_client.get(f"/story-arcs/{arc_id}/catalog-refresh")
    assert response.status_code == 200
    assert 'data-testid="story-arc-update-additions"' in response.text
    assert "Exact Comics #2" in response.text
    assert "ComicVine API issue ID 102 — preserved" in response.text
    token = re.search(r'name="fingerprint" value="([^"]+)"', response.text)
    revision = re.search(r'name="expected_revision" value="([^"]+)"', response.text)
    assert token is not None and revision is not None
    async with sec_db() as session:
        assert len(list(await session.scalars(select(IssueStoryArc)))) == 2
    response = await authenticated_client.post(
        f"/story-arcs/{arc_id}/catalog-refresh",
        data={
            **_review_fields(response),
            "expected_revision": revision.group(1),
            "confirm_refresh": "true",
        },
        headers=_csrf(authenticated_client),
        follow_redirects=False,
    )
    assert response.status_code == 303
    async with sec_db() as session:
        members = list(
            await session.scalars(select(IssueStoryArc).order_by(IssueStoryArc.sequence_number))
        )
        assert [member.source_issue_id for member in members] == ["102", "101", "103"]
        assert members[-1].resolution_state.value == "resolved"
        assert members[-1].sync_eligible is False
    detail = await authenticated_client.get(f"/story-arcs/{arc_id}")
    assert "Confirm reading order" in detail.text
    assert "1 chapter is no longer listed by ComicVine API but preserved here" in detail.text
    assert 'data-tip="Open issue"' in detail.text
    assert "Open issue / manual search" not in detail.text


@pytest.mark.parametrize("state", ["current", "changes", "incomplete", "error"])
async def test_refresh_page_contract_and_read_only_results(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    catalog_provider: CatalogProvider,
    tmp_path: Path,
    state: str,
) -> None:
    root_id = await _root(sec_db, str(tmp_path))
    service = StoryArcCatalogService(catalog_provider)
    preview = await service.preview("42")
    async with sec_db() as session:
        arc = await service.add(
            session, preview, ordered_issue_provider_ids=["102", "101"], library_root_id=root_id
        )
        warning = {"code": "source_unavailable", "checked_at": "2026-12-08T01:30:28+00:00"}
        arc.diagnostics = {**arc.diagnostics, "provider_refresh_error": warning}
        before = dict(arc.diagnostics)
        await session.commit()
        arc_id, revision = arc.id, arc.revision
    if state == "changes":
        catalog_provider.metadata = replace(
            catalog_provider.metadata, issue_provider_ids=("101", "103")
        )
    elif state == "incomplete":
        catalog_provider.metadata = replace(catalog_provider.metadata, membership_complete=False)
    elif state == "error":
        catalog_provider.fail = True

    response = await authenticated_client.get(f"/story-arcs/{arc_id}/catalog-refresh")

    assert response.status_code == 200
    html = response.text
    assert 'class="series-domain-page space-y-4"' in html
    assert 'class="series-domain-breadcrumb-row"' in html
    assert 'class="series-domain-breadcrumbs"' in html
    assert f'href="/story-arcs/{arc_id}">Numbering Event</a>' in html
    assert 'aria-current="page">Review chapter changes</span>' in html
    assert 'data-testid="story-arc-update-hero" class="detail-hero-shell"' in html
    assert 'data-testid="story-arc-update-footer-dock"' in html
    assert 'class="btn-secondary"' not in html
    assert 'data-testid="story-arc-catalog-refresh"' in html
    assert '<main class="mx-auto' not in html
    if state in {"current", "changes"}:
        assert 'data-testid="story-arc-update-results"' in html
        assert "lg:grid-cols-2" in html
        assert 'data-testid="story-arc-update-additions"' in html
        assert 'data-testid="story-arc-update-removals"' in html
    else:
        assert 'data-testid="story-arc-update-results"' not in html
        assert 'role="alert"' in html
        assert "secret-bearing" not in html
    if state == "current":
        assert "This story arc is up to date" in html
    else:
        assert "This story arc is up to date" not in html
    assert ('name="confirm_refresh"' in html) == (state == "changes")
    async with sec_db() as session:
        arc = await session.get(StoryArc, arc_id)
        assert arc is not None and arc.revision == revision
        assert arc.diagnostics == {
            **before,
            "provider_refresh_error": None if state == "current" else warning,
        }
        members = await session.scalars(
            select(IssueStoryArc).order_by(IssueStoryArc.sequence_number)
        )
        assert [member.source_issue_id for member in members] == ["102", "101"]


@pytest.mark.parametrize("partial", [False, True])
async def test_refresh_checks_civil_war_sized_parent_set_in_one_request(
    authenticated_client, sec_db, catalog_provider, tmp_path, monkeypatch, partial
):
    ids = tuple(str(i) for i in range(101, 224))
    parents = tuple(str(i) for i in range(501, 540))
    catalog_provider.metadata = replace(
        catalog_provider.metadata, issue_provider_ids=ids, declared_issue_count=len(ids)
    )
    original_issues = catalog_provider.get_story_arc_issues

    async def cross_series(issue_ids):
        return [
            replace(row, series_provider_id=parents[(int(row.provider_id) - 101) % len(parents)])
            for row in await original_issues(issue_ids)
        ]

    monkeypatch.setattr(catalog_provider, "get_story_arc_issues", cross_series)
    service = StoryArcCatalogService(catalog_provider)
    initial = await service.preview("42")
    root_id = await _root(sec_db, str(tmp_path))
    warning = {"code": "source_unavailable", "checked_at": "2026-12-10T01:30:43+00:00"}
    async with sec_db.begin() as session:
        arc = await service.add(
            session,
            initial,
            ordered_issue_provider_ids=list(reversed(ids)),
            library_root_id=root_id,
        )
        arc.diagnostics = {**arc.diagnostics, "provider_refresh_error": warning}
        arc_id, revision = arc.id, arc.revision

    # Keep the actual volume parsing; substitute only the external response.
    volumes = [{"id": int(k), "name": "Exact Comics"} for k in reversed(parents)]
    if partial:
        volumes.pop()
    batch_provider = ComicVineProvider("fixture")
    request = AsyncMock(return_value={"results": volumes, "number_of_total_results": len(volumes)})
    monkeypatch.setattr(batch_provider, "_request", request)
    monkeypatch.setattr(
        catalog_provider, "get_series_batch", batch_provider.get_series_batch, raising=False
    )
    single = AsyncMock(wraps=catalog_provider.get_series)
    monkeypatch.setattr(catalog_provider, "get_series", single)
    try:
        response = await authenticated_client.get(f"/story-arcs/{arc_id}/catalog-refresh")
    finally:
        await batch_provider.close()
    assert response.status_code == 200
    request.assert_awaited_once()
    path, params = request.await_args.args
    assert path == "/volumes/" and params["filter"] == "id:" + "|".join(parents)
    single.assert_not_awaited()
    assert ("This story arc is up to date" in response.text) is not partial
    async with sec_db() as session:
        arc = await session.get(StoryArc, arc_id)
        assert arc.revision == revision
        assert arc.diagnostics["provider_refresh_error"] == (warning if partial else None)
        saved = await session.scalars(
            select(IssueStoryArc.source_issue_id)
            .where(IssueStoryArc.story_arc_id == arc_id)
            .order_by(IssueStoryArc.sequence_number)
        )
        assert list(saved) == list(reversed(ids))


async def test_manual_arc_search_is_authenticated_csrf_protected_and_active_only(
    authenticated_client: AsyncClient,
    unauthenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    from pullbox.models import Issue, IssueStatus, Series
    from pullbox.services.story_arc_service import StoryArcService
    from tests.integration.metadata_identity.test_dashboard_acquisition import pending

    async with sec_db() as session:
        arc = StoryArc(name="Unmonitored manual arc", normalized_name="unmonitored manual arc")
        session.add(arc)
        await session.commit()
        arc_id = arc.id
    schedule = Mock(return_value=True)
    monkeypatch.setattr("pullbox.tasks.story_arc_search_task.schedule_story_arc_search", schedule)
    denied = await authenticated_client.post(f"/story-arcs/{arc_id}/search", follow_redirects=False)
    assert denied.status_code == 403
    denied = await unauthenticated_client.get("/story-arcs/catalog?q=event", follow_redirects=False)
    assert denied.status_code in (302, 303, 401)
    schedule.assert_not_called()
    async with sec_db.begin() as session:
        series = Series(title="Unmonitored", sort_title="unmonitored", monitored=False)
        issue = Issue(series=series, issue_number=65, status=IssueStatus.SKIPPED)
        session.add(issue)
        await session.flush()
        await StoryArcService().add_membership(
            session, arc_id, issue_id=issue.id, sequence_number=1
        )
        iid = issue.id
    url = f"/story-arcs/{arc_id}"
    page = await authenticated_client.get(url)
    assert "Searchable" in page.text
    assert "1 searchable" in page.text
    result = await authenticated_client.post(
        f"/story-arcs/{arc_id}/search", headers=_csrf(authenticated_client), follow_redirects=False
    )
    assert result.status_code == 303
    schedule.assert_called_once_with(arc_id, manual=True)
    schedule.reset_mock()
    async with sec_db.begin() as session:
        issue = await session.get(Issue, iid)
        session.add_all(
            [
                pending(issue, "candidate"),
                pending(issue, "failure", source_kind="direct", failure_class="metadata"),
            ]
        )
    stale = await authenticated_client.post(
        url + "/search", headers=_csrf(authenticated_client), follow_redirects=False
    )
    assert stale.status_code == 303 and "notice=no-searchable" in stale.headers["location"]
    schedule.assert_not_called()
    page = await authenticated_client.get(stale.headers["location"])
    assert re.search(r'data-testid="story-arc-action-search"[^>]* disabled', page.text)
    assert "No missing issues are available to search" in page.text
    assert ">1 acquisition review</span>" in page.text
    for tab in ("queue", "recovery"):
        assert f'/intervention?tab={tab}&amp;search=issue:{iid}"' in page.text
    assert ">1 review</span>" not in page.text
    poll = await authenticated_client.get(url + "/file-sync")
    assert ">1 acquisition review</span>" in poll.text
    assert re.search(r'id="story-arc-review-footer"[^>]*>1</strong>', poll.text)
    async with sec_db.begin() as session:
        await StoryArcService().add_membership(
            session, arc_id, issue_id=None, sequence_number=2, source_issue_number_text="66"
        )
    mixed = await authenticated_client.get(url + "/file-sync")
    assert ">1 acquisition review</span>" in mixed.text
    assert ">1 chapter review</span>" in mixed.text
    assert re.search(r'id="story-arc-review-footer"[^>]*>2</strong>', mixed.text)
    missing = await authenticated_client.post(
        "/story-arcs/999999/search", headers=_csrf(authenticated_client), follow_redirects=False
    )
    assert missing.status_code == 404


@pytest.mark.parametrize(
    ("state", "completed", "failed", "pending"),
    [("complete", 5, 0, 0), ("pending", 2, 0, 3), ("failed", 2, 1, 2)],
)
async def test_detail_omits_initial_copy_card_without_changing_diagnostics(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    state: str,
    completed: int,
    failed: int,
    pending: int,
):
    initial_placements = {
        "schema_version": 1,
        "state": state,
        "total": 5,
        "completed": completed,
        "failed": failed,
        "pending": pending,
    }
    async with sec_db() as session:
        arc = StoryArc(
            name="Copy review",
            normalized_name="copy review",
            comicvine_id=42,
            diagnostics={"catalog_initial_placements": initial_placements},
        )
        session.add(arc)
        await session.commit()
        arc_id = arc.id
    response = await authenticated_client.get(f"/story-arcs/{arc_id}")
    assert response.status_code == 200
    assert 'data-testid="story-arc-initial-placements"' not in response.text
    assert "Initial arc files" not in response.text
    assert f'action="/story-arcs/{arc_id}/initial-placements/retry"' not in response.text
    assert 'data-testid="story-arc-detail-reading-order-section"' in response.text
    async with sec_db() as session:
        arc = await session.get(StoryArc, arc_id)
        assert arc is not None
        assert arc.diagnostics["catalog_initial_placements"] == initial_placements


async def test_empty_complete_provider_list_is_not_offered_as_addable(
    authenticated_client: AsyncClient, catalog_provider: CatalogProvider
):
    catalog_provider.metadata = replace(
        catalog_provider.metadata, issue_provider_ids=(), declared_issue_count=0
    )
    response = await authenticated_client.get("/story-arcs/catalog/42")
    assert response.status_code == 200
    assert "No members available" in response.text
    assert 'data-preview-ready="false"' in response.text


async def test_add_runs_initial_copy_after_commit_even_when_future_sync_is_off(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    catalog_provider: CatalogProvider,
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    root_id = await _root(sec_db, str(tmp_path))
    original_add = StoryArcCatalogService.add

    async def add_with_pending_copy(service, session, *args, **kwargs):
        arc = await original_add(service, session, *args, **kwargs)
        arc.diagnostics = {
            **arc.diagnostics,
            "catalog_initial_placements": {
                "schema_version": 1,
                "state": "pending",
                "total": 1,
                "completed": 0,
                "failed": 0,
                "pending": 1,
            },
        }
        await session.flush()
        return arc

    async def assert_committed(arc_id, **kwargs):
        assert kwargs["session_factory"] is sec_db
        async with sec_db() as session:
            arc = await session.get(StoryArc, arc_id)
            assert arc is not None and not arc.sync_enabled

    initial = AsyncMock(side_effect=assert_committed)
    monkeypatch.setattr(StoryArcCatalogService, "add", add_with_pending_copy)
    monkeypatch.setattr(
        "pullbox.services.story_arc_catalog_placement.run_catalog_initial_placements", initial
    )
    response = await authenticated_client.get("/story-arcs/catalog/42")
    token = re.search(r'name="fingerprint" value="([^"]+)"', response.text)
    assert token is not None
    response = await authenticated_client.post(
        "/story-arcs/catalog/42",
        data={
            **_review_fields(response),
            "library_root_id": str(root_id),
            "issue_provider_ids": ["101", "102"],
            "reading_orders": ["1", "2"],
            "mode": "copy",
            "target_library_root_id": str(root_id),
            "destination_root": str(tmp_path),
            "synchronize": "false",
        },
        headers=_csrf(authenticated_client),
        follow_redirects=False,
    )
    assert response.status_code == 303
    initial.assert_awaited_once()


async def test_initial_copy_retry_is_explicit_and_scoped_to_provider_arc(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
):
    async with sec_db() as session:
        arc = StoryArc(
            name="Retry copy",
            normalized_name="retry copy",
            comicvine_id=42,
            diagnostics={
                "catalog_initial_placements": {"state": "failed", "failed": 1, "pending": 0}
            },
        )
        session.add(arc)
        await session.commit()
        arc_id = arc.id
    initial = AsyncMock()
    monkeypatch.setattr(
        "pullbox.services.story_arc_catalog_placement.run_catalog_initial_placements", initial
    )
    response = await authenticated_client.post(
        f"/story-arcs/{arc_id}/initial-placements/retry",
        headers=_csrf(authenticated_client),
        follow_redirects=False,
    )
    assert response.status_code == 303
    initial.assert_awaited_once_with(arc_id, retry_failed=True, session_factory=sec_db)


async def test_imported_arc_refresh_requires_explicit_root_for_new_series_only(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    catalog_provider: CatalogProvider,
    tmp_path,
):
    root_id = await _root(sec_db, str(tmp_path))
    async with sec_db() as session:
        arc = StoryArc(
            name="Imported user name", normalized_name="imported user name", comicvine_id=42
        )
        session.add(arc)
        await session.commit()
        arc_id = arc.id
    response = await authenticated_client.get(f"/story-arcs/{arc_id}/catalog-refresh")
    assert response.status_code == 200
    assert "Library root for new series" in response.text
    assert 'name="library_root_id"' in response.text
    assert "Existing series paths and arc storage stay unchanged" in response.text
    token = re.search(r'name="fingerprint" value="([^"]+)"', response.text)
    revision = re.search(r'name="expected_revision" value="([^"]+)"', response.text)
    assert token is not None and revision is not None
    form = {
        **_review_fields(response),
        "expected_revision": revision.group(1),
        "confirm_refresh": "true",
    }
    missing = await authenticated_client.post(
        f"/story-arcs/{arc_id}/catalog-refresh",
        data=form,
        headers=_csrf(authenticated_client),
        follow_redirects=False,
    )
    assert missing.status_code == 303
    modal_headers = {
        **_csrf(authenticated_client),
        "HX-Request": "true",
        "HX-Target": "arc-chapter-review-content",
    }
    modal_error = await authenticated_client.post(
        f"/story-arcs/{arc_id}/catalog-refresh",
        data=form,
        headers=modal_headers,
        follow_redirects=True,
    )
    assert modal_error.status_code == 200 and "<html" not in modal_error.text
    assert "Choose a library root" in modal_error.text and 'class="modal-footer' in modal_error.text
    async with sec_db() as session:
        assert list(await session.scalars(select(IssueStoryArc))) == []
    response = await authenticated_client.post(
        f"/story-arcs/{arc_id}/catalog-refresh",
        data={**form, "library_root_id": str(root_id)},
        headers=_csrf(authenticated_client),
        follow_redirects=False,
    )
    assert response.status_code == 303
    async with sec_db() as session:
        arc = await session.get(StoryArc, arc_id)
        assert arc is not None and arc.name == "Imported user name"
        assert arc.diagnostics["provider_catalog"]["canonical_library_root_id"] == root_id
        assert arc.target_library_root_id is None


async def test_saved_unavailable_refresh_root_has_actionable_guidance(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    catalog_provider: CatalogProvider,
    tmp_path,
):
    root_id = await _root(sec_db, str(tmp_path))
    async with sec_db() as session:
        root = await session.get(LibraryRoot, root_id)
        root.enabled = False
        arc = StoryArc(
            name="Saved root",
            comicvine_id=42,
            diagnostics={"provider_catalog": {"canonical_library_root_id": root_id}},
        )
        session.add(arc)
        await session.commit()
        arc_id = arc.id
    preview = await authenticated_client.get(f"/story-arcs/{arc_id}/catalog-refresh")
    token = re.search(r'name="fingerprint" value="([^"]+)"', preview.text)
    revision = re.search(r'name="expected_revision" value="([^"]+)"', preview.text)
    assert token is not None and revision is not None
    result = await authenticated_client.post(
        f"/story-arcs/{arc_id}/catalog-refresh",
        data={
            **_review_fields(preview),
            "expected_revision": revision.group(1),
            "confirm_refresh": "true",
        },
        headers=_csrf(authenticated_client),
        follow_redirects=False,
    )
    assert result.status_code == 303
    error = await authenticated_client.get(result.headers["location"])
    assert "Restore or enable the saved library root in Settings" in error.text
    async with sec_db() as session:
        assert list(await session.scalars(select(IssueStoryArc))) == []
