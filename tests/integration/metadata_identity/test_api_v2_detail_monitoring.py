"""Issue intent and arc demand are reviewed separately and never start a search."""

from datetime import date, timedelta

import pytest
from sqlalchemy import select

from pullbox.models import DownloadState, Issue, IssueStatus, Series
from pullbox.models.story_arc import IssueStoryArc, StoryArc
from pullbox.services.search_targets import wanted_issue_eligibility_filter
from pullbox.services.story_arc_service import StoryArcService
from tests.integration.metadata_identity.test_api_v2_monitoring import (
    actions_enabled as actions_enabled,
)
from tests.integration.metadata_identity.test_api_v2_monitoring import (
    approve,
)
from tests.integration.metadata_identity.test_api_v2_monitoring import (
    review as review,
)
from tests.integration.metadata_identity.test_api_v2_monitoring import (
    sec_db as sec_db,
)
from tests.integration.metadata_identity.test_dashboard_acquisition import download, pending
from tests.integration.metadata_identity.test_whats_new_issue_state import add_file, prepare

pytest_plugins = ["conftest_security"]


async def eligible(db):
    return set(
        await db.scalars(select(Issue.id).join(Series).where(wanted_issue_eligibility_filter()))
    )


async def test_monitoring_scope_contract(review):
    ops = (await review("/capabilities"))["operations"]
    for resource in ("issues/{issue_id}", "story-arcs/{arc_id}"):
        for step in ("preview", "confirm"):
            path = f"/{resource}/monitoring/{step}"
            assert "POST /api/v2" + path in ops
            for key in ("no_read", "read", "library", "acquire"):
                await review(path.format(issue_id=1, arc_id=1), {}, key=key, status=403)
    for body in (
        {"status": "owned"},
        {"status": "downloading"},
        {"status": "unknown"},
        {"status": "wanted", "search": True},
        {"manual_skip": False},
    ):
        await review("/issues/1/monitoring/preview", body, status=422)
    await review(
        "/story-arcs/1/monitoring/preview", {"monitored": True, "sync_enabled": True}, status=422
    )


async def test_skip_can_replace_auto_skip_and_wanted_restores_only_arc_demand(
    review, sec_db, tmp_path
):
    async with sec_db.begin() as db:
        _, series, issue = await prepare(db, tmp_path, number="0.5", status=IssueStatus.SKIPPED)
        series.monitored = False
        issue.store_date = None
        service = StoryArcService()
        arc = await service.create(db, name="Crossing", monitored=True)
        await service.add_membership(db, arc.id, issue_id=issue.id, sequence_number=1)
        assert await eligible(db) == {issue.id}
    path = f"/issues/{issue.id}/monitoring"
    skip = await review(path + "/preview", {"status": "skipped"})
    assert skip["number"] == "0.5" and skip["series_id"] == series.id
    assert skip["current_status"] == "skipped" and not skip["current_manual_skip"]
    assert skip["monitored_arcs"] == 1 and not skip["series_monitored"]
    assert skip["eligible_before"] and not skip["eligible_after"]
    assert not skip["requires_acquisition_confirmation"]
    decision = approve(skip, status="skipped")
    await review(path + "/confirm", decision, key="other", status=409)
    await review(path + "/confirm", {**decision, "confirm": False}, status=422)
    await review(
        path + "/confirm", {**decision, "status": "wanted", "confirm_acquisition": True}, status=409
    )
    async with sec_db() as db:
        assert await eligible(db) == {issue.id}
    saved = await review(path + "/confirm", decision)
    assert saved["manual_skip"] and saved["status"] == "skipped"
    await review(path + "/confirm", decision, status=409)
    async with sec_db() as db:
        assert not await eligible(db)
    wanted = await review(path + "/preview", {"status": "wanted"})
    assert wanted["current_manual_skip"] and wanted["requires_acquisition_confirmation"]
    assert not wanted["eligible_before"] and wanted["eligible_after"]
    enable = approve(wanted, status="wanted")
    await review(path + "/confirm", enable, status=422)
    await review(path + "/confirm", {**enable, "confirm_acquisition": 1}, status=422)
    result = await review(path + "/confirm", {**enable, "confirm_acquisition": True})
    assert result["status"] == "wanted" and not result["manual_skip"]
    async with sec_db() as db:
        assert await eligible(db) == {issue.id}
        assert not (await db.get(Series, series.id)).monitored
        assert (await db.get(StoryArc, arc.id)).monitored


