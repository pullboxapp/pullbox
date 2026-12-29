"""Reader manifest and revisioned page delivery API contract tests."""

from __future__ import annotations

import io
import zipfile
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import select

from pullbox.core.events import EventBus, ReaderCompletionChanged, ReaderWantToReadChanged
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import (
    FileFormat,
    LibraryFile,
    LibraryFileStorageMode,
    LibraryRoot,
    MatchConfidence,
)
from pullbox.models.reader import IssueReaderState
from pullbox.models.series import Series, SeriesStatus, SeriesType
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcLifecycle,
    StoryArcResolutionState,
)
from pullbox.models.user import User
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from pullbox.services.reader_content_service import ReaderContentService, ReaderWorkerBusyError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytest_plugins = ["tests.conftest_security"]


def _write_cbz(path: Path, *, page_count: int = 2) -> None:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        labels = (b"one", b"two", b"three")
        for page_index in range(page_count):
            page = io.BytesIO()
            with Image.new("P", (1, 1), color=page_index) as image:
                image.save(page, format="GIF")
            archive.writestr(
                f"{page_index + 1:03d}.gif",
                page.getvalue() + b"-page-" + labels[page_index],
            )


def _csrf_headers(client: AsyncClient) -> dict[str, str]:
    session_token = client.cookies.get(SESSION_COOKIE_NAME) or ""
    csrf = AuthService.get_csrf_token_from_session(session_token) or ""
    return {"X-CSRF-Token": csrf}


async def _seed_catalog_issue_without_file(
    factory: async_sessionmaker[AsyncSession],
) -> int:
    async with factory() as session:
        series = Series(
            title="Unavailable Reader Series",
            sort_title="unavailable reader series",
            year_start=2026,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=True,
            issue_count=1,
        )
        session.add(series)
        await session.flush()
        issue = Issue(
            series_id=series.id,
            issue_number=1,
            title="Unavailable Issue",
            status=IssueStatus.OWNED,
        )
        session.add(issue)
        await session.commit()
        return issue.id


async def _seed_adjacent_reader_issue(
    factory: async_sessionmaker[AsyncSession],
    *,
    current_issue_id: int,
    source: Path,
    number: int = 2,
    exact_number: str | None = None,
) -> int:
    async with factory() as session:
        current = await session.get(Issue, current_issue_id)
        assert current is not None
        root = (
            await session.execute(
                select(LibraryRoot)
                .join(LibraryFile)
                .where(LibraryFile.issue_id == current_issue_id)
            )
        ).scalar_one()
        issue = Issue(
            series_id=current.series_id,
            issue_number=number,
            title="Adjacent Issue",
            status=IssueStatus.OWNED,
        )
        if exact_number is not None:
            issue.issue_number_text = exact_number
        session.add(issue)
        await session.flush()
        stat = source.stat()
        session.add(
            LibraryFile(
                file_path=str(source),
                file_name=source.name,
                file_size=stat.st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
                issue_id=issue.id,
                match_confidence=MatchConfidence.HIGH,
                library_root_id=root.id,
            )
        )
        await session.commit()
        return issue.id


async def _seed_reader_issue(
    factory: async_sessionmaker[AsyncSession],
    source: Path,
    *,
    storage_mode: LibraryFileStorageMode = LibraryFileStorageMode.MANAGED,
) -> int:
    async with factory() as session:
        series = Series(
            comicvine_id=800_001,
            title="Reader API Series",
            sort_title="reader api series",
            year_start=2026,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=True,
            issue_count=1,
        )
        session.add(series)
        await session.flush()
        issue = Issue(
            series_id=series.id,
            comicvine_id=800_002,
            issue_number=1,
            title="Reader API Issue",
            status=IssueStatus.OWNED,
        )
        session.add(issue)
        await session.flush()
        root = LibraryRoot(name="reader-api", path=str(source.parent))
        session.add(root)
        await session.flush()
        stat = source.stat()
        session.add(
            LibraryFile(
                file_path=str(source),
                file_name=source.name,
                file_size=stat.st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
                issue_id=issue.id,
                match_confidence=MatchConfidence.HIGH,
                library_root_id=root.id,
                storage_mode=storage_mode,
            )
        )
        await session.commit()
        return issue.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "name", "number", "title", "subtitle"),
    [
        (SeriesType.OMNIBUS, "HC", "1", "Reader API Series", "Omnibus · Hardcover · 2026"),
        (SeriesType.TPB, "Volume 2", "2", "Reader API Series", "Volume 2 · Trade Paperback · 2026"),
        (SeriesType.STANDARD, "A story", "1A", "A story", "Reader API Series (2026) #1A"),
        (SeriesType.STANDARD, None, "1", "Reader API Series #1", "2026"),
    ],
)
async def test_reader_heading_and_subtitle_do_not_rewrite_issue_metadata(
    authenticated_client, sec_db, tmp_path, kind, name, number, title, subtitle
):
    source = tmp_path / "reader.cbz"
    _write_cbz(source)
    iid = await _seed_reader_issue(sec_db, source)
    async with sec_db.begin() as db:
        issue = await db.get(Issue, iid)
        issue.title = name
        issue.issue_number = float(number[0])
        issue.issue_number_text = number
        series = await db.get(Series, issue.series_id)
        series.series_type = kind
        if kind == SeriesType.OMNIBUS:
            series.binding = "Hardcover"
    response = await authenticated_client.get(f"/api/v1/reader/issues/{iid}/manifest")
    assert response.status_code == 200
    data = response.json()
    assert (data["title"], data["subtitle"]) == (title, subtitle)
    assert data["issue_label"] == f"Reader API Series #{number}"
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).title == name
        assert await db.scalar(select(IssueReaderState)) is None


