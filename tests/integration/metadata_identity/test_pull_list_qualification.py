"""Offline qualification across Pull List, Intervention and acquisition restarts."""

import asyncio
from datetime import date
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, select
from starlette.requests import Request

from pullbox.core.events import EventBus
from pullbox.models import (
    DownloadHistory,
    DownloadState,
    Issue,
    IssueStatus,
    LibraryRoot,
    Series,
    SeriesInterest,
    SeriesInterestState,
    User,
)
from pullbox.models.download import DownloadClientType
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcResolutionState
from pullbox.services.pull_list import (
    ResumeChangedError,
    confirm_resume,
    issue_counts,
    resume_impact,
)
from pullbox.services.search_targets import (
    load_series_wanted_search_targets,
    load_wanted_issue_search_targets,
    wanted_target_still_eligible,
)
from pullbox.services.series_interest import cancel_watch
from pullbox.services.series_service import SeriesService
from pullbox.services.story_arc_search_targets import load_story_arc_missing_search_targets
from pullbox.ui import pull_list_routes
from pullbox.ui.intervention_context_loaders import load_intervention_queue_context
from pullbox.ui.pull_list_attention import load_attention
from tests.integration.metadata_identity.test_whats_new_issue_state import add_file
from tests.unit.test_pull_list_ui_route_branches import (
    configured_pull_list_routes,  # noqa: F401
)


async def test_client_holds_invalidate_preview_and_only_one_tab_can_resume(identity_probe_db):
    """A client takes work between preview and save; a new confirmation races another tab."""
    engine, factory, _ = identity_probe_db
    async with factory.begin() as session:
        series = Series(title="Transfers", sort_title="Transfers", monitored=False)
        session.add(series)
        await session.flush()
        sid = series.id
        issues = [
            Issue(series_id=sid, issue_number=n, status=IssueStatus.SKIPPED)
            for n in range(1, len(DownloadClientType) + 2)
        ]
        session.add_all(issues)
        await session.flush()
        free = issues[-1].id
        preview = await resume_impact(session, sid)
        assert preview.new_wanted == len(issues)

    # Include a completed download awaiting import, not just running transfers.
    states = {
        DownloadClientType.SABNZBD: DownloadState.COMPLETED,
        DownloadClientType.NZBGET: DownloadState.SENT,
        DownloadClientType.QBITTORRENT: DownloadState.PAUSED,
        DownloadClientType.TRANSMISSION: DownloadState.DOWNLOADING,
        DownloadClientType.DELUGE: DownloadState.QUEUED,
        DownloadClientType.DIRECT: DownloadState.RETRY_PENDING,
        DownloadClientType.AIRDCPP: DownloadState.FINALIZING,
    }
    async with factory.begin() as session:
        for issue, client in zip(issues[:-1], DownloadClientType, strict=True):
            session.add(
                DownloadHistory(
                    issue_id=issue.id,
                    title=client.value,
                    state=states[client],
                    download_client=client,
                    download_url=f"https://example.test/{client.value}",
                )
            )
    await engine.dispose()
    with pytest.raises(ResumeChangedError):
        async with factory.begin() as session:
            await confirm_resume(session, sid, preview.token)
    async with factory() as session:
        assert not (await session.get(Series, sid)).monitored
        fresh = await resume_impact(session, sid)
        assert fresh.new_ids == {free}

    # Simulate a restart between changing the issues and committing the transaction.
    async with factory() as session:
        assert await confirm_resume(session, sid, fresh.token) == [(free, sid)]
        await session.rollback()
    await engine.dispose()

    async def submit():
        try:
            async with factory.begin() as session:
                return await confirm_resume(session, sid, fresh.token)
        except ResumeChangedError:
            return None

    results = await asyncio.gather(submit(), submit())
    assert results.count(None) == 1 and results.count([(free, sid)]) == 1
    await engine.dispose()
    async with factory.begin() as session:
        counts = (await session.execute(select(issue_counts()))).one()
        assert (counts.downloading_count, counts.wanted_count, counts.due_count) == (
            len(states),
            1,
            1,
        )
        assert (await session.get(Series, sid)).monitored
        targets = await load_series_wanted_search_targets(session, sid, manual=True)
        assert [t.issue_id for t in targets] == [free]
        service = SeriesService(metadata_service=AsyncMock(), event_bus=EventBus())
        await service.toggle_monitoring(session, sid, False)
        assert not (await session.get(Series, sid)).monitored
        assert set(await session.scalars(select(Issue.status))) == {IssueStatus.SKIPPED}
        transfers = await session.execute(
            select(DownloadHistory.download_client, DownloadHistory.state)
        )
        assert dict(transfers.all()) == states


