"""Mass Convert uses the same issue navigation in Queue and History."""

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from tests.e2e.pages.utilities import UtilitiesPage

pytestmark = pytest.mark.e2e


async def _seed_review(state):
    async with get_session_factory().begin() as session:
        job = UtilityJob(
            id=uuid4().hex,
            display_name=f"Review {state}",
            job_type=JobType.MASS_CONVERT_PIPELINE,
            config="{}",
            state=state,
            warning_count=1,
            total_items=2,
            skipped_items=1,
            completed_at=datetime.now(UTC).isoformat() if state == JobState.COMPLETED else None,
        )
        job.items.append(
            UtilityJobItem(
                id=uuid4().hex,
                file_path="/private/library/Detective.cbz",
                operation="pipeline",
                item_index=0,
                state=ItemState.SKIPPED,
                warning_message="Review Summary in Edit metadata.",
                after_state=json.dumps(
                    {"outcome": "metadata_review", "issue_id": 1, "fields": ["Summary"]}
                ),
            )
        )
        session.add(job)


def test_mass_convert_review_in_queue_and_history(authed_page, seeded_server):
    page = authed_page
    utilities = UtilitiesPage(page, seeded_server)
    for state in (JobState.PAUSED, JobState.COMPLETED):
        seeded_server.run_on_server(_seed_review(state))
    utilities.goto("queue")
    row = utilities.queue_panel.get_by_test_id("utilities-queue-active-job").filter(
        has_text="Review PAUSED"
    )
    row.get_by_role("button", name="View exceptions").click()
    panel = page.get_by_test_id("metadata-job-exceptions")
    expect(panel).to_contain_text("Detective.cbz")
    expect(panel).not_to_contain_text("/private/")
    expect(panel.get_by_role("link", name="Open issue")).to_have_attribute("href", "/issues/1")
    utilities.goto("history")
    page.locator("tr").filter(has_text="Review COMPLETED").get_by_role(
        "button", name="Toggle job details"
    ).first.click()
    expect(panel).to_contain_text("Fields: Summary")
    expect(panel.get_by_role("link", name="Open issue")).to_have_attribute("href", "/issues/1")
