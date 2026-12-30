"""Follow a real notification into History on an isolated browser server."""

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.database import get_session_factory
from pullbox.services.utility_operation_progress import project_utility_operation_progress
from pullbox.utilities.models import JobState, JobType, UtilityJob, UtilityJobItem

pytestmark = pytest.mark.e2e

_REVIEW = "a" * 32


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
