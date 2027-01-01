"""Follow a real notification into History on an isolated browser server."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect
from sqlalchemy import delete, select

from pullbox.database import get_session_factory
from pullbox.models.operation_progress import OperationProgress
from pullbox.services.operation_progress import publish_operation_progress
from pullbox.services.utility_operation_progress import (
    build_utility_operation_update,
    project_utility_operation_progress,
)
from pullbox.utilities.models import JobState, JobType, UtilityJob, UtilityJobItem

pytestmark = pytest.mark.e2e

_REVIEW = "a" * 32


@pytest.fixture
def resumed_preview(seeded_server):
    key = "d" * 32

    async def seed():
        now = datetime.now(UTC)
        async with get_session_factory().begin() as db:
            job = UtilityJob(
                id=key,
                job_type=JobType.METADATA_ENRICHMENT,
                display_name="Resumed preview",
                total_items=12,
                started_at=(now - timedelta(hours=1)).isoformat(),
            )
            db.add(job)
            for state, ago, done in (
                (JobState.RUNNING, 3600, 0),
                (JobState.PAUSED, 3594, 2),
                (JobState.QUEUED, 7, 2),
                (JobState.RUNNING, 6, 2),
                (JobState.RUNNING, 0, 4),
            ):
                job.state, job.completed_items = state, done
                if ago == 6:
                    job.started_at = (now - timedelta(seconds=ago)).isoformat()
                await db.flush()
                await publish_operation_progress(
                    db,
                    replace(
                        build_utility_operation_update(job), event_at=now - timedelta(seconds=ago)
                    ),
                )

    async def clear():
        async with get_session_factory().begin() as db:
            await db.execute(
                delete(OperationProgress).where(OperationProgress.operation_key == key)
            )
            await db.execute(delete(UtilityJob).where(UtilityJob.id == key))

    seeded_server.run_on_server(seed())
    try:
        yield
    finally:
        seeded_server.run_on_server(clear())


def test_resumed_preview_uses_active_time_in_queue_and_activity(
    authed_page, seeded_server, resumed_preview
):
    page = authed_page
    page.goto(f"{seeded_server}/utilities?tab=queue")
    row = page.get_by_test_id("utilities-queue-active-job").filter(has_text="Resumed preview")
    expect(row).to_contain_text("4 / 12 processed")
    expect(row).to_contain_text("~24s remaining")
    page.get_by_test_id("header-activity").locator(":scope > button").click()
    entry = page.get_by_test_id("header-activity-operation").filter(has_text="Resumed preview")
    expect(entry).to_contain_text("12s elapsed")
    expect(entry).to_contain_text("24 sec remaining")


async def _scheduled_sweep(*, finished=False):
    from pullbox.tasks.metadata_sweep_state import MetadataSweep, SweepException, save_sweep

    now = datetime.now(UTC)
    state = MetadataSweep(
        active=not finished,
        total=4,
        checked=4 if finished else 2,
        cursor=2,
        upper_bound=4,
        started_at=(now - timedelta(minutes=5)).timestamp(),
        ended_at=now.timestamp() if finished else 0,
        retry_at=0 if finished else (now + timedelta(hours=1)).timestamp(),
        wait_reason="" if finished else "Waiting for provider retry",
    )
    if finished:
        state.record([SweepException(1, "Check series link.")])
    async with get_session_factory().begin() as db:
        await save_sweep(db, "sync_new_issues", state)


@pytest.fixture
def seeded_sweep(seeded_server):
    from pullbox.models.config import SystemConfig

    async def clear_sweep():
        async with get_session_factory().begin() as db:
            await db.execute(
                delete(OperationProgress).where(
                    OperationProgress.operation_key == "scheduled:sync_new_issues"
                )
            )
            await db.execute(
                delete(SystemConfig).where(
                    SystemConfig.key.in_(
                        ("metadata_sweep_sync_new_issues", "scheduler.history.sync_new_issues")
                    )
                )
            )

    seeded_server.run_on_server(_scheduled_sweep())
    try:
        yield
    finally:
        seeded_server.run_on_server(clear_sweep())


def test_scheduled_sweep_navigation_without_duplicate_controls(
    authed_page, seeded_server, seeded_sweep
):
    page = authed_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{seeded_server}/utilities?tab=queue")
    row = page.get_by_test_id("utilities-queue-active-job").filter(has_text="Sync New Issues")
    expect(row).to_contain_text("2 of 4 series checked")
    expect(row.get_by_role("link", name="View task")).to_have_attribute(
        "href", "/system?tab=tasks#task-sync_new_issues"
    )
    expect(row.get_by_role("button")).to_have_count(0)
    page.get_by_test_id("header-activity").locator(":scope > button").click()
    entry = page.get_by_test_id("header-activity-operation").filter(has_text="Sync New Issues")
    expect(entry).to_contain_text("Resumes")
    expect(entry.get_by_role("button", name="Cancel")).to_have_count(0)
    entry.get_by_role("link", name="View").click()
    task = page.locator("#task-sync_new_issues")
    expect(page).to_have_url(f"{seeded_server}/system?tab=tasks#task-sync_new_issues")
    expect(task).to_be_focused()
    expect(task).to_contain_text("Waiting for provider retry")
    seeded_server.run_on_server(_scheduled_sweep(finished=True))
    page.goto(f"{seeded_server}/utilities?tab=history")
    history = page.get_by_test_id("scheduled-task-history")
    history.locator("summary").click()
    expect(history).to_contain_text("4 of 4 series checked")
    expect(history.get_by_role("link", name="Sync New Issues")).to_have_count(1)
    history.get_by_role("link", name="Sync New Issues").click()
    expect(task).to_be_focused()
    expect(task).to_contain_text("Partial")
    assert not errors


async def _seed_history():
    async with get_session_factory().begin() as db:
        review = UtilityJob(
            id=_REVIEW,
            job_type=JobType.FILE_METADATA,
            display_name="File metadata review",
            state=JobState.COMPLETED,
            total_items=2,
            completed_items=1,
            failed_items=1,
            completed_at="2025-01-01T00:00:00Z",
        )
        db.add(review)
        db.add_all(
            UtilityJob(
                id=f"{key:032x}",
                job_type=JobType.METADATA_ENRICHMENT,
                display_name="Routine result",
                state=JobState.COMPLETED,
                completed_at="2026-01-01T00:00:00Z",
            )
            for key in range(27)
        )
        await db.flush()
        db.add(
            UtilityJobItem(
                id="b" * 32,
                job_id=_REVIEW,
                item_index=1,
                operation="write",
                state="FAILED",
                before_state='{"issue_id":1}',
                error_message="Check this edition before writing.",
            )
        )
        await project_utility_operation_progress(db, review)


async def _new_completion():
    async with get_session_factory().begin() as db:
        db.add(
            UtilityJob(
                id="c" * 32,
                job_type=JobType.FILE_METADATA,
                display_name="Late completion",
                state=JobState.COMPLETED,
            )
        )


async def _remaining():
    async with get_session_factory()() as db:
        return set(await db.scalars(select(UtilityJob.id)))


def test_utility_activity_review_dismissal_and_stale_clear(authed_page, seeded_server):
    page = authed_page
    seeded_server.run_on_server(_seed_history())
    page.goto(f"{seeded_server}/utilities?tab=queue")
    toggle = page.get_by_test_id("header-activity").locator(":scope > button")
    toggle.click()
    entry = page.get_by_test_id("header-activity-operation").filter(has_text="File metadata review")
    entry.get_by_role("link", name="View").click()
    expect(page).to_have_url(
        f"{seeded_server}/utilities?tab=history&job_id={_REVIEW}#utility-job-{_REVIEW}"
    )
    row = page.locator(f"#utility-job-{_REVIEW}")
    expect(row.get_by_role("button", name="Toggle job details")).to_have_attribute(
        "aria-expanded", "true"
    )
    panel = page.get_by_test_id("metadata-job-exceptions")
    expect(panel).to_contain_text("Check this edition before writing.")
    expect(panel.get_by_role("link", name="Open issue")).to_have_attribute("href", "/issues/1")
    toggle.click()
    with page.expect_response("**/api/v1/activity/*/acknowledge") as dismissed:
        entry.get_by_role("button", name="Dismiss notification").click()
    assert dismissed.value.ok
    expect(entry).to_have_count(0)
    page.keyboard.press("Escape")
    page.reload()
    expect(panel).to_contain_text("Check this edition before writing.")
    with page.expect_response("**/api/v1/activity*"):
        toggle.click()
    expect(entry).to_have_count(0)
    page.keyboard.press("Escape")

    clear = page.get_by_test_id("utilities-history-clear")
    dialog = page.locator("#pb-confirm-dialog")
    clear.click()
    expect(dialog).to_contain_text("27 history records")
    expect(dialog).to_contain_text("1 protected record")
    seeded_server.run_on_server(_new_completion())
    with page.expect_response("**/api/v1/utilities/history") as changed:
        dialog.get_by_role("button", name="Clear History").click()
    assert changed.value.status == 422
    expect(page.get_by_text("History changed or the preview expired.", exact=False)).to_be_visible()
    assert len(seeded_server.run_on_server(_remaining())) == 29
    clear.click()
    expect(dialog).to_contain_text("28 history records")
    with page.expect_response("**/api/v1/utilities/history") as applied:
        dialog.get_by_role("button", name="Clear History").click()
    assert applied.value.ok
    expect(page.get_by_test_id("utilities-history-table")).not_to_contain_text("Routine result")
    expect(row).to_contain_text("Kept on clear")
    assert seeded_server.run_on_server(_remaining()) == {_REVIEW}

    row.get_by_role("button", name="Discard recovery information").click()
    expect(dialog).to_contain_text("This job has failures or items to review.")
    with page.expect_response(f"**/api/v1/utilities/jobs/{_REVIEW}") as discarded:
        dialog.get_by_role("button", name="Discard and delete").click()
    assert discarded.value.status == 204
    expect(row).to_have_count(0)
    assert not seeded_server.run_on_server(_remaining())
