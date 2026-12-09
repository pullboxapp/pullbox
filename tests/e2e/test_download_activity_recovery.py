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
from pullbox.services.operation_progress import OperationProgressUpdate, publish_operation_progress
from pullbox.services.operation_progress_dispatch import (
    drain_operation_progress_updates,
    queue_operation_progress,
)
from tests.e2e.conftest import _run_async_blocking

pytestmark = pytest.mark.e2e


def test_activity_view_opens_history_size_icon_and_confirms_retry(authed_page, seeded_server):
    async def seed():
        async with get_session_factory().begin() as session:
            series = Series(title="Thor Omnibus", sort_title="Thor Omnibus")
            session.add(series)
            await session.flush()
            issue = Issue(series_id=series.id, issue_number=1)
            session.add(issue)
            await session.flush()
            download = DownloadHistory(
                issue_id=issue.id,
                title="Thor Omnibus #001.cbz",
                download_client=DownloadClientType.AIRDCPP,
                download_url="adc://test.invalid",
                downloaded_path="/Downloads/Thor Omnibus #001.cbz",
                state=DownloadState.FAILED,
                error_message=(
                    "File safety: Archive decompressed size (2,489,078,729 bytes) "
                    "exceeds limit (2,097,152,000 bytes)"
                ),
            )
            session.add(download)
            await session.flush()
            await publish_operation_progress(
                session,
                OperationProgressUpdate(
                    operation_type=Kind.POST_PROCESSING,
                    operation_key=str(download.id),
                    revision=None,
                    state=OperationProgressState.FAILED,
                    phase="failed",
                    title=download.title,
                    detail_url="/downloads",
                    attention_required=True,
                ),
            )
            return series.id, download.id

    series_id, download_id = _run_async_blocking(seed())
    page = authed_page
    approval_path = f"/api/v1/downloads/{download_id}/allow-size-and-process"
    page.route(f"**{approval_path}", lambda route: route.fulfill(json={"status": "queued"}))
    try:
        page.goto(f"{seeded_server}/series")
        page.get_by_test_id("header-activity").locator(":scope > button").click()
        entry = page.get_by_test_id("header-activity-operation").filter(has_text="Thor Omnibus")
        entry.get_by_role("link", name="View", exact=True).click()

        row = page.locator(f"#pp-history-item-{download_id}")
        icon = row.get_by_role("button", name="Allow once and process")
        expect(icon).to_be_visible()
        assert icon.locator("svg").count() == 1
        icon.focus()
        icon.press("Enter")
        dialog = page.get_by_role("dialog", name="Allow once and process")
        expect(dialog).to_contain_text("2,489,078,729 bytes")
        expect(dialog).to_contain_text("Use the file already downloaded")
        with page.expect_request(lambda request: request.url.endswith(approval_path)) as queued:
            dialog.get_by_role("button", name="Allow once and process").click()
        assert queued.value.method == "POST"
        assert queued.value.post_data_json == {
            "expanded_bytes": 2_489_078_729,
            "limit_bytes": 2_097_152_000,
        }
    finally:

        async def cleanup():
            async with get_session_factory().begin() as session:
                await session.execute(
                    delete(OperationProgress).where(
                        OperationProgress.operation_type == Kind.POST_PROCESSING,
                        OperationProgress.operation_key == str(download_id),
                    )
                )
                await session.execute(delete(Series).where(Series.id == series_id))

        _run_async_blocking(cleanup())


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
