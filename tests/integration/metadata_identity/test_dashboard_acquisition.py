"""Dashboard parity with monitored demand, Intervention and file recovery."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from pullbox.models import DownloadHistory, DownloadState, Issue, IssueStatus, Series
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.models.download import DownloadClientType
from pullbox.models.library import LibraryFile
from pullbox.models.operation_progress import (
    OperationProgress,
    OperationProgressState,
    OperationProgressType,
)
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcResolutionState
from pullbox.services.dashboard_intelligence_service import DashboardIntelligenceService
from pullbox.services.submission_guard import UNCONFIRMED
from pullbox.ui import dashboard_routes as dashboard
from tests.integration.metadata_identity.test_whats_new_issue_state import add_file, prepare

NOW = datetime(2026, 12, 29, 6, 45, tzinfo=UTC)
TODAY = date(2026, 12, 28)


def download(issue, state, **kwargs):
    return DownloadHistory(
        issue_id=issue.id,
        title=f"Book {issue.id}",
        download_client=DownloadClientType.SABNZBD,
        download_url=f"https://example.test/{issue.id}",
        state=state,
        **kwargs,
    )


def pending(issue, key, **details):
    return PendingMatch(
        issue_id=issue.id,
        release_title=key,
        download_url=key,
        confidence="medium",
        match_details=details,
    )


async def test_dashboard_uses_registered_issues_and_local_release_windows(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    monkeypatch.setattr(
        "pullbox.core.timezone.get_timezone", lambda: ZoneInfo("America/Los_Angeles")
    )
    async with factory.begin() as s:
        root, series, owned = await prepare(s, tmp_path)
        series.monitored = True
        owned.store_date = TODAY
        await add_file(s, root, owned)
        paused = Series(title="Paused", sort_title="Paused", monitored=False)
        arc = StoryArc(name="Independent", monitored=True)
        s.add_all([paused, arc])
        await s.flush()
        items = {
            n: Issue(
                series_id=series.id if n < 10 else paused.id,
                issue_number=n,
                status=IssueStatus.WANTED if n < 10 else IssueStatus.SKIPPED,
                release_date=TODAY + timedelta(days=1),
            )
            for n in range(4, 15)
        }
        items[4].store_date = TODAY - timedelta(days=30)
        items[5].store_date = TODAY + timedelta(days=3)
        items[6].store_date = TODAY + timedelta(days=7)
        items[7].store_date = TODAY + timedelta(days=6)
        items[10].manual_skip = True
        items[11].store_date = TODAY
        items[14].status = IssueStatus.OWNED  # Stale status, no registration.
        s.add_all(items.values())
        await s.flush()
        for n in (10, 11, 12):
            s.add(
                IssueStoryArc(
                    story_arc_id=arc.id,
                    issue_id=items[n].id,
                    source_ordinal=n,
                    sequence_number=n,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                )
            )
        s.add(pending(items[12], "candidate"))
        s.add(download(items[8], DownloadState.COMPLETED))
        s.add(
            DirectAcquisitionAttempt(
                issue_id=items[9].id,
                request_key="test",
                provider_identity="offline",
                provider_candidate_id="one",
                state=DirectAcquisitionState.VALIDATING,
            )
        )
        await s.flush()
        service = DashboardIntelligenceService(s)
        snapshot = await service._load_snapshot(NOW)
        risk = snapshot.release_risk
        assert (risk.next_72h_count, risk.next_7d_count, risk.nearest_release_date) == (1, 3, TODAY)
        assert snapshot.downloads.active_count == 2
        assert await dashboard.load_dashboard_active_download_count(s) == 2
        assert await dashboard.load_dashboard_first_run_counts(s) == {
            "total_series": 2,
            "total_issues": 12,
            "owned_count": 1,
            "wanted_count": 4,
        }
        report = await service.build_dashboard(now=NOW)
        alerts = {row.key: row for row in dashboard.build_dashboard_alert_rows(report)}
        assert alerts["release-coverage-gap"].href == f"/issues/{items[11].id}"
        assert alerts["release-coverage-gap"].timing_label == "Due today"
        assert alerts["issue-checks"].href == "/pull-list?filter=review"
        items[11].store_date = None
        await s.flush()
        report = await service.build_dashboard(now=NOW)
        release = next(p for p in report.priorities if p.key == "release-coverage-gap")
        assert "estimated" in release.evidence.lower()


async def test_low_score_reviews_and_recovery_are_separate_and_never_double_count(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, issue = await prepare(s, tmp_path)
        series.monitored = False
        work = [
            pending(issue, "first"),
            pending(issue, "second"),
            pending(issue, "repair", source_kind="client_file", failure_class="metadata"),
        ]
        s.add_all(work)
        await s.flush()
        service = DashboardIntelligenceService(s)
        report = await service.build_dashboard(now=NOW)
        assert report.live_pulse.pending_decisions == 1
        alerts = {row.key: row for row in dashboard.build_dashboard_alert_rows(report)}
        for key, tab in [("review-matches", "queue"), ("download-recovery", "recovery")]:
            assert alerts[key].href == f"/intervention?tab={tab}&search=series:{series.id}"
            assert "1 issue" in alerts[key].detail
        assert "review-debt-aging" not in alerts
        for match in work:
            match.status = PendingMatchStatus.REJECTED
        await s.flush()
        report = await service.build_dashboard(now=NOW)
        assert report.live_pulse.pending_decisions == 0
        assert not {"review-matches", "download-recovery"}.intersection(
            row.key for row in dashboard.build_dashboard_alert_rows(report)
        )


async def test_only_current_exceptions_with_recovery_destinations(
    identity_probe_db, tmp_path, monkeypatch
):
    monkeypatch.setattr(dashboard, "_format_issue_number", str)
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        root, series, issue = await prepare(s, tmp_path)
        await add_file(s, root, issue)
        path = await s.scalar(select(LibraryFile.file_path))
        other = Issue(series_id=series.id, issue_number=4, status=IssueStatus.DOWNLOADING)
        s.add(other)
        await s.flush()
        saved = download(issue, DownloadState.FAILED, downloaded_path="input", final_path=path)
        newer = download(issue, DownloadState.FAILED, downloaded_path="input", final_path=path)
        hold = download(
            other,
            DownloadState.QUEUED,
            error_message=UNCONFIRMED,
            submission_hold={"manual": True, "check_result": "multiple"},
        )
        s.add_all([saved, newer, hold])
        await s.flush()
        s.add(
            OperationProgress(
                operation_type=OperationProgressType.POST_PROCESSING,
                operation_key=str(saved.id),
                phase="failed",
                title="Processing",
                state=OperationProgressState.FAILED,
                acknowledged_at=NOW,
                last_event_at=NOW,
            )
        )
        for _ in range(6):
            s.add(download(issue, DownloadState.FAILED, completed_at=NOW - timedelta(days=5)))
        s.add(download(issue, DownloadState.COMPLETED, imported_at=NOW - timedelta(days=4)))
        s.add(download(other, DownloadState.FAILED, error_message="Cancelled by user"))
        await s.flush()
        rows = {r.key: r for r in await dashboard.load_dashboard_download_exceptions(s, NOW)}
        assert set(rows) == {f"download-{newer.id}", f"download-{hold.id}"}
        assert rows[f"download-{newer.id}"].href.startswith(
            f"/post-processing?tab=history&history_id={newer.id}#"
        )
        assert rows[f"download-{hold.id}"].href == f"/downloads?recovery={hold.id}"
        assert "Several transfers" in rows[f"download-{hold.id}"].detail
        report = await DashboardIntelligenceService(s).build_dashboard(now=NOW)
        assert not any(p.key == "client-failure-cluster" for p in report.priorities)
        # The transfers remain part of the historical client success rate.
        rate = next(card for card in report.scorecards if card.key == "client-reliability")
        assert rate.value_label == "14%"
        assert await s.scalar(select(func.count(DownloadHistory.id))) == 11
        saved.final_path = "other-file.cbz"
        await s.flush()
        rows = await dashboard.load_dashboard_download_exceptions(s, NOW)
        assert f"download-{saved.id}" in {r.key for r in rows}


async def test_failed_replacement_and_retry_keep_their_own_destinations(
    identity_probe_db, tmp_path, monkeypatch
):
    monkeypatch.setattr(dashboard, "_format_issue_number", str)
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        root, _, issue = await prepare(s, tmp_path)
        await add_file(s, root, issue)
        replacement = download(
            issue,
            DownloadState.FAILED,
            replace_existing_file=True,
            completed_at=NOW - timedelta(days=2),
        )
        retry = download(issue, DownloadState.RETRY_PENDING, next_retry_at=NOW + timedelta(hours=2))
        completed = download(issue, DownloadState.COMPLETED, imported_at=NOW - timedelta(days=1))
        s.add_all([retry, replacement, completed])
        await s.flush()
        rows = {row.key: row for row in await dashboard.load_dashboard_download_exceptions(s, NOW)}
        assert rows[f"download-{replacement.id}"].href.startswith("/downloads?tab=history&search=")
        waiting = rows[f"download-{retry.id}"]
        assert waiting.href == f"/downloads?recovery={retry.id}"
        assert waiting.timing_label.startswith("Retry at ")
        assert await dashboard.load_dashboard_active_download_count(s) == 1

        recovery = pending(
            issue,
            f"pullbox-file://download/{replacement.id}",
            source_kind="client_file",
            failure_class="metadata",
        )
        s.add(recovery)
        await s.flush()
        rows = await dashboard.load_dashboard_download_exceptions(s, NOW)
        assert [row.key for row in rows] == [f"download-{retry.id}"]
