"""Deleting and re-adding library issues must not strand provider chapters."""

import pytest
from sqlalchemy import delete, select

from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.series import Series
from pullbox.models.story_arc import IssueStoryArc, StoryArcResolutionState, StoryArcSourceKind
from pullbox.services.story_arc_chapter_matches import preview_chapters
from pullbox.services.story_arc_service import StoryArcConflictError, StoryArcService
from pullbox.services.story_arc_sync_recovery import load_story_arc_file_sync_status
from pullbox.ui.story_arc_presenters import load_story_arc_detail, load_story_arc_list_page


async def test_deleted_provider_chapters_are_reviewable_and_relink_only_after_confirmation(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    service = StoryArcService()
    async with factory.begin() as db:
        series = Series(title="Anthology", sort_title="Anthology", comicvine_id=4058)
        db.add(series)
        arc = await service.create(db, name="Eight chapters")
        members = []
        original_ids = []
        for position in range(1, 9):
            issue = Issue(series=series, issue_number=63 + position, comicvine_id=30000 + position)
            db.add(issue)
            await db.flush()
            original_ids.append(issue.id)
            member = await service.add_membership(
                db,
                arc.id,
                issue_id=issue.id,
                sequence_number=position,
                source_kind=StoryArcSourceKind.PROVIDER,
            )
            member.source_arc_id = "56634"
            member.source_series_id = str(series.comicvine_id)
            member.source_issue_id = str(issue.comicvine_id)
            member.evidence = {"provider": "comicvine"}
            members.append(member.id)
        revision = arc.revision
        first = original_ids[0]
        await db.flush()
        await db.execute(delete(Issue).where(Issue.series_id == series.id, Issue.id != first))
        replacements = [
            Issue(
                series_id=series.id,
                issue_number=63 + i,
                comicvine_id=30000 + i,
                status=IssueStatus.SKIPPED,
            )
            for i in range(2, 9)
        ]
        db.add_all(replacements)

    async with factory() as db:
        anchor = await db.get(IssueStoryArc, members[1])
        assert (
            anchor.issue_id is None and anchor.resolution_state == StoryArcResolutionState.RESOLVED
        )
        grid = await load_story_arc_list_page(
            db, q=None, lifecycle=None, monitored=None, page=1, per_page=25, user_id=-1
        )
        detail = await load_story_arc_detail(
            db, story_arc_id=arc.id, page=1, per_page=25, user_id=-1
        )
        for view in (grid, grid.items[0], detail):
            assert (view.resolved_count, view.missing_count, view.review_count) == (1, 7, 7)
        assert (await load_story_arc_file_sync_status(db, arc.id)).review_count == 7
        assert all(
            m.resolution_state == "missing" and m.can_preview_exact and m.can_resolve
            for m in detail.memberships[1:]
        )
        preview = await preview_chapters(db, anchor, revision)
        assert preview and [m.issue_id for m in preview.matches] == [i.id for i in replacements]
        assert not db.dirty and anchor.resolution_state == StoryArcResolutionState.RESOLVED

    async with factory.begin() as db:
        await service.confirm_chapter_matches(
            db, arc.id, members[1], revision=revision, fingerprint=preview.fingerprint
        )

    async with factory() as db:
        detail = await load_story_arc_detail(
            db, story_arc_id=arc.id, page=1, per_page=25, user_id=-1
        )
        assert (detail.resolved_count, detail.missing_count, detail.review_count) == (8, 0, 0)
        assert [m.id for m in detail.memberships] == members
        assert [m.issue_id for m in detail.memberships] == [first, *(i.id for i in replacements)]
        assert all(m.issue_status == IssueStatus.SKIPPED.value for m in detail.memberships[1:])
        assert not any(await db.scalars(select(IssueStoryArc.sync_eligible)))
        with pytest.raises(StoryArcConflictError):
            await service.confirm_chapter_matches(
                db, arc.id, members[1], revision=revision, fingerprint=preview.fingerprint
            )
