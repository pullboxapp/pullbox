"""Real download reconciliation, activity API and shell without a download client."""

from dataclasses import replace

import pytest
from playwright.sync_api import expect
from sqlalchemy import delete

from pullbox.database import get_session_factory
from pullbox.models import Issue, Series
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.operation_progress import OperationProgress, OperationProgressState
from pullbox.models.operation_progress import OperationProgressType as Kind
from pullbox.services.download_operation_progress import build_download_operation_update
from pullbox.services.download_operation_reconciliation import reconcile_download_operations
from pullbox.services.operation_progress import publish_operation_progress
from pullbox.services.operation_progress_dispatch import (
    drain_operation_progress_updates,
    queue_operation_progress,
)
from tests.e2e.conftest import _run_async_blocking

pytestmark = pytest.mark.e2e


@pytest.fixture
def downloads(seeded_server):
    async def seed():
        rows = []
        series_ids = []
        async with get_session_factory().begin() as session:
            for title, number, state in (
                ("Sunstone", 7, DownloadState.RETRY_PENDING),
                ("Excalibur", 12, DownloadState.QUEUED),
                ("Continuing transfer", 1, DownloadState.DOWNLOADING),
            ):
                series = Series(title=title, sort_title=title.lower())
                session.add(series)
                await session.flush()
                series_ids.append(series.id)
                issue = Issue(series_id=series.id, issue_number=number)
                session.add(issue)
                await session.flush()
                owner = DownloadHistory(
                    title=f"{title} #{number}",
                    issue_id=issue.id,
                    state=state,
                    download_client=DownloadClientType.AIRDCPP,
                    download_url="adc://test.invalid",
                )
                session.add(owner)
                await session.flush()
                update = build_download_operation_update(owner)
                if state == DownloadState.QUEUED:
                    update = replace(update, phase="mutation_pending")
                await publish_operation_progress(session, update)
                rows.append((owner.id, update))
        return rows, series_ids

    async def cleanup():
        async with get_session_factory().begin() as session:
            await session.execute(
                delete(OperationProgress).where(
                    OperationProgress.operation_type == Kind.DOWNLOAD,
                    OperationProgress.operation_key.in_([str(key) for key, _ in rows]),
                )
            )
            await session.execute(delete(Series).where(Series.id.in_(series_ids)))

    rows, series_ids = _run_async_blocking(seed())
    try:
        yield rows
    finally:
        _run_async_blocking(cleanup())


def test_reconciled_cancel_and_dismissed_failure_stay_out_after_late_callbacks(
    authed_page, seeded_server, downloads
):
    page = authed_page
    page.goto(f"{seeded_server}/series")
    button = page.get_by_test_id("header-activity").locator(":scope > button")
    panel = page.get_by_test_id("header-activity-popover")
    entries = panel.get_by_test_id("header-activity-operation")
    expect(button).to_have_accessible_name("Background activity: 3 background operations active")
    button.click()
    expect(entries).to_have_count(3)

    async def reconcile():
        async with get_session_factory().begin() as session:
            for (key, _), reason in zip(
                downloads[:2], ("No download client available", "Cancelled by user"), strict=True
            ):
                owner = await session.get(DownloadHistory, key)
                owner.state = DownloadState.FAILED
                owner.error_message = reason
            await session.flush()
            assert await reconcile_download_operations(session) == 2

    _run_async_blocking(reconcile())
    expect(button).to_have_accessible_name(
        "Background activity: 1 activity needs attention", timeout=8000
    )
    failed = entries.filter(has_text="Sunstone #7")
    expect(failed).to_contain_text("No download client available")
    cancelled = entries.filter(has_text="Excalibur #12")
    expect(cancelled).to_contain_text("Cancelled by user")
    failed.get_by_role("button", name="Dismiss notification").click()
    expect(failed).to_have_count(0)
    expect(cancelled).to_have_count(0, timeout=22000)

    async def late_callbacks():
        for _, update in downloads[:2]:
            await queue_operation_progress(update)
        await drain_operation_progress_updates()

    _run_async_blocking(late_callbacks())
    page.reload()
    expect(button).to_have_accessible_name("Background activity: 1 background operation active")
    button.click()
    expect(entries.filter(has_text="Continuing transfer #1")).to_be_visible()
    snapshot = page.request.get(f"{seeded_server}/api/v1/activity").json()
    assert [(row["title"], row["state"]) for row in snapshot["operations"]] == [
        ("Continuing transfer #1", OperationProgressState.RUNNING.value)
    ]
    expect(entries).to_have_count(1)
