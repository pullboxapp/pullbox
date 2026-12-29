"""Dashboard trends and activity on disposable library databases."""

from datetime import timedelta

from sqlalchemy import select

from pullbox.models import DownloadState
from pullbox.models.dashboard import DashboardMetricRollup
from pullbox.models.library import LibraryFile
from pullbox.models.search_log import SearchLog, SearchType
from pullbox.services.dashboard_intelligence_service import DashboardIntelligenceService
from pullbox.services.dashboard_metric_rollups import (
    dashboard_hour_bucket_start,
    dashboard_rollup_payload,
)
from pullbox.ui import dashboard_routes as dashboard
from pullbox.utilities.models import JobState, JobType, UtilityJob
from tests.integration.metadata_identity.test_dashboard_acquisition import NOW, download
from tests.integration.metadata_identity.test_whats_new_issue_state import add_file, prepare


async def test_growth_ignores_metadata_rewrites_and_requires_comparable_baseline(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    monkeypatch.setattr(dashboard, "_format_filesize", lambda value: f"{value} B")
    async with factory.begin() as s:
        root, series, issue = await prepare(s, tmp_path)
        await add_file(s, root, issue)
        book = await s.scalar(select(LibraryFile))
        book.created_at = NOW - timedelta(days=60)
        book.file_modified_at = NOW - timedelta(hours=1)
        s.add(
            SearchLog(
                issue_id=issue.id,
                series_title=series.title,
                issue_number=3,
                search_type=SearchType.MANUAL,
                results_found=20,
                results_queued=3,
                results_grabbed=1,
                created_at=NOW - timedelta(hours=1),
            )
        )
        service = DashboardIntelligenceService(s)

        async def scores():
            await s.flush()
            report = await service.build_dashboard(now=NOW, allow_rollup_refresh=False)
            view = await dashboard.build_dashboard_view(s, report)
            return {item.label: item for item in view.scoreboard}

        cards = await scores()
        assert cards["Library Size"].delta_label == "No new files in 7 days"
        assert cards["Search Yield"].value_label == "20%"
        assert "1 grabbed" in cards["Search Yield"].delta_label
        assert "3 for review" in cards["Search Yield"].delta_label
        payload = dashboard_rollup_payload(await service._load_snapshot(NOW))
        assert payload["library_bytes"][0] == 10
        assert payload["owned_issues"][0] == 1
        bucket = dashboard_hour_bucket_start(NOW - timedelta(days=7))
        rows = [
            DashboardMetricRollup(
                metric_key=key,
                value=value,
                bucket_start=bucket - timedelta(hours=1),
                bucket_end=bucket,
            )
            for key, value in (("library_bytes", 15), ("owned_issues", 2))
        ]
        s.add_all(rows)
        book.created_at = NOW - timedelta(days=1)
        assert (await scores())["Library Size"].delta_label == "1 new file in 7 days"
        for row in rows:
            row.bucket_start = bucket
            row.bucket_end = bucket + timedelta(hours=1)
        cards = await scores()
        assert cards["Library Size"].delta_label == "-5 B in 7 days"
        assert cards["Issues Owned"].delta_label == "-1 in 7 days"
        book.file_size = 15
        assert (await scores())["Library Size"].delta_label == "No net change in 7 days"


async def test_recent_outcomes_merge_history_with_exact_issue_and_safe_job_details(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    monkeypatch.setattr(dashboard, "_format_issue_number", str)
    monkeypatch.setattr(dashboard, "_download_client_label", str)
    async with factory.begin() as s:
        _, _, issue = await prepare(s, tmp_path)
        issue.issue_number_text = "3A"
        transfer = download(issue, DownloadState.IMPORTED, imported_at=NOW - timedelta(minutes=2))
        s.add(transfer)
        for n, state in enumerate(
            [
                JobState.RUNNING,
                JobState.COMPLETED,
                JobState.FAILED,
                JobState.CANCELLED,
                JobState.ROLLED_BACK,
                JobState.COMPLETED,
            ]
        ):
            s.add(
                UtilityJob(
                    id=f"job{n}",
                    job_type=JobType.FILE_METADATA,
                    display_name="File metadata",
                    state=state,
                    completed_at=(NOW - timedelta(seconds=90 * n)).isoformat(),
                    warning_count=1 if n == 1 else 0,
                    error_message="private file path",
                )
            )
        await s.flush()
        rows = await dashboard.load_dashboard_recent_activity(s, NOW)
        assert [r.kind for r in rows] == [
            "partial",
            "acquired",
            "failed",
            "cancelled",
            "rolled_back",
        ]
        assert rows[0].href == "/utilities?tab=history#utility-job-job1"
        assert "1 warning" in rows[0].detail
        assert "private file path" not in str(rows)
        assert rows[1].summary.endswith("#3A")
        assert f"history_id={transfer.id}" in rows[1].href