@pytest.mark.asyncio
async def test_manifest_and_page_are_private_authenticated_resources(
    authenticated_client: AsyncClient,
    unauthenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_app: object,
    tmp_path: Path,
) -> None:
    source = tmp_path / "book.cbz"
    _write_cbz(source)
    issue_id = await _seed_reader_issue(sec_db, source)
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")

    denied = await unauthenticated_client.get(f"/api/v1/reader/issues/{issue_id}/manifest")
    manifest_response = await authenticated_client.get(f"/api/v1/reader/issues/{issue_id}/manifest")

    assert denied.status_code == 401
    assert manifest_response.status_code == 200
    assert manifest_response.headers["cache-control"] == (
        "no-store, no-cache, max-age=0, must-revalidate"
    )
    manifest = manifest_response.json()
    assert manifest["page_count"] == 2
    assert manifest["initial_page_index"] == 0
    assert manifest["completion_url"].endswith(f"/issues/{issue_id}/completion")
    assert manifest["want_to_read_url"].endswith(f"/issues/{issue_id}/want-to-read")
    assert manifest["issue_detail_url"] == f"/issues/{issue_id}"
    assert manifest["download_url"] == f"/api/v1/issues/{issue_id}/download-file"
    assert manifest["state"] == {
        "page_index": None,
        "page_count": None,
        "progress_updated_at": None,
        "last_opened_at": None,
        "completed_at": None,
        "completion_updated_at": None,
        "want_to_read": False,
        "want_to_read_updated_at": None,
        "state_version": 0,
    }
    assert manifest["previous_issue"] is None
    assert manifest["next_issue"] is None
    assert "content_revision" not in manifest["state"]
    assert "file_path" not in manifest_response.text
    assert manifest["page_url_template"].endswith(
        "/pages/{page_index}?revision=" + manifest["revision"]
    )

    page_response = await authenticated_client.get(
        manifest["page_url_template"].replace("{page_index}", "1")
    )
    assert page_response.status_code == 200
    assert page_response.content.endswith(b"-page-two")
    assert page_response.headers["content-type"].startswith("image/gif")
    assert page_response.headers["cache-control"] == "private, max-age=3600, immutable"
    assert page_response.headers["x-content-type-options"] == "nosniff"
    assert page_response.headers["content-disposition"] == 'inline; filename="page-2.gif"'

    not_modified = await authenticated_client.get(
        manifest["page_url_template"].replace("{page_index}", "1"),
        headers={"If-None-Match": page_response.headers["etag"]},
    )
    assert not_modified.status_code == 304
    assert not_modified.content == b""


@pytest.mark.asyncio
async def test_reader_serves_referenced_file_without_mutating_source(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_app: object,
    tmp_path: Path,
) -> None:
    source = tmp_path / "referenced-book.cbz"
    _write_cbz(source)
    original = source.read_bytes()
    original_stat = source.stat()
    issue_id = await _seed_reader_issue(
        sec_db,
        source,
        storage_mode=LibraryFileStorageMode.REFERENCED,
    )
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")

    manifest_response = await authenticated_client.get(f"/api/v1/reader/issues/{issue_id}/manifest")
    assert manifest_response.status_code == 200
    page_response = await authenticated_client.get(
        manifest_response.json()["page_url_template"].replace("{page_index}", "0")
    )

    assert page_response.status_code == 200
    assert source.read_bytes() == original
    assert source.stat().st_mtime_ns == original_stat.st_mtime_ns
    assert source.stat().st_mode == original_stat.st_mode


@pytest.mark.asyncio
async def test_reader_api_rejects_stale_revision_without_file_details(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_app: object,
    tmp_path: Path,
) -> None:
    source = tmp_path / "book.cbz"
    _write_cbz(source)
    issue_id = await _seed_reader_issue(sec_db, source)
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")

    response = await authenticated_client.get(
        f"/api/v1/reader/issues/{issue_id}/pages/0?revision=stale"
    )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "stale_revision"
    assert str(source) not in response.text


