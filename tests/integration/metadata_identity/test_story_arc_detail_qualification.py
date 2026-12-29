"""Story Arc Details qualification on disposable SQLite and PostgreSQL libraries."""

from sqlalchemy import event

from pullbox.api.v1 import reader
from pullbox.models.issue import Issue
from pullbox.models.publisher import Publisher
from pullbox.models.series import Series
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcResolutionState
from pullbox.schemas.reader import ReaderArcPosition, ReaderProgressUpdate
from pullbox.services.reader_arc_bookmarks import load_arc_read_action
from pullbox.services.story_arc_service import StoryArcService
from pullbox.ui.story_arc_presenters import load_story_arc_detail, load_story_arc_list_page
from tests.integration.metadata_identity.test_reader_qualification import (
    _library,
    _manifest,
    _request,
)


async def _registry(session, user_id, size):
    return await load_story_arc_list_page(
        session, q=None, monitored=None, lifecycle=None, page=1, per_page=size, user_id=user_id
    )


async def test_private_progress_and_bookmarks_follow_reordered_chapters_across_pages(
    identity_probe_db, tmp_path
):
    engine, factory, _ = identity_probe_db
    (one, two), (first, second) = await _library(factory, tmp_path)
    originals = {p: p.read_bytes() for p in tmp_path.glob("*.cbz")}
    assert len(originals) == 2
    aid = first.story_arc_id
    request = _request(factory, tmp_path)

    async def save(user, entry, index, *, complete=False):
        manifest = await _manifest(request, entry, user)
        assert manifest.page_count == 5  # The catalog count is 32.
        progress = ReaderProgressUpdate(
            revision=manifest.revision,
            page_index=index,
            page_count=manifest.page_count,
            completion_candidate=complete,
            story_arc=ReaderArcPosition(id=aid, entry_id=entry.id),
        )
        result = await reader.reader_progress(request, entry.issue_id, progress, user)
        assert result.arc_bookmark_saved and result.series_bookmark_saved is None

    await save(one, first, 4, complete=True)
    await save(one, second, 2)
    await save(two, first, 1)
    async with factory.begin() as session:
        arc = await session.get(StoryArc, aid)
        await StoryArcService().reorder_memberships(
            session,
            aid,
            ordered_membership_ids=[second.id, first.id],
            expected_revision=arc.revision,
        )
        issue = await session.get(Issue, second.issue_id)
        issue.title = "Current title"
        member = await session.get(IssueStoryArc, second.id)
        member.source_issue_title = "Historical title"
        member.source_issue_number_text = "2AU"

    await engine.dispose()
    for user, target, completed, progress in (
        (one, second, 1, "Page 3/5"),
        (two, first, 0, "Page 2/5"),
    ):
        async with factory() as session:
            registry = await _registry(session, user.id, 25)
            pages = [
                await load_story_arc_detail(
                    session, story_arc_id=aid, page=n, per_page=1, user_id=user.id
                )
                for n in (1, 2)
            ]
            for view in (registry.items[0], *pages):
                assert (view.read_count, view.readable_count, view.owned_count) == (completed, 2, 2)
                assert view.review_count == view.search_eligible_count == 0
            rows = [p.memberships[0] for p in pages]
            assert [row.id for row in rows] == [second.id, first.id]
            assert (rows[0].issue_title, rows[0].exact_issue_number) == ("Current title", "2AU")
            assert rows[1].reading.completed == bool(completed)
            assert [r.id for r in rows if r.reading.progress_label == progress] == [target.id]
            assert all(not r.reading.progress_label for r in rows if r.id != target.id)
            action = await load_arc_read_action(session, user_id=user.id, arc_id=aid)
            assert action.resume and (action.entry_id, action.issue_id) == (
                target.id,
                target.issue_id,
            )
            assert not session.dirty
    assert {p: p.read_bytes() for p in tmp_path.glob("*.cbz")} == originals


async def test_paged_metadata_uses_bounded_reads_and_includes_off_page_evidence(identity_probe_db):
    engine, factory, _ = identity_probe_db
    async with factory.begin() as session:
        publisher = Publisher(name="Marvel")
        session.add(publisher)
        await session.flush()
        series = Series(title="Library", sort_title="library", publisher_id=publisher.id)
        arcs = [StoryArc(name=f"Arc {i:03}", comicvine_id=1000 + i) for i in range(100)]
        session.add_all([series, *arcs])
        await session.flush()
        issues = [Issue(series_id=series.id, issue_number=n) for n in range(1, 101)]
        session.add_all(issues)
        await session.flush()
        aid = arcs[0].id
        for n, issue in enumerate(issues, 1):
            for arc in (arcs[0],) if n == 1 else (arcs[0], arcs[n - 1]):
                session.add(
                    IssueStoryArc(
                        story_arc_id=arc.id,
                        issue_id=issue.id,
                        sequence_number=n,
                        source_ordinal=n,
                        resolution_state=StoryArcResolutionState.RESOLVED,
                        source_series_name="Old name",
                    )
                )
        session.add(
            IssueStoryArc(
                story_arc_id=aid,
                sequence_number=101,
                source_ordinal=101,
                resolution_state=StoryArcResolutionState.MISSING,
                source_series_name="Unresolved series",
                source_issue_number_text="1AU",
            )
        )

    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.split()[0].upper())

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        costs = {}
        for size in (1, 50, 100):
            async with factory() as session:
                statements.clear()
                registry = await _registry(session, 1, size)
                registry_cost = len(statements)
                assert len(registry.items) == size
                assert registry.items[0].id == aid and registry.items[0].publisher_name is None
                assert all(item.publisher_name == "Marvel Comics" for item in registry.items[1:])
                detail = await load_story_arc_detail(
                    session, story_arc_id=aid, page=1, per_page=size, user_id=1
                )
                costs[size] = registry_cost, len(statements) - registry_cost
                assert set(statements) <= {"SELECT", "WITH"}
                assert len(detail.memberships) == size
                assert all(row.series_name == "Library" for row in detail.memberships)
                assert detail.provider.url == "https://comicvine.gamespot.com/story-arc/4045-1000/"
                assert detail.publishers.display is None
                assert detail.missing_count == detail.review_count == 1
                assert not session.dirty
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    # Visible reader states are batched in groups of 50.
    assert costs[1] == costs[50]
    assert costs[100][0] == costs[1][0]
    assert costs[100][1] <= costs[1][1] + 1