async def test_issue_approval_does_not_revive_after_round_trip(review, sec_db, tmp_path):
    async with sec_db.begin() as db:
        _, _, item = await prepare(db, tmp_path, number="-1")
    path = f"/issues/{item.id}/monitoring"
    plan = await review(path + "/preview", {"status": "skipped"})
    assert plan["number"] == "-1"
    old = approve(plan, status="skipped")
    await review(path + "/confirm", old)
    resume = await review(path + "/preview", {"status": "wanted"})
    await review(path + "/confirm", approve(resume, status="wanted", confirm_acquisition=True))
    await review(path + "/confirm", old, status=409)
    async with sec_db() as db:
        saved = await db.get(Issue, item.id)
        assert saved.status == IssueStatus.WANTED and not saved.manual_skip


@pytest.mark.parametrize(
    "change", ["file", "transfer", "stale", "pending", "parent", "arc", "date"]
)
async def test_issue_rechecks_the_exact_acquisition_state(review, sec_db, tmp_path, change):
    async with sec_db.begin() as db:
        root, series, item = await prepare(db, tmp_path, status=IssueStatus.SKIPPED)
        item.store_date = None
        series.monitored = True
    path = f"/issues/{item.id}/monitoring"
    plan = await review(path + "/preview", {"status": "wanted"})
    assert plan["eligible_after"]
    async with sec_db.begin() as db:
        issue = await db.get(Issue, item.id)
        if change == "file":
            await add_file(db, root, issue)
        elif change == "transfer":
            db.add(download(issue, DownloadState.COMPLETED))
        elif change == "stale":
            issue.status = IssueStatus.OWNED
        elif change == "pending":
            db.add(pending(issue, "held"))
        elif change == "parent":
            (await db.get(Series, series.id)).monitored = False
        elif change == "arc":
            service = StoryArcService()
            arc = await service.create(db, name="Linked", monitored=True)
            await service.add_membership(db, arc.id, issue_id=issue.id, sequence_number=1)
        else:
            issue.store_date = date.today() + timedelta(days=15)
    await review(
        path + "/confirm", approve(plan, status="wanted", confirm_acquisition=True), status=409
    )
    async with sec_db() as db:
        assert (await db.get(Issue, item.id)).status != IssueStatus.WANTED
    if change in ("file", "transfer", "stale"):
        await review(path + "/preview", {"status": "wanted"}, status=409)
    elif change in ("pending", "parent", "date"):
        updated = await review(path + "/preview", {"status": "wanted"})
        assert not updated["eligible_after"]
        assert updated["waiting_review"] == (change == "pending")
        await review(path + "/confirm", approve(updated, status="wanted", confirm_acquisition=True))
        async with sec_db() as db:
            assert not await eligible(db)
            assert (await db.get(Issue, item.id)).status == IssueStatus.WANTED