async def test_arc_review_hold_release_and_file_arrival_survive_reconnect(
    identity_probe_db, tmp_path
):
    """A paused series can have monitored chapters; neither review nor ownership is optional."""
    engine, factory, _ = identity_probe_db
    async with factory.begin() as session:
        series = Series(title="Chapters", sort_title="Chapters", monitored=False)
        root = LibraryRoot(name="Comics", path=str(tmp_path))
        arc = StoryArc(name="Independent", monitored=True)
        session.add_all([series, root, arc])
        await session.flush()
        sid, aid = series.id, arc.id
        issues = [
            Issue(series_id=sid, issue_number=n, status=IssueStatus.SKIPPED) for n in (1, 2, 3)
        ]
        issues[1].store_date = date(2100, 1, 1)
        issues[1].release_date = date(2000, 1, 1)
        issues[2].manual_skip = True
        session.add_all(issues)
        await session.flush()
        current, future, skipped = (i.id for i in issues)
        for n, issue in enumerate(issues, 1):
            session.add(
                IssueStoryArc(
                    issue_id=issue.id,
                    story_arc_id=aid,
                    sequence_number=n,
                    source_ordinal=n,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                )
            )
        match = PendingMatch(
            issue_id=current,
            release_title="Chapters #1",
            confidence="medium",
            download_url="https://example.test/chapter",
        )
        session.add(match)
        await session.flush()
        mid = match.id

    await engine.dispose()
    async with factory.begin() as session:
        counts = (await session.execute(select(issue_counts()))).one()
        assert (counts.wanted_count, counts.arc_count, counts.review_arc_count) == (0, 2, 1)
        info = (await load_attention(session, {sid}))[sid]
        assert info.matches == {current}
        assert set(info.issues) == {current, future}
        queue = await load_intervention_queue_context(session, search_query=f"series:{sid}")
        assert [m.id for m in queue["pending_matches"]] == [mid]
        assert not await load_wanted_issue_search_targets(session)
        manual = await load_story_arc_missing_search_targets(session, aid, manual=True)
        assert [t.issue_id for t in manual] == [future]
        (await session.get(PendingMatch, mid)).status = PendingMatchStatus.REJECTED

    await engine.dispose()
    async with factory.begin() as session:
        assert not await load_series_wanted_search_targets(session, sid, manual=True)
        (target,) = await load_wanted_issue_search_targets(session)
        assert target.issue_id == current
        info = (await load_attention(session, {sid}))[sid]
        assert not info.matches and info.arcs == {aid: "Independent"}
        # A file is registered while the search is in flight, before status catches up.
        await add_file(session, root, await session.get(Issue, current))

    await engine.dispose()
    async with factory() as session:
        assert not await wanted_target_still_eligible(
            session, target, search_log_id=1, manual=False, series_only=False
        )
        assert not await load_wanted_issue_search_targets(session)
        counts = (await session.execute(select(issue_counts()))).one()
        assert (counts.owned_count, counts.review_count, counts.arc_count) == (1, 0, 1)
        assert set((await load_attention(session, {sid}))[sid].issues) == {future}
        assert (await session.get(Issue, skipped)).manual_skip
        assert not (await session.get(Series, sid)).monitored
        assert (await session.get(StoryArc, aid)).monitored


@pytest.mark.usefixtures("configured_pull_list_routes")
async def test_paused_review_pages_batch_watches_and_recheck_links_after_restart(
    identity_probe_db, monkeypatch
):
    """Paging same-title runs must not fan out queries or guess Watch ownership."""
    engine, factory, _ = identity_probe_db
    settings = pull_list_routes.get_settings().model_copy(
        update={"metadata_whats_new_actions_enabled": True}
    )
    monkeypatch.setattr(pull_list_routes, "get_settings", lambda: settings)
    async with factory.begin() as session:
        user = User(username="reviewer", password_hash="unused")
        session.add(user)
        runs = [
            Series(title="Presents", sort_title="Presents", monitored=False, year_start=year)
            for year in range(1990, 2016)
        ]
        session.add_all(runs)
        await session.flush()
        issues = [
            Issue(series_id=run.id, issue_number=1, status=IssueStatus.SKIPPED) for run in runs
        ]
        session.add_all(issues)
        await session.flush()
        for issue in issues:
            session.add(
                PendingMatch(
                    issue_id=issue.id,
                    release_title="Presents #1",
                    confidence="medium",
                    download_url=f"https://example.test/{issue.id}",
                )
            )
        link = SeriesExternalIdentity(
            series_id=runs[-1].id,
            identity_namespace="locg",
            external_id="101",
            verification_state="verified",
            evidence_kind="user_selection",
        )
        watches = [
            SeriesInterest(
                source_series_id=external_id,
                title_snapshot="Presents",
                state=SeriesInterestState.NEEDS_CONFIRMATION,
            )
            for external_id in ("101", "102")
        ]
        session.add_all([link, *watches])

    async def page(size, number=1):
        async with factory() as session:
            response = await pull_list_routes.pull_list(
                Request({"type": "http", "headers": []}),
                None,
                session,
                filter="review",
                search="Presents",
                sort="title",
                page=number,
                per_page=size,
            )
            return response.context

    statements = []

    def record(conn, cursor, statement, parameters, context, many):
        statements.append(statement)

    await engine.dispose()
    async with factory() as session:
        await session.execute(select(Series.id).limit(1))  # Warm up the connection.
    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        first = await page(1)
        single_cost = len(statements)
        statements.clear()
        full = await page(25)
        assert len(statements) == single_cost
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    last = await page(25, 2)
    assert first["total"] == full["review_total"] == len(runs)
    assert first["pull_metrics"]["monitored_series"] == 0
    assert [row["series"].id for row in full["pull_data"] + last["pull_data"]] == [
        run.id for run in runs
    ]
    assert all(
        row["attention"].matches == {issue.id}
        for row, issue in zip(full["pull_data"], issues[:25], strict=True)
    )
    assert {k: s.id for k, s in first["watch_owners"].items()} == {"101": runs[-1].id}
    async with factory.begin() as session:
        (await session.get(SeriesExternalIdentity, link.id)).verification_state = "stale"
        await cancel_watch(session, watches[1].id, user.id)
    await engine.dispose()
    refreshed = await page(25)
    assert not refreshed["watch_owners"]
    assert [w.id for w in refreshed["watching"]] == [watches[0].id]
    assert refreshed["pull_metrics"] == first["pull_metrics"]
