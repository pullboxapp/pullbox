"""Reading and comic reader qualification on disposable SQLite and PostgreSQL libraries."""

import asyncio
from datetime import UTC, datetime

import pytest
from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import event, select

from pullbox.api.v1 import reader
from pullbox.config import get_settings
from pullbox.core.page_sources import ReaderResourceLimits
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot, MatchConfidence
from pullbox.models.series import Series
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcResolutionState
from pullbox.models.user import User
from pullbox.schemas.reader import ReaderArcPosition, ReaderManifestResponse, ReaderProgressUpdate
from pullbox.services.reader_arc_bookmarks import load_arc_read_action
from pullbox.services.reader_content_service import ReaderContentService
from pullbox.services.reader_state_service import load_reader_state, update_reader_progress
from pullbox.services.reading_query_service import load_series_read_action, reading_details
from pullbox.ui.dashboard_routes import load_dashboard_continue_reading
from pullbox.ui.reading_presenters import present_reading_issues
from pullbox.ui.reading_routes import load_reading_page
from tests.integration.test_reader_file_continuity import _write_cbz


async def _library(factory, root, count=2):
    async with factory.begin() as session:
        users = [User(username=name, password_hash="unused") for name in ("one", "two")]
        series = Series(title="Reading", sort_title="reading")
        arc = StoryArc(name="Reading order")
        folder = LibraryRoot(name="Reading", path=str(root))
        session.add_all([*users, series, arc, folder])
        await session.flush()
        issues = [
            Issue(
                series_id=series.id,
                issue_number=n,
                issue_number_text=f"{n}A",
                status=IssueStatus.OWNED,
                page_count=32,
            )
            for n in range(1, count + 1)
        ]
        session.add_all(issues)
        await session.flush()
        entries = []
        for n, issue in enumerate(issues, 1):
            path = root / f"{n}.cbz"
            _write_cbz(path, page_count=5)
            session.add(
                LibraryFile(
                    issue_id=issue.id,
                    library_root_id=folder.id,
                    file_path=str(path),
                    file_name=path.name,
                    file_format=FileFormat.CBZ,
                    file_size=path.stat().st_size,
                    file_modified_at=datetime.now(UTC),
                    page_count=5,
                    match_confidence=MatchConfidence.MANUAL,
                )
            )
            entries.append(
                IssueStoryArc(
                    story_arc_id=arc.id,
                    issue_id=issue.id,
                    sequence_number=n,
                    source_ordinal=n,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                )
            )
        session.add_all(entries)
    return users, entries


def _request(factory, tmp_path):
    app = FastAPI()
    app.state.db_session_factory = factory
    app.state.reader_content_service = ReaderContentService(
        cache_dir=tmp_path / "cache", limits=ReaderResourceLimits.from_settings(get_settings())
    )
    return Request({"type": "http", "app": app})


async def _manifest(request, entry, user):
    response = await reader.reader_manifest(request, entry.issue_id, user)
    return ReaderManifestResponse.model_validate_json(response.body)


@pytest.mark.parametrize("in_arc", [False, True], ids=["series", "arc"])
async def test_progress_and_exact_bookmark_commit_together_across_reconnect(
    identity_probe_db, tmp_path, monkeypatch, in_arc
):
    engine, factory, _ = identity_probe_db
    (one, two), (first, second) = await _library(factory, tmp_path)
    request = _request(factory, tmp_path)
    series_id = (await _manifest(request, first, one)).reading_series_id
    arc_id = first.story_arc_id

    async def save(user, entry, page, *, arc):
        manifest = await _manifest(request, entry, user)
        assert manifest.page_count == 5
        payload = ReaderProgressUpdate(
            revision=manifest.revision,
            page_index=page,
            page_count=manifest.page_count,
            story_arc=ReaderArcPosition(id=arc_id, entry_id=entry.id) if arc else None,
        )
        result = await reader.reader_progress(request, entry.issue_id, payload, user)
        assert (result.arc_bookmark_saved, result.series_bookmark_saved) == (
            (True, None) if arc else (None, True)
        )

    await save(one, first, 1, arc=False)
    await save(one, second, 2, arc=True)
    await save(two, first, 3, arc=True)
    await save(two, second, 1, arc=False)

    # Simulate interruption after both writes but before the endpoint commits.
    name = "save_arc_bookmark" if in_arc else "save_series_bookmark"
    original = getattr(reader, name)

    async def interrupt(*args, **kwargs):
        assert await original(*args, **kwargs)
        raise RuntimeError("interrupted save")

    with monkeypatch.context() as patch:
        patch.setattr(reader, name, interrupt)
        with pytest.raises(RuntimeError, match="interrupted save"):
            await save(one, first if in_arc else second, 0, arc=in_arc)
    await engine.dispose()
    request = _request(factory, tmp_path)
    for user, series_target, arc_target, pages in (
        (one, first, second, (1, 2)),
        (two, second, first, (3, 1)),
    ):
        async with factory() as session:
            series = await load_series_read_action(session, user_id=user.id, series_id=series_id)
            arc = await load_arc_read_action(session, user_id=user.id, arc_id=arc_id)
            assert series.resume and series.issue_id == series_target.issue_id
            assert arc.resume and (arc.entry_id, arc.issue_id) == (
                arc_target.id,
                arc_target.issue_id,
            )
        for entry, page in zip((first, second), pages, strict=True):
            assert (await _manifest(request, entry, user)).initial_page_index == page


