"""Confirm series monitoring without disturbing independent Story Arc demand."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from pullbox.api.v1.series import bulk_update_series, preview_monitoring
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.series import Series
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcResolutionState
from pullbox.schemas.series import SeriesBulkUpdate, SeriesMonitorSelection


async def test_monitoring_rechecks_actor_and_retains_arc_demand(identity_probe_db):
    _, factory, _ = identity_probe_db
    actor = SimpleNamespace(id=1)
    async with factory.begin() as db:
        series = Series(title="Example", sort_title="example", monitored=False)
        arc = StoryArc(name="Crossover", monitored=True)
        db.add_all([series, arc])
        await db.flush()
        wanted = Issue(series_id=series.id, issue_number=1, status=IssueStatus.WANTED)
        chapter = Issue(series_id=series.id, issue_number=2, status=IssueStatus.SKIPPED)
        db.add_all([wanted, chapter])
        await db.flush()
        member = IssueStoryArc(
            story_arc_id=arc.id,
            issue_id=chapter.id,
            sequence_number=1,
            source_ordinal=1,
            resolution_state=StoryArcResolutionState.RESOLVED,
        )
        db.add(member)

    selection = SeriesMonitorSelection(series_ids=[series.id], monitored=True)
    async with factory() as db:
        preview = await preview_monitoring(selection, actor, db)
        assert preview.reactivated == preview.issue_changes == preview.arc_monitored == 1
        assert preview.eligible_now == 2
        assert not db.dirty

    body = SeriesBulkUpdate(**selection.model_dump())
    async with factory() as db:
        with pytest.raises(HTTPException) as missing:
            await bulk_update_series(body, actor, db, interactive=True)
        assert missing.value.status_code == 409
        body.preview_token = preview.token
        with pytest.raises(HTTPException) as wrong_user:
            await bulk_update_series(body, SimpleNamespace(id=2), db, interactive=True)
        assert wrong_user.value.status_code == 409
    async with factory.begin() as db:
        await bulk_update_series(body, actor, db, interactive=True)
        # The browser starts a separate listing request as soon as PATCH succeeds.
        async with factory() as listing:
            assert (await listing.get(Series, series.id)).monitored

    async with factory.begin() as db:
        selection.monitored = False
        pause = await preview_monitoring(selection, actor, db)
        assert pause.issue_changes == 2 and pause.arc_monitored == 1
        request = SeriesBulkUpdate(**selection.model_dump(), preview_token=pause.token)
        await bulk_update_series(request, actor, db, interactive=True)
    async with factory() as db:
        assert not (await db.get(Series, series.id)).monitored
        assert (await db.get(StoryArc, arc.id)).monitored
        assert (await db.get(IssueStoryArc, member.id)).issue_id == chapter.id
        assert (await db.get(Issue, chapter.id)).status == IssueStatus.SKIPPED


async def test_monitoring_only_reconciles_issues_if_already_enabled(identity_probe_db):
    _, factory, _ = identity_probe_db
    actor = SimpleNamespace(id=1)
    async with factory.begin() as db:
        series = Series(
            title="Monitored",
            sort_title="monitored",
            monitored=True,
            updated_at=datetime(2024, 1, 1, tzinfo=UTC),
        )
        db.add(series)
        await db.flush()
        issue = Issue(series_id=series.id, issue_number=1, status=IssueStatus.SKIPPED)
        db.add(issue)
    async with factory.begin() as db:
        body = SeriesBulkUpdate(series_ids=[series.id], monitored=True)
        plan = await preview_monitoring(body, actor, db)
        assert plan.series_changes == 0 and plan.issue_changes == 1
        body.preview_token = plan.token
        await bulk_update_series(body, actor, db, interactive=True)
    async with factory() as db:
        assert (await db.get(Issue, issue.id)).status == IssueStatus.WANTED
        assert (await db.get(Series, series.id)).updated_at == series.updated_at