@pytest.mark.asyncio
async def test_progress_is_explicit_private_and_resumed_from_manifest(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_app: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pullbox.api.v1 import reader as reader_api

    source = tmp_path / "book.cbz"
    _write_cbz(source)
    issue_id = await _seed_reader_issue(sec_db, source)
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")
    manifest_response = await authenticated_client.get(f"/api/v1/reader/issues/{issue_id}/manifest")
    manifest = manifest_response.json()
    events: list[ReaderCompletionChanged] = []
    bus = EventBus()
    bus.subscribe(ReaderCompletionChanged, events.append)
    monkeypatch.setattr(reader_api, "get_event_bus", lambda: bus)
    session_token = authenticated_client.cookies.get(SESSION_COOKIE_NAME) or ""
    csrf = AuthService.get_csrf_token_from_session(session_token) or ""
    payload = {
        "revision": manifest["revision"],
        "page_index": 1,
        "page_count": 2,
        "completion_candidate": True,
    }

    csrf_denied = await authenticated_client.put(
        f"/api/v1/reader/issues/{issue_id}/progress",
        json=payload,
    )
    saved = await authenticated_client.put(
        f"/api/v1/reader/issues/{issue_id}/progress",
        json=payload,
        headers={"X-CSRF-Token": csrf},
    )
    reread = await authenticated_client.put(
        f"/api/v1/reader/issues/{issue_id}/progress",
        json={
            **payload,
            "page_index": 0,
            "completion_candidate": False,
            "reread_started": True,
        },
        headers={"X-CSRF-Token": csrf},
    )
    resumed = await authenticated_client.get(f"/api/v1/reader/issues/{issue_id}/manifest")

    assert csrf_denied.status_code == 403
    assert saved.status_code == 200
    assert saved.json()["page_index"] == 1
    assert saved.json()["completed_at"] is not None
    assert saved.json()["state"]["state_version"] == 1
    assert saved.json()["state"]["want_to_read"] is False
    assert reread.status_code == 200
    assert reread.json()["completed_at"] is None
    assert reread.json()["page_index"] == 0
    assert "content_revision" not in saved.json()["state"]
    assert resumed.json()["initial_page_index"] == 0
    assert len(events) == 2
    assert events[0].completed is True
    assert events[0].origin == "automatic"
    assert events[1].completed is False
    assert events[1].origin == "reread"


@pytest.mark.asyncio
async def test_progress_rechecks_primary_registration_after_opening_archive(
    authenticated_client, sec_db, sec_app, tmp_path, monkeypatch
):
    from pullbox.models.reader import SeriesReaderBookmark

    source = tmp_path / "book.cbz"
    _write_cbz(source, page_count=3)
    iid = await _seed_reader_issue(sec_db, source)
    reader = ReaderContentService(cache_dir=tmp_path / "cache")
    sec_app.state.reader_content_service = reader
    url = f"/api/v1/reader/issues/{iid}"
    manifest = (await authenticated_client.get(url + "/manifest")).json()
    get_manifest = reader.get_manifest

    async def replace_during_open(resolved):
        opened = await get_manifest(resolved)
        async with sec_db.begin() as db:
            file = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
            file.file_hash = "a" * 64
        return opened

    monkeypatch.setattr(reader, "get_manifest", replace_during_open)
    saved = await authenticated_client.put(
        url + "/progress",
        headers=_csrf_headers(authenticated_client),
        json={"page_index": 1, "page_count": 3, "revision": manifest["revision"]},
    )
    assert saved.status_code == 409
    assert saved.json()["detail"]["code"] == "stale_revision"
    async with sec_db() as db:
        assert await db.scalar(select(IssueReaderState)) is None
        assert await db.scalar(select(SeriesReaderBookmark)) is None


@pytest.mark.asyncio
async def test_manifest_reconciles_replacement_count_and_final_state_without_writing(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_user: object,
    sec_app: object,
    tmp_path: Path,
) -> None:
    source = tmp_path / "book.cbz"
    _write_cbz(source, page_count=3)
    issue_id = await _seed_reader_issue(sec_db, source)
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")
    assert hasattr(sec_user, "id")
    async with sec_db() as session:
        session.add(
            IssueReaderState(
                user_id=sec_user.id,
                issue_id=issue_id,
                last_page_index=1,
                content_revision="replaced-revision",
                page_count=3,
                progress_updated_at=datetime.now(UTC),
                last_opened_at=datetime.now(UTC),
            )
        )
        await session.commit()

    same_count = await authenticated_client.get(f"/api/v1/reader/issues/{issue_id}/manifest")
    assert same_count.json()["initial_page_index"] == 1

    async with sec_db() as session:
        state = (
            await session.execute(
                select(IssueReaderState).where(IssueReaderState.issue_id == issue_id)
            )
        ).scalar_one()
        state.page_count = 2
        state.last_page_index = 1
        await session.commit()
    changed_count = await authenticated_client.get(f"/api/v1/reader/issues/{issue_id}/manifest")
    assert changed_count.json()["initial_page_index"] == 0

    async with sec_db() as session:
        state = (
            await session.execute(
                select(IssueReaderState).where(IssueReaderState.issue_id == issue_id)
            )
        ).scalar_one()
        assert state.content_revision == "replaced-revision"
        assert state.page_count == 2
        assert state.last_page_index == 1


@pytest.mark.asyncio
async def test_manifest_builds_server_owned_adjacent_issue_links(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_app: object,
    tmp_path: Path,
) -> None:
    source = tmp_path / "book.cbz"
    adjacent_source = tmp_path / "adjacent.cbz"
    _write_cbz(source)
    _write_cbz(adjacent_source)
    issue_id = await _seed_reader_issue(sec_db, source)
    next_issue_id = await _seed_adjacent_reader_issue(
        sec_db,
        current_issue_id=issue_id,
        source=adjacent_source,
    )
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")

    response = await authenticated_client.get(f"/api/v1/reader/issues/{issue_id}/manifest")

    assert response.status_code == 200
    assert response.json()["previous_issue"] is None
    assert response.json()["next_issue"] == {
        "issue_id": next_issue_id,
        "issue_label": "#2",
        "title": "Adjacent Issue",
        "manifest_url": f"/api/v1/reader/issues/{next_issue_id}/manifest",
        "issue_detail_url": f"/issues/{next_issue_id}",
        "download_url": f"/api/v1/issues/{next_issue_id}/download-file",
    }


@pytest.mark.parametrize(("number", "suffixes"), [(13, ("A", "B", "C")), (50, ("", "-O", "-X"))])
async def test_reader_navigates_exact_issue_numbers_in_series_order(
    authenticated_client, sec_db, sec_app, tmp_path, number, suffixes
):
    source = tmp_path / "last.cbz"
    _write_cbz(source)
    last = await _seed_reader_issue(sec_db, source)
    async with sec_db.begin() as session:
        issue = await session.get(Issue, last)
        issue.issue_number = number
        issue.issue_number_text = f"{number}{suffixes[2]}"
        series_id = issue.series_id
    ids = [last]
    for suffix in reversed(suffixes[:2]):
        source = tmp_path / f"{number}{suffix}.cbz"
        _write_cbz(source)
        ids.insert(
            0,
            await _seed_adjacent_reader_issue(
                sec_db,
                current_issue_id=last,
                source=source,
                number=number,
                exact_number=f"{number}{suffix}",
            ),
        )
    if not suffixes[0]:  # Older libraries may have only the numeric value on a bare issue.
        async with sec_db.begin() as session:
            (await session.get(Issue, ids[0])).issue_number_text = None
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")
    for index, current in enumerate(ids):
        response = await authenticated_client.get(f"/api/v1/reader/issues/{current}/manifest")
        assert response.status_code == 200
        manifest = response.json()
        for field, target in [("previous_issue", index - 1), ("next_issue", index + 1)]:
            neighbor = manifest[field]
            if target < 0 or target >= len(ids):
                assert neighbor is None
            else:
                assert neighbor["issue_id"] == ids[target]
                assert neighbor["issue_label"] == f"#{number}{suffixes[target]}"
    detail = await authenticated_client.get(f"/series/{series_id}")
    assert f'href="/issues/{ids[0]}?read=1"' in detail.text


@pytest.mark.asyncio
async def test_shared_page_save_advances_only_an_exact_arc_bookmark(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_app: object,
    tmp_path: Path,
) -> None:
    path = tmp_path / "chapter.cbz"
    _write_cbz(path, page_count=3)
    issue_id = await _seed_reader_issue(sec_db, path)
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")
    async with sec_db.begin() as session:
        arc = StoryArc(name="Crossover")
        session.add(arc)
        await session.flush()
        member = IssueStoryArc(
            story_arc_id=arc.id,
            issue_id=issue_id,
            sequence_number=1,
            source_ordinal=1,
            resolution_state=StoryArcResolutionState.RESOLVED,
        )
        session.add(member)
        await session.flush()
        arc_id, entry_id = arc.id, member.id
    manifest_url = f"/api/v1/reader/issues/{issue_id}/manifest"
    manifest = (await authenticated_client.get(manifest_url)).json()
    assert (
        await authenticated_client.get(f"{manifest_url}?reading_series_id=999999")
    ).status_code == 409
    payload = {
        "page_count": 3,
        "page_index": 0,
        "revision": manifest["revision"],
        "story_arc": {"id": arc_id, "entry_id": entry_id},
    }
    resp = await authenticated_client.put(
        manifest["progress_url"], json=payload, headers=_csrf_headers(authenticated_client)
    )
    assert resp.status_code == 200
    assert resp.json().get("arc_bookmark_saved") is True
    assert resp.json().get("arc_available") is None
    assert resp.json().get("series_bookmark_saved") is None
    payload.update(page_index=1, story_arc={"id": arc_id, "entry_id": entry_id + 999})
    stale = await authenticated_client.put(
        manifest["progress_url"], json=payload, headers=_csrf_headers(authenticated_client)
    )
    assert stale.status_code == 200 and stale.json()["arc_bookmark_saved"] is False
    assert stale.json()["arc_available"] is True
    payload["story_arc"]["id"] = arc_id + 999
    absent = await authenticated_client.put(
        manifest["progress_url"], json=payload, headers=_csrf_headers(authenticated_client)
    )
    assert absent.status_code == 200 and absent.json()["arc_bookmark_saved"] is False
    assert absent.json()["arc_available"] is False
    assert (await authenticated_client.get(manifest_url)).json()["initial_page_index"] == 1
    del payload["story_arc"]
    payload["reading_series_id"] = manifest["reading_series_id"] + 999
    moved = await authenticated_client.put(
        manifest["progress_url"], json=payload, headers=_csrf_headers(authenticated_client)
    )
    assert moved.status_code == 200
    assert moved.json()["series_bookmark_saved"] is False and moved.json()["page_index"] == 1
    payload["reading_series_id"] = manifest["reading_series_id"]
    direct = await authenticated_client.put(
        manifest["progress_url"], json=payload, headers=_csrf_headers(authenticated_client)
    )
    assert direct.json().get("series_bookmark_saved") is True
    assert direct.json().get("arc_bookmark_saved") is None


@pytest.mark.asyncio
async def test_arc_manifest_follows_saved_cross_series_order_without_skipping_gaps(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_app: object,
    tmp_path: Path,
) -> None:
    first, second = tmp_path / "first.cbz", tmp_path / "second.cbz"
    for path in (first, second):
        _write_cbz(path)
    a = await _seed_reader_issue(sec_db, first)
    b = await _seed_adjacent_reader_issue(sec_db, current_issue_id=a, source=second)
    other = await _seed_catalog_issue_without_file(sec_db)
    async with sec_db() as session:
        book = await session.get(Issue, b)
        parent = await session.get(Issue, other)
        assert book and parent
        book.series_id = parent.series_id
        arc = StoryArc(name="Crossover")
        session.add(arc)
        await session.flush()
        entries = [
            IssueStoryArc(
                story_arc_id=arc.id,
                issue_id=issue,
                sequence_number=number,
                source_ordinal=i,
                source_issue_title="Lost chapter" if issue is None else None,
                resolution_state=(
                    StoryArcResolutionState.RESOLVED if issue else StoryArcResolutionState.MISSING
                ),
            )
            for i, (number, issue) in enumerate([(30, a), (10, None), (20, b)], 1)
        ]
        session.add_all(entries)
        archive = StoryArc(name="Archived arc", lifecycle=StoryArcLifecycle.ARCHIVED)
        unresolved = StoryArc(name="Unconfirmed arc")
        session.add_all([archive, unresolved])
        await session.flush()
        confirmed = IssueStoryArc(
            story_arc_id=archive.id,
            issue_id=b,
            sequence_number=1,
            source_ordinal=1,
            resolution_state=StoryArcResolutionState.RESOLVED,
        )
        session.add_all(
            [
                confirmed,
                IssueStoryArc(
                    story_arc_id=unresolved.id,
                    issue_id=b,
                    sequence_number=1,
                    source_ordinal=1,
                    resolution_state=StoryArcResolutionState.AMBIGUOUS,
                ),
            ]
        )
        await session.commit()
        arc_id, a_entry, b_entry = arc.id, entries[0].id, entries[2].id
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")
    url = f"/api/v1/reader/issues/{b}/manifest"
    direct = (await authenticated_client.get(url)).json()
    assert direct["next_issue"] is None
    assert direct["story_arc"] is None
    assert direct["reading_arcs"] == [
        {"id": archive.id, "entry_id": confirmed.id, "name": "Archived arc"},
        {"id": arc_id, "entry_id": b_entry, "name": "Crossover"},
    ]
    response = await authenticated_client.get(f"{url}?story_arc_id={arc_id}&entry_id={b_entry}")
    assert response.status_code == 200
    data = response.json()
    assert data["next_issue"] and data["next_issue"]["issue_id"] == a
    assert data["story_arc"]["name"] == "Crossover"
    assert (data["story_arc"]["position"], data["story_arc"]["total"]) == (2, 3)
    assert data["previous_issue"] is None
    assert "Lost chapter" in data["story_arc"]["previous_gap"]
    assert data["progress_url"] == direct["progress_url"]
    forward = (await authenticated_client.get(data["next_issue"]["manifest_url"])).json()
    assert forward["story_arc"]["entry_id"] == a_entry
    assert forward["previous_issue"]["issue_id"] == b
    assert forward["next_issue"] is None and forward["story_arc"]["next_gap"] is None
    assert f"story_arc_id={arc_id}" in forward["issue_detail_url"]
    # Reassign the originating membership without moving it. A stale browser
    # must not treat a different comic at the same entry as the one on screen.
    async with sec_db.begin() as session:
        origin = await session.get(IssueStoryArc, a_entry)
        assert origin is not None
        origin.issue_id = other
    wrong_origin = await authenticated_client.get(forward["previous_issue"]["manifest_url"])
    assert wrong_origin.status_code == 409
    assert wrong_origin.json()["detail"]["code"] == "arc_order_changed"
    async with sec_db.begin() as session:
        origin = await session.get(IssueStoryArc, a_entry)
        assert origin is not None
        origin.issue_id = a
    for invalid, arc_available in (
        (f"story_arc_id={arc_id}&entry_id={a_entry}", True),
        ("story_arc_id=999999", False),
    ):
        missing = await authenticated_client.get(f"{url}?{invalid}")
        assert missing.status_code == 409
        assert missing.json()["detail"]["code"] == "arc_entry_unavailable"
        assert missing.json()["detail"]["arc_available"] is arc_available
    async with sec_db.begin() as session:
        chapter = await session.get(IssueStoryArc, a_entry)
        assert chapter
        chapter.sequence_number = 1
    stale_next = await authenticated_client.get(data["next_issue"]["manifest_url"])
    assert stale_next.status_code == 409
    assert "reading order changed" in stale_next.json()["detail"]["message"]
    # Reordering put the unresolved chapter between A and B. Ordinary navigation
    # must remain blocked even when a distinct, explicitly authorized jump exists.
    a_url = f"/api/v1/reader/issues/{a}/manifest?story_arc_id={arc_id}&entry_id={a_entry}"
    start = (await authenticated_client.get(a_url)).json()
    assert start["next_issue"] is None
    jump = start["story_arc"]["next_available"]
    assert jump["issue_id"] == b
    dest = (await authenticated_client.get(jump["manifest_url"])).json()
    assert dest["previous_issue"] is None
    back = dest["story_arc"]["previous_available"]
    assert (await authenticated_client.get(back["manifest_url"])).json()["issue_id"] == a
    assert (await authenticated_client.get(a_url + "&across_gap_from_issue=1")).status_code == 422
    async with sec_db.begin() as session:
        gap = await session.get(IssueStoryArc, entries[1].id)
        recovered = await session.get(Issue, other)
        assert gap and recovered
        assert gap.resolution_state == StoryArcResolutionState.MISSING
        assert not await session.scalar(select(IssueReaderState.id))
        gap.issue_id = other
        gap.resolution_state = StoryArcResolutionState.RESOLVED
        recovered.status = IssueStatus.OWNED
        root_id = await session.scalar(
            select(LibraryFile.library_root_id).where(LibraryFile.issue_id == a)
        )
        ready = tmp_path / "recovered.cbz"
        _write_cbz(ready)
        session.add(
            LibraryFile(
                issue_id=other,
                library_root_id=root_id,
                file_path=str(ready),
                file_name=ready.name,
                file_size=ready.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(UTC),
                match_confidence=MatchConfidence.HIGH,
            )
        )
    assert (await authenticated_client.get(jump["manifest_url"])).status_code == 409
    assert (await authenticated_client.get(back["manifest_url"])).status_code == 409
    refreshed = (await authenticated_client.get(a_url)).json()
    assert refreshed["next_issue"]["issue_id"] == other
    assert refreshed["story_arc"]["next_available"] is None


@pytest.mark.asyncio
async def test_damaged_chapter_offers_only_a_current_directed_arc_neighbor(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_app: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    files = [tmp_path / f"{n}.cbz" for n in range(3)]
    for path in files:
        _write_cbz(path)
    a = await _seed_reader_issue(sec_db, files[0])
    b = await _seed_adjacent_reader_issue(sec_db, current_issue_id=a, source=files[1])
    c = await _seed_adjacent_reader_issue(sec_db, current_issue_id=a, source=files[2], number=3)
    async with sec_db.begin() as session:
        arc = StoryArc(name="Damaged chapter")
        session.add(arc)
        await session.flush()
        entries = [
            IssueStoryArc(
                story_arc_id=arc.id,
                issue_id=issue,
                sequence_number=i,
                source_ordinal=i,
                resolution_state=StoryArcResolutionState.RESOLVED,
            )
            for i, issue in enumerate((a, b, c), 1)
        ]
        session.add_all(entries)
    service = ReaderContentService(cache_dir=tmp_path / "cache")
    sec_app.state.reader_content_service = service
    url = f"/api/v1/reader/issues/{b}/manifest"
    context = f"{url}?story_arc_id={arc.id}&entry_id={entries[1].id}"
    forward = f"{context}&after_entry={entries[0].id}&from_issue={a}"
    backwards = f"{context}&before_entry={entries[2].id}&from_issue={c}"
    # Links from an older tab that lack the origin issue must fail closed.
    assert (
        await authenticated_client.get(f"{context}&after_entry={entries[0].id}")
    ).status_code == 409
    get = authenticated_client.get
    files[1].unlink()
    assert "arc_continuation" not in (await get(url)).json()["detail"]
    assert "arc_continuation" not in (await get(context)).json()["detail"]
    for origin, expected in [(forward, c), (backwards, a)]:
        failure = await get(origin)
        assert failure.status_code == 404
        target = failure.json()["detail"]["arc_continuation"]
        assert target["issue_id"] == expected
        assert (await get(target["manifest_url"])).json()["issue_id"] == expected
    assert (await get(f"{context}&after_entry={entries[2].id}")).status_code == 409
    _write_cbz(files[1])
    assert (await get(forward)).json()["issue_id"] == b
    monkeypatch.setattr(service, "get_page", AsyncMock(side_effect=ReaderWorkerBusyError))
    busy = await get(forward)
    assert busy.status_code == 503
    assert "arc_continuation" not in busy.json()["detail"]
    async with sec_db() as session:
        assert not await session.scalar(select(IssueReaderState.id))


@pytest.mark.asyncio
async def test_completion_is_idempotent_emits_after_commit_and_isolates_handler_failure(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_user: object,
    sec_app: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pullbox.api.v1 import reader as reader_api

    source = tmp_path / "book.cbz"
    _write_cbz(source)
    issue_id = await _seed_reader_issue(sec_db, source)
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")
    assert hasattr(sec_user, "id")
    observed: list[tuple[str, bool]] = []
    bus = EventBus()

    async def observe(event: object) -> None:
        async with sec_db() as session:
            state = (
                await session.execute(
                    select(IssueReaderState).where(IssueReaderState.issue_id == issue_id)
                )
            ).scalar_one_or_none()
        observed.append(
            (type(event).__name__, state is not None and state.completed_at is not None)
        )

    def fail_handler(_event: object) -> None:
        raise RuntimeError("subscriber failed")

    monkeypatch.setattr(reader_api, "get_event_bus", lambda: bus, raising=False)

    denied = await authenticated_client.put(
        f"/api/v1/reader/issues/{issue_id}/completion",
        json={"completed": True},
    )
    bus.subscribe(ReaderCompletionChanged, observe)
    bus.subscribe(ReaderCompletionChanged, fail_handler)
    marked = await authenticated_client.put(
        f"/api/v1/reader/issues/{issue_id}/completion",
        json={"completed": True},
        headers=_csrf_headers(authenticated_client),
    )
    repeated = await authenticated_client.put(
        f"/api/v1/reader/issues/{issue_id}/completion",
        json={"completed": True},
        headers=_csrf_headers(authenticated_client),
    )

    assert denied.status_code == 403
    assert marked.status_code == 200
    assert marked.json()["changed"] is True
    assert marked.json()["state"]["completed_at"] is not None
    assert repeated.status_code == 200
    assert repeated.json()["changed"] is False
    assert repeated.json()["state"]["state_version"] == marked.json()["state"]["state_version"]
    assert observed == [("ReaderCompletionChanged", True)]


@pytest.mark.asyncio
async def test_want_to_read_requires_readability_only_when_adding(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
) -> None:
    issue_id = await _seed_catalog_issue_without_file(sec_db)
    endpoint = f"/api/v1/reader/issues/{issue_id}/want-to-read"

    rejected = await authenticated_client.put(
        endpoint,
        json={"want_to_read": True},
        headers=_csrf_headers(authenticated_client),
    )
    removed = await authenticated_client.put(
        endpoint,
        json={"want_to_read": False},
        headers=_csrf_headers(authenticated_client),
    )
    missing = await authenticated_client.put(
        "/api/v1/reader/issues/999999/want-to-read",
        json={"want_to_read": False},
        headers=_csrf_headers(authenticated_client),
    )

    assert rejected.status_code == 409
    assert rejected.json()["detail"]["code"] == "issue_not_readable"
    assert removed.status_code == 200
    assert removed.json()["changed"] is True
    assert removed.json()["state"]["want_to_read"] is False
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_want_to_read_is_idempotent_and_emits_only_effective_changes(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_app: object,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pullbox.api.v1 import reader as reader_api

    source = tmp_path / "book.cbz"
    _write_cbz(source)
    issue_id = await _seed_reader_issue(sec_db, source)
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")
    events: list[ReaderWantToReadChanged] = []
    bus = EventBus()
    bus.subscribe(ReaderWantToReadChanged, events.append)
    monkeypatch.setattr(reader_api, "get_event_bus", lambda: bus)
    endpoint = f"/api/v1/reader/issues/{issue_id}/want-to-read"

    added = await authenticated_client.put(
        endpoint,
        json={"want_to_read": True},
        headers=_csrf_headers(authenticated_client),
    )
    repeated = await authenticated_client.put(
        endpoint,
        json={"want_to_read": True},
        headers=_csrf_headers(authenticated_client),
    )
    removed = await authenticated_client.put(
        endpoint,
        json={"want_to_read": False},
        headers=_csrf_headers(authenticated_client),
    )

    assert added.json()["changed"] is True
    assert repeated.json()["changed"] is False
    assert repeated.json()["state"]["state_version"] == 1
    assert removed.json()["changed"] is True
    assert removed.json()["state"]["state_version"] == 2
    assert [event.enabled for event in events] == [True, False]
    assert all(event.issue_id == issue_id for event in events)


@pytest.mark.asyncio
async def test_manifest_never_projects_another_users_state(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_app: object,
    tmp_path: Path,
) -> None:
    source = tmp_path / "book.cbz"
    _write_cbz(source)
    issue_id = await _seed_reader_issue(sec_db, source)
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")
    async with sec_db() as session:
        other = User(
            username="other-reader",
            password_hash=AuthService.hash_password("Test@1234"),
        )
        session.add(other)
        await session.flush()
        session.add(
            IssueReaderState(
                user_id=other.id,
                issue_id=issue_id,
                completed_at=datetime.now(UTC),
                completion_updated_at=datetime.now(UTC),
                want_to_read=True,
                want_to_read_updated_at=datetime.now(UTC),
            )
        )
        await session.commit()

    response = await authenticated_client.get(f"/api/v1/reader/issues/{issue_id}/manifest")

    assert response.status_code == 200
    assert response.json()["state"]["completed_at"] is None
    assert response.json()["state"]["want_to_read"] is False
    assert response.json()["state"]["state_version"] == 0


@pytest.mark.asyncio
async def test_reader_mutation_schema_is_strict(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
) -> None:
    issue_id = await _seed_catalog_issue_without_file(sec_db)

    response = await authenticated_client.put(
        f"/api/v1/reader/issues/{issue_id}/completion",
        json={"completed": "yes"},
        headers=_csrf_headers(authenticated_client),
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_failed_commit_emits_no_reader_event(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from pullbox.api.v1 import reader as reader_api

    issue_id = await _seed_catalog_issue_without_file(sec_db)
    emitted: list[ReaderCompletionChanged] = []
    bus = EventBus()
    bus.subscribe(ReaderCompletionChanged, emitted.append)
    monkeypatch.setattr(reader_api, "get_event_bus", lambda: bus)

    def failing_factory() -> object:
        @asynccontextmanager
        async def session_context() -> AsyncIterator[AsyncSession]:
            async with sec_db() as session:
                session.commit = AsyncMock(side_effect=RuntimeError("commit failed"))  # type: ignore[method-assign]
                yield session

        return session_context()

    monkeypatch.setattr(reader_api, "get_request_session_factory", lambda _request: failing_factory)

    with pytest.raises(RuntimeError, match="commit failed"):
        await authenticated_client.put(
            f"/api/v1/reader/issues/{issue_id}/completion",
            json={"completed": True},
            headers=_csrf_headers(authenticated_client),
        )

    assert emitted == []


@pytest.mark.asyncio
async def test_reader_state_mutations_accept_api_key_without_csrf(
    sec_app: object,
    sec_api_key: str,
    sec_db: async_sessionmaker[AsyncSession],
) -> None:
    issue_id = await _seed_catalog_issue_without_file(sec_db)
    transport = ASGITransport(app=sec_app)  # type: ignore[arg-type]
    async with AsyncClient(
        transport=transport,
        base_url="http://testserver",
        headers={"X-API-Key": sec_api_key},
    ) as client:
        response = await client.put(
            f"/api/v1/reader/issues/{issue_id}/completion",
            json={"completed": True},
        )

    assert response.status_code == 200
    assert response.json()["state"]["completed_at"] is not None


@pytest.mark.asyncio
async def test_page_get_and_manifest_do_not_create_progress_state(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_user: object,
    sec_app: object,
    tmp_path: Path,
) -> None:
    from sqlalchemy import select

    from pullbox.models.reader import IssueReaderState

    source = tmp_path / "book.cbz"
    _write_cbz(source)
    issue_id = await _seed_reader_issue(sec_db, source)
    sec_app.state.reader_content_service = ReaderContentService(cache_dir=tmp_path / "cache")
    manifest = (await authenticated_client.get(f"/api/v1/reader/issues/{issue_id}/manifest")).json()

    await authenticated_client.get(manifest["page_url_template"].replace("{page_index}", "1"))

    async with sec_db() as session:
        rows = list((await session.execute(select(IssueReaderState))).scalars().all())
    assert rows == []


@pytest.mark.asyncio
async def test_reader_worker_saturation_is_retryable_without_internal_details(
    authenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_app: object,
    tmp_path: Path,
) -> None:
    source = tmp_path / "book.cbz"
    _write_cbz(source)
    issue_id = await _seed_reader_issue(sec_db, source)
    service = ReaderContentService(cache_dir=tmp_path / "cache")
    service.get_manifest = AsyncMock(  # type: ignore[method-assign]
        side_effect=ReaderWorkerBusyError
    )
    sec_app.state.reader_content_service = service

    response = await authenticated_client.get(f"/api/v1/reader/issues/{issue_id}/manifest")

    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json()["detail"]["code"] == "reader_busy"


@pytest.mark.asyncio
async def test_reader_can_be_emergency_disabled_without_exposing_routes(
    authenticated_client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from pullbox.api.v1 import reader as reader_api

    monkeypatch.setattr(
        reader_api,
        "get_settings",
        lambda: SimpleNamespace(reader_enabled=False),
    )

    response = await authenticated_client.get("/api/v1/reader/issues/1/manifest")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_reader_capabilities_and_safe_cache_clear_are_private(
    authenticated_client: AsyncClient,
    unauthenticated_client: AsyncClient,
    sec_db: async_sessionmaker[AsyncSession],
    sec_app: object,
    tmp_path: Path,
) -> None:
    source = tmp_path / "book.cbz"
    _write_cbz(source)
    issue_id = await _seed_reader_issue(sec_db, source)
    service = ReaderContentService(cache_dir=tmp_path / "cache")
    sec_app.state.reader_content_service = service
    manifest = (await authenticated_client.get(f"/api/v1/reader/issues/{issue_id}/manifest")).json()
    await authenticated_client.get(manifest["page_url_template"].replace("{page_index}", "0"))

    denied = await unauthenticated_client.get("/api/v1/reader/capabilities")
    capabilities = await authenticated_client.get("/api/v1/reader/capabilities")
    csrf_denied = await authenticated_client.delete("/api/v1/reader/cache")
    session_token = authenticated_client.cookies.get(SESSION_COOKIE_NAME) or ""
    csrf = AuthService.get_csrf_token_from_session(session_token) or ""
    cleared = await authenticated_client.delete(
        "/api/v1/reader/cache",
        headers={"X-CSRF-Token": csrf},
    )

    assert denied.status_code == 401
    assert capabilities.status_code == 200
    payload = capabilities.json()
    assert {item["format"] for item in payload["formats"]} == {
        "cbz",
        "cbr",
        "cb7",
        "cbt",
        "pdf",
    }
    assert all(isinstance(item["available"], bool) for item in payload["formats"])
    assert payload["cache"]["cache_file_count"] == 1
    assert str(tmp_path) not in capabilities.text
    assert csrf_denied.status_code == 403
    assert cleared.status_code == 200
    assert cleared.json()["files_removed"] == 1