async def test_replaced_file_rejects_old_tab_and_restores_resume_when_pagination_returns(
    identity_probe_db, tmp_path
):
    engine, factory, _ = identity_probe_db
    (user, _), (entry, _) = await _library(factory, tmp_path)
    request = _request(factory, tmp_path)
    issue_id = entry.issue_id
    old = await _manifest(request, entry, user)
    progress = ReaderProgressUpdate(revision=old.revision, page_index=3, page_count=5)
    await reader.reader_progress(request, issue_id, progress, user)
    async with factory() as session:
        saved = await load_reader_state(session, user_id=user.id, issue_id=issue_id)
        assert saved and saved.last_page_index == 3

    for page_count in (2, 5):
        async with factory.begin() as session:
            file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == issue_id))
            path = tmp_path / file.file_name
            _write_cbz(path, page_count=page_count)
            file.page_count = page_count
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.now(UTC)
        await engine.dispose()
        request = _request(factory, tmp_path)
        current = await _manifest(request, entry, user)
        assert current.page_count == page_count
        assert current.initial_page_index == (0 if page_count == 2 else 3)
        if page_count == 2:
            late = progress.model_copy(update={"page_index": 4, "completion_candidate": True})
            with pytest.raises(HTTPException) as conflict:
                await reader.reader_progress(request, issue_id, late, user)
            assert conflict.value.status_code == 409
            assert conflict.value.detail["code"] == "stale_revision"
        async with factory() as session:
            assert await load_reader_state(session, user_id=user.id, issue_id=issue_id) == saved
            shelf = await load_dashboard_continue_reading(session, user_id=user.id)
            assert [card.issue_id for card in shelf] == ([] if page_count == 2 else [issue_id])
            action = await load_series_read_action(
                session, user_id=user.id, series_id=old.reading_series_id
            )
            assert action.resume and action.issue_id == issue_id


async def test_parallel_private_shelves_match_dashboard_without_per_card_queries(
    identity_probe_db, tmp_path
):
    engine, factory, _ = identity_probe_db
    (one, two), entries = await _library(factory, tmp_path, count=25)
    labels = {entry.issue_id: f"#{n}A" for n, entry in enumerate(entries, 1)}

    async def seed(user, targets):
        async with factory.begin() as session:
            for entry in targets:
                await update_reader_progress(
                    session,
                    user_id=user.id,
                    issue_id=entry.issue_id,
                    page_index=2,
                    page_count=5,
                    completion_candidate=False,
                    revision="test",
                    expected_revision="test",
                    expected_page_count=5,
                )

    async def read(user):
        async with factory() as session:
            shelf = await load_reading_page(
                session, user_id=user.id, view="continue", page=1, per_page=24
            )
            cards = present_reading_issues(
                await reading_details(session, shelf.items), view="continue"
            )
            dashboard = await load_dashboard_continue_reading(session, user_id=user.id)
            assert len(cards) == shelf.total
            assert len(dashboard) == min(len(cards), 8)
            for card, tile in zip(cards[:8], dashboard, strict=True):
                assert card.issue_id == tile.issue_id
                assert card.issue_label == tile.issue_label == labels[card.issue_id]
                assert card.state_label == tile.state_label
                assert card.progress_percent == tile.progress_percent == 60
                assert card.primary_url == tile.primary_url
            return {card.issue_id for card in cards}

    await seed(one, entries[:1])
    await seed(two, entries[-1:])
    statements = []

    def record(conn, cursor, statement, parameters, context, many):
        statements.append(statement.split(None, 1)[0].upper())

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert await read(one) == {entries[0].issue_id}
        assert set(statements) <= {"SELECT", "WITH"}
        cost = len(statements)
        await seed(one, entries[1:-1])
        await engine.dispose()
        statements.clear()
        tabs = await asyncio.gather(*(read(user) for user in (one, two) * 3))
        assert tabs == [{e.issue_id for e in entries[:-1]}, {entries[-1].issue_id}] * 3
        assert set(statements) <= {"SELECT", "WITH"}
        assert len(statements) == 6 * cost
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
