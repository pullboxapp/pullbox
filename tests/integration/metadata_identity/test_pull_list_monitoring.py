"""Pull List uses acquisition evidence, not just the issue status flag."""

from datetime import UTC, date, datetime
from unittest.mock import AsyncMock

from sqlalchemy import select

from pullbox.core.events import EventBus
from pullbox.models import (
    DownloadHistory,
    DownloadState,
    Issue,
    IssueStatus,
    LibraryFile,
    LibraryRoot,
    Series,
)
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.models.download import DownloadClientType
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.search_log import SearchLog, SearchType
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcResolutionState
from pullbox.services.pull_list import (
    ResumeChangedError,
    confirm_resume,
    issue_counts,
    resume_impact,
)
from pullbox.services.search_targets import missing_issue_filter, wanted_issue_eligibility_filter
from pullbox.services.series_service import SeriesService
from pullbox.services.story_arc_search_targets import arc_target_still_eligible
from pullbox.ui.pull_list_attention import load_attention


async def test_resume_rechecks_release_window_and_commits_only_the_current_plan(identity_probe_db):
    import pytest

    _, factory, _ = identity_probe_db
    async with factory.begin() as session:
        series = Series(title="Release", sort_title="Release", monitored=False)
        session.add(series)
        await session.flush()
        sid = series.id
        issue = Issue(series_id=sid, issue_number=1, status=IssueStatus.SKIPPED)
        session.add(issue)
        await session.flush()
        iid = issue.id
        old = await resume_impact(session, sid)
        issue.store_date = date(2100, 1, 1)
    with pytest.raises(ResumeChangedError):
        async with factory.begin() as session:
            await confirm_resume(session, sid, old.token)
    async with factory.begin() as session:
        assert not (await session.get(Series, sid)).monitored
        current = await resume_impact(session, sid)
        assert (old.due, current.due, current.future) == (1, 0, 1)
        assert await confirm_resume(session, sid, current.token) == [(iid, sid)]
    async with factory() as session:
        assert (await session.get(Series, sid)).monitored
        assert (await session.get(Issue, iid)).status == IssueStatus.WANTED