async def test_arc_preview_counts_distinct_demand_not_just_chapter_count(review, sec_db, tmp_path):
    service = StoryArcService()
    async with sec_db.begin() as db:
        root, parent, first = await prepare(db, tmp_path, number="1", status=IssueStatus.SKIPPED)
        parent.monitored = False
        first.store_date = None
        other = Series(title="Other", sort_title="Other", monitored=True)
        db.add(other)
        await db.flush()
        arc = await service.create(db, name="Arc", sync_enabled=True)
        overlap = await service.create(db, name="Overlap", monitored=True)
        members = [first] + [
            Issue(series_id=parent.id, issue_number=n, status=IssueStatus.SKIPPED)
            for n in range(2, 9)
        ]
        members.append(Issue(series_id=other.id, issue_number=1, status=IssueStatus.WANTED))
        db.add_all(members)
        members[2].manual_skip = True
        members[3].store_date = date.today() + timedelta(days=20)
        await db.flush()
        db.add(pending(members[4], "hold"))
        db.add(download(members[5], DownloadState.DOWNLOADING))
        await add_file(db, root, members[6])
        await service.add_membership(db, overlap.id, issue_id=members[1].id, sequence_number=1)
        for n, issue in enumerate(members, 1):
            chapter = await service.add_membership(db, arc.id, issue_id=issue.id, sequence_number=n)
            if n == 8:
                await service.update_membership(db, chapter.id, intentionally_skipped=True)
        await service.add_membership(
            db, arc.id, issue_id=None, sequence_number=10, source_issue_number_text="10"
        )
        before = await eligible(db)
        assert before == {members[1].id, members[8].id}
        order = select(
            IssueStoryArc.id,
            IssueStoryArc.issue_id,
            IssueStoryArc.sequence_number,
            IssueStoryArc.resolution_state,
            IssueStoryArc.sync_eligible,
        ).order_by(IssueStoryArc.id)
        prior = (await db.execute(order)).all()
    path = f"/story-arcs/{arc.id}/monitoring"
    plan = await review(path + "/preview", {"monitored": True})
    assert plan["membership_count"] == 10 and plan["resolved_count"] == 8
    assert plan["eligible_before"] == 2 and plan["eligible_after"] == 3
    assert plan["waiting_review"] == plan["waiting_release"] == plan["manual_skips"] == 1
    assert plan["requires_acquisition_confirmation"]
    body = approve(plan, monitored=True)
    await review(path + "/confirm", body, status=422)
    body["confirm_acquisition"] = True
    await review(path + "/confirm", body, key="other", status=409)
    await review(
        f"/story-arcs/{overlap.id}/monitoring/confirm", approve(plan, monitored=False), status=409
    )
    async with sec_db() as db:
        assert not (await db.get(StoryArc, arc.id)).monitored
    result = await review(path + "/confirm", body)
    assert result["monitored"] and result["revision"] == arc.revision + 1
    await review(path + "/confirm", body, status=409)
    async with sec_db() as db:
        assert await eligible(db) == before | {first.id}
        assert not (await db.get(Series, parent.id)).monitored
        assert (await db.get(StoryArc, arc.id)).sync_enabled
        assert (await db.execute(order)).all() == prior
        assert (await db.get(Issue, first.id)).status == IssueStatus.SKIPPED
    pause = await review(path + "/preview", {"monitored": False})
    assert pause["eligible_before"] == 3 and pause["eligible_after"] == 2
    assert not pause["requires_acquisition_confirmation"]
    await review(path + "/confirm", approve(pause, monitored=False))
    await review(path + "/confirm", body, status=409)
    async with sec_db() as db:
        assert await eligible(db) == before
        assert (await db.execute(order)).all() == prior


@pytest.mark.parametrize("change", ["swap", "manual", "archive", "revision", "pending"])
async def test_arc_rechecks_members_and_eligibility_even_at_equal_counts(
    review, sec_db, tmp_path, change
):
    service = StoryArcService()
    async with sec_db.begin() as db:
        _, series, issue = await prepare(db, tmp_path, status=IssueStatus.SKIPPED)
        series.monitored = False
        issue.store_date = None
        arc = await service.create(db, name="Arc")
        member = await service.add_membership(db, arc.id, issue_id=issue.id, sequence_number=1)
    path = f"/story-arcs/{arc.id}/monitoring"
    preview = await review(path + "/preview", {"monitored": True})
    assert preview["eligible_after"] == 1
    async with sec_db.begin() as db:
        if change == "swap":
            other = Issue(series_id=series.id, issue_number=11, status=IssueStatus.SKIPPED)
            db.add(other)
            await db.flush()
            (await db.get(IssueStoryArc, member.id)).issue_id = other.id
        elif change == "archive":
            await service.archive(db, arc.id, expected_revision=arc.revision)
        elif change == "revision":
            await service.update(db, arc.id, expected_revision=arc.revision, description="changed")
        elif change == "pending":
            db.add(pending(issue, "held"))
        else:
            (await db.get(Issue, issue.id)).manual_skip = True
    await review(
        path + "/confirm", approve(preview, monitored=True, confirm_acquisition=True), status=409
    )
    if change == "archive":
        await review(path + "/preview", {"monitored": True}, status=409)
    async with sec_db() as db:
        assert not (await db.get(StoryArc, arc.id)).monitored