async def test_direct_plan_blocks_new_search_but_not_its_own_handoff(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as session:
        series = Series(title="Series", sort_title="Series", monitored=False)
        arc = StoryArc(name="Arc", monitored=True)
        session.add_all([series, arc])
        await session.flush()
        issue = Issue(series_id=series.id, issue_number=1, status=IssueStatus.SKIPPED)
        session.add(issue)
        await session.flush()
        log = SearchLog(
            issue_id=issue.id,
            series_title=series.title,
            issue_number=1,
            search_type=SearchType.AUTOMATED,
        )
        session.add_all(
            [
                log,
                IssueStoryArc(
                    story_arc_id=arc.id,
                    issue_id=issue.id,
                    source_ordinal=1,
                    sequence_number=1,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                ),
            ]
        )
        await session.flush()
        session.add(
            DirectAcquisitionAttempt(
                issue_id=issue.id,
                request_key="own",
                provider_identity="test",
                provider_candidate_id="own",
                search_log_id=log.id,
                state=DirectAcquisitionState.PLANNED,
            )
        )
        await session.flush()
        args = session, arc.id, series.id, issue.id
        assert not await arc_target_still_eligible(*args)
        assert await arc_target_still_eligible(*args, search_log_id=log.id)
        session.add(
            DirectAcquisitionAttempt(
                issue_id=issue.id,
                request_key="other",
                provider_identity="test",
                provider_candidate_id="other",
                state=DirectAcquisitionState.DOWNLOADING,
            )
        )
        await session.flush()
        assert not await arc_target_still_eligible(*args, search_log_id=log.id)


async def test_pull_list_acquisition_gates_and_monitoring_round_trip(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory.begin() as session:
        series = Series(title="Presents", sort_title="Presents", monitored=False)
        root = LibraryRoot(name="Pull List", path=str(tmp_path))
        arc = StoryArc(name="Chapters", monitored=True)
        session.add_all([series, root, arc])
        await session.flush()
        issues = {
            n: Issue(series_id=series.id, issue_number=n, status=IssueStatus.SKIPPED)
            for n in range(1, 12)
        }
        issues[2].manual_skip = True
        issues[3].store_date = date(2100, 1, 1)
        issues[9].status = IssueStatus.OWNED  # No registration: review, not ownership.
        session.add_all(issues.values())
        await session.flush()
        for n in (1, 2, 4):
            session.add(
                IssueStoryArc(
                    story_arc_id=arc.id,
                    issue_id=issues[n].id,
                    source_ordinal=n,
                    sequence_number=n,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                )
            )
        session.add(
            PendingMatch(
                issue_id=issues[4].id,
                release_title="Presents #4",
                download_url="https://example.test/held",
                confidence="medium",
            )
        )
        for n, state in [
            (5, DirectAcquisitionState.PLANNED),
            (6, DirectAcquisitionState.INTERVENTION),
            (7, DirectAcquisitionState.INTERVENTION),
            (10, DirectAcquisitionState.DISCOVERED),
        ]:
            session.add(
                DirectAcquisitionAttempt(
                    issue_id=issues[n].id,
                    request_key=str(n),
                    provider_identity="test",
                    provider_candidate_id=str(n),
                    state=state,
                )
            )
        for n, copy in [(7, False), (7, True), (8, True)]:
            name = f"{n}-{copy}.cbz"
            session.add(
                LibraryFile(
                    issue_id=None if copy else issues[n].id,
                    copy_issue_id=issues[n].id if copy else None,
                    storage_mode=LibraryFileStorageMode.REFERENCED,
                    library_root_id=root.id,
                    file_path=str(tmp_path / name),
                    file_name=name,
                    file_size=20,
                    file_format=FileFormat.CBZ,
                    file_modified_at=datetime.now(UTC),
                )
            )
        for n, state in [(5, DownloadState.QUEUED), (11, DownloadState.COMPLETED)]:
            session.add(
                DownloadHistory(
                    issue_id=issues[n].id,
                    title="Presents",
                    download_url=f"https://example.test/{n}",
                    download_client=DownloadClientType.DIRECT,
                    state=state,
                )
            )
        await session.flush()

        async def eligible(gate):
            return set(await session.scalars(select(Issue.issue_number).join(Series).where(gate)))

        assert await eligible(missing_issue_filter(manual=True)) == {1, 3, 10}
        assert await eligible(wanted_issue_eligibility_filter()) == {1}
        counts = issue_counts()
        row = (await session.execute(select(counts))).one()
        assert (row.total_issues, row.owned_count, row.downloading_count) == (11, 2, 2)
        assert (row.review_count, row.arc_count, row.wanted_count) == (3, 2, 0)
        assert row.review_arc_count == 1
        assert await load_attention(session, set()) == {}
        attention = (await load_attention(session, {series.id}))[series.id]
        assert attention.matches == {issues[4].id}
        assert attention.recoveries == set()
        assert attention.checks == {issues[6].id, issues[9].id}
        assert attention.arcs == {arc.id: "Chapters"}
        assert list(attention.issues.values()) == ["1", "4", "6", "9"]
        impact = await resume_impact(session, series.id)
        assert (impact.new_wanted, impact.due, impact.pending, impact.future) == (5, 2, 2, 1)
        svc = SeriesService(metadata_service=AsyncMock(), event_bus=EventBus())
        await svc.toggle_monitoring(session, series.id, True)
        assert await eligible(Issue.status == IssueStatus.WANTED) == {1, 3, 4, 6, 10}
        row = (await session.execute(select(counts))).one()
        assert (row.wanted_count, row.searchable_count, row.due_count) == (5, 3, 2)
        assert await eligible(wanted_issue_eligibility_filter()) == {1, 10}
        issues[5].status = IssueStatus.WANTED
        issues[7].status = IssueStatus.WANTED
        await session.flush()
        await svc.toggle_monitoring(session, series.id, False)
        assert await eligible(Issue.status == IssueStatus.WANTED) == {5, 7}
        assert await eligible(wanted_issue_eligibility_filter()) == {1}
        assert arc.monitored and issues[2].manual_skip
        assert await eligible(Issue.status == IssueStatus.OWNED) == {9}
        # A decision for an old direct attempt is historical, not a permanent hold.
        reviewed = await session.scalar(
            select(DirectAcquisitionAttempt).where(
                DirectAcquisitionAttempt.issue_id == issues[6].id
            )
        )
        session.add(
            PendingMatch(
                issue_id=issues[6].id,
                release_title="Presents #6",
                download_url=f"pullbox-direct://attempt/{reviewed.id}",
                confidence="medium",
                status=PendingMatchStatus.APPROVED,
                match_details={"direct_attempt_id": reviewed.id},
            )
        )
        await session.flush()
        assert await eligible(missing_issue_filter(manual=True)) == {1, 3, 6, 10}
        assert (await load_attention(session, {series.id}))[series.id].checks == {issues[9].id}
        arc.monitored = False
        await session.flush()
        remaining = (await load_attention(session, {series.id}))[series.id]
        assert not remaining.arcs
        assert list(remaining.issues.values()) == ["4", "9"]
