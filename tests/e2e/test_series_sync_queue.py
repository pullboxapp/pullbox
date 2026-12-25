"""Activity and Utilities control the run; Series Details only shows exceptions."""

from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.services import series_provider_sync as sync
from tests.e2e.pages.series_detail import SeriesDetailPage
from tests.e2e.pages.utilities import UtilitiesPage

pytestmark = pytest.mark.e2e


def test_refresh_queues_silently_without_hiding_file_review(authed_page, seeded_server):
    page = authed_page
    run = {"run_id": "f" * 32, "phase": "catalog", "total": 2, "done": 0}
    scheduled = []

    def schedule(route):
        scheduled.append(route.request.headers.get("x-pullbox-series-sync"))
        route.fulfill(status=202, json=run, headers={"X-Pullbox-Series-Sync": "queued"})

    page.route("**/api/v1/series/1/refresh", schedule)
    page.route(
        "**/api/v1/series/1/metadata-sync",
        lambda route: route.fulfill(
            json=run if scheduled else None,
            body=None if scheduled else "null",
        ),
    )
    with page.expect_response("**/api/v1/series/1/metadata-sync"):
        SeriesDetailPage(page, seeded_server).goto(1)
    navigations = []
    page.on("framenavigated", lambda frame: navigations.append(frame.url))
    with page.expect_response("**/api/v1/series/1/metadata-sync"):
        page.get_by_test_id("series-action-refresh").click()
    assert scheduled == ["background"]
    card = page.get_by_test_id("series-metadata-links")
    panel = page.get_by_test_id("series-sync-status")
    expect(panel).to_have_attribute("data-phase", "catalog")
    expect(panel).to_be_hidden()
    expect(card.get_by_test_id("series-action-refresh")).to_be_disabled()
    expect(card.get_by_role("button", name="Link provider", exact=True)).to_be_disabled()
    run.update(
        phase="finished",
        done=2,
        sidecar_outcome="review",
        sidecar_counts={"updated": 1, "current": 0, "blocked": 1},
    )
    expect(panel).to_have_attribute("data-phase", "finished")
    expect(card.get_by_test_id("series-action-refresh")).to_be_enabled()
    expect(card.get_by_text("Metadata check complete.", exact=False)).to_be_hidden()
    expect(page.get_by_text("1 not written", exact=False)).to_be_visible()
    assert not navigations


async def _deferred_run(*, delay=timedelta(hours=1), with_exception=False):
    # Use the real queue, but keep provider I/O out of the browser test.
    async with get_session_factory().begin() as db:
        await sync.enqueue(db, 1, "local", linked=False, before=None)
        row = await sync._row(db, 1)
        work = sync._Work.model_validate(row.payload)
        work.due = datetime.now(UTC) + delay
        work.started = True
        work.wait_provider = "Metron"
        work.progress.done = 1
        work.progress.total = 2
        work.progress.wait_reason = "Metron rate limit"
        if with_exception:
            work.progress.notices = [f"Review candidate {n}." for n in range(1, 54)]
            work.record(
                1,
                [
                    sync.LookupFailure(
                        issue_id=1,
                        number="1",
                        provider="GCD API",
                        code="not_found",
                        message="Issue missing from this catalog.",
                        external_id="189",
                    )
                ],
            )
        await sync._checkpoint(db, row, work)
        return work.due.isoformat()


def test_metadata_exceptions_are_actionable_in_queue_and_history(authed_page, seeded_server):
    page = authed_page
    seeded_server.run_on_server(_deferred_run(with_exception=True))
    utilities = UtilitiesPage(page, seeded_server)
    utilities.goto("queue")
    row = utilities.queue_panel.get_by_test_id("utilities-queue-active-job").filter(
        has_text="Sync metadata: Batman"
    )
    expect(row).to_contain_text("Resumes")
    row.get_by_role("button", name="View exceptions").click()
    panel = page.get_by_test_id("metadata-job-exceptions")
    expect(panel).to_contain_text("Issue missing from this catalog.")
    expect(panel.get_by_role("link", name="Open issue")).to_have_attribute("href", "/issues/1")
    row.get_by_role("button", name="Cancel job").click()
    expect(row).to_have_count(0)
    utilities.goto("history")
    history = page.get_by_role("link", name="Sync metadata: Batman").first
    with page.expect_request("**/utilities/jobs/*/logs?*") as initial:
        history.locator("xpath=ancestor::tr").get_by_role(
            "button", name="Toggle job details"
        ).click()
    assert "limit=50&" in initial.value.url
    expect(panel).to_contain_text("GCD API")
    expect(panel).not_to_contain_text("Metron rate limit")
    expect(panel.get_by_role("link", name="Open issue")).to_have_attribute("href", "/issues/1")
    panel.get_by_role("button", name="Next exceptions").click()
    expect(panel).to_contain_text("Page 2")
    detail = page.get_by_test_id("utilities-history-job-detail-placeholder").filter(has=panel)
    with page.expect_response("**/utilities/jobs/*/logs?*search=*"):
        detail.get_by_placeholder("Search...").fill("candidate 53")
    expect(detail).to_contain_text("Review candidate 53.")


def test_history_review_link_opens_only_the_matching_run(authed_page, seeded_server):
    page = authed_page
    state = {
        "run_id": "d" * 32,
        "phase": "finished",
        "notices": [],
        "matches": [
            {"issue_id": 1, "number": "1", "source": "gcd_local", "external_id": "372"},
        ],
    }
    page.route("**/api/v1/series/1/metadata-sync", lambda route: route.fulfill(json=state))
    page.goto(f"{seeded_server}/series/1?review_matches={'c' * 32}")
    expect(page.get_by_role("button", name="Review matches")).to_be_visible()
    dialog = page.get_by_role("dialog", name="Review matches")
    expect(dialog).to_be_hidden()
    page.goto(f"{seeded_server}/series/1?review_matches={state['run_id']}")
    expect(dialog).to_be_visible()
    expect(page).to_have_url(f"{seeded_server}/series/1")


def test_history_retry_uses_only_the_selected_run(authed_page, seeded_server):
    async def failed_lookup():
        async with get_session_factory().begin() as db:
            await sync.enqueue(db, 1, "local", linked=False, before=None)
            row = await sync._row(db, 1)
            work = sync._Work.model_validate(row.payload)
            work.started = True
            work.progress.done = work.progress.total = 1
            work.progress.phase = "finished"
            work.record(
                1,
                [
                    sync.LookupFailure(
                        issue_id=1,
                        number="1",
                        provider="Metron",
                        code="timeout",
                        message="Issue details timed out.",
                        retryable=True,
                    )
                ],
            )
            work.targets.append(
                sync.series_lookup.LookupTarget(
                    issue_id=1,
                    number="1",
                    sources={"metron_api": (1, "10", 1)},
                )
            )
            await sync._checkpoint(db, row, work)
            return work.progress.run_id

    page = authed_page
    run_id = seeded_server.run_on_server(failed_lookup())
    utilities = UtilitiesPage(page, seeded_server)
    utilities.goto("history")
    history = page.get_by_role("link", name="Sync metadata: Batman").first
    history.locator("xpath=ancestor::tr").get_by_role("button", name="Toggle job details").click()
    url = "**/api/v1/series/1/metadata-sync"
    page.route(url, lambda route: route.fulfill(json={"run_id": "e" * 32}))
    with page.expect_request(url) as request:
        page.get_by_role("button", name="Retry failed lookups").click()
    assert request.value.method == "POST"
    assert request.value.headers.get("x-csrf-token")
    assert request.value.post_data_json == {"run_id": run_id, "action": "retry"}
    expect(page).to_have_url(f"{seeded_server}/utilities?tab=queue")


def test_metadata_activity_controls_follow_the_same_run(authed_page, seeded_server, tmp_path):
    page = authed_page
    due = seeded_server.run_on_server(_deferred_run(delay=timedelta(hours=26)))
    utilities = UtilitiesPage(page, seeded_server)
    utilities.goto("queue")
    queue_row = utilities.queue_panel.get_by_test_id("utilities-queue-active-job").filter(
        has_text="Sync metadata: Batman"
    )
    toggle = page.get_by_test_id("header-activity").locator(":scope > button")
    toggle.click()
    entry = page.get_by_test_id("header-activity-operation").filter(
        has_text="Batman (2016)", has=page.get_by_role("progressbar")
    )
    expect(entry).to_contain_text("Metadata synchronization")
    expect(entry).to_contain_text("1 of 2 issues checked")
    expect(entry.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "50")
    expected = page.evaluate("due => window._pb.format(due)", due)
    expect(entry).to_contain_text(f"Waiting for Metron Resumes {expected}")
    entry.get_by_role("button", name="Pause", exact=True).click()
    expect(entry.get_by_role("button", name="Resume", exact=True)).to_be_visible()
    expect(entry).not_to_contain_text("Resumes")
    expect(queue_row.get_by_role("button", name="Resume job")).to_be_visible()
    entry.get_by_role("link", name="View").click()
    expect(page).to_have_url(f"{seeded_server}/series/1")
    panel = page.get_by_test_id("series-sync-status")
    refresh = page.get_by_test_id("series-action-refresh")
    expect(refresh).to_be_disabled()
    expect(panel).to_be_hidden()
    page.set_viewport_size({"width": 360, "height": 740})
    toggle.click()
    entry.get_by_role("button", name="Resume", exact=True).click()
    expect(entry).to_contain_text(f"Waiting for Metron Resumes {expected}")
    expect(panel).to_be_hidden()
    expect(refresh).to_be_disabled()
    assert entry.evaluate("el => el.scrollWidth <= el.clientWidth")
    entry.screenshot(path=tmp_path / "sync-activity-mobile.png")
    entry.get_by_role("button", name="Cancel", exact=True).click()
    expect(entry).to_have_count(0)
    expect(
        page.get_by_test_id("header-activity-popover").get_by_role(
            "button", name="Cancel", exact=True
        )
    ).to_have_count(0)
    expect(refresh).to_be_enabled()
    expect(panel).to_be_hidden()
    expect(page.get_by_text("Synchronization cancelled.", exact=False)).to_be_hidden()


def test_metadata_queue_controls_and_series_history_link(authed_page, seeded_server):
    page = authed_page
    seeded_server.run_on_server(_deferred_run())
    utilities = UtilitiesPage(page, seeded_server)
    utilities.goto("queue")
    row = utilities.queue_panel.get_by_test_id("utilities-queue-active-job").filter(
        has_text="Sync metadata: Batman"
    )
    expect(row).to_contain_text("Metron rate limit")
    expect(row.get_by_role("link")).to_have_attribute("href", "/series/1")
    row.get_by_role("button", name="Pause job").click()
    expect(row.get_by_role("button", name="Resume job")).to_be_visible()
    row.get_by_role("link").click()
    expect(page.get_by_test_id("series-action-refresh")).to_be_disabled()
    expect(page.get_by_test_id("series-sync-status")).to_be_hidden()
    utilities.goto("queue")
    row.get_by_role("button", name="Resume job").click()
    expect(row).to_contain_text("Metron rate limit")
    row.get_by_role("button", name="Cancel job").click()
    expect(row).to_have_count(0)
    utilities.goto("history")
    history = page.get_by_role("link", name="Sync metadata: Batman").first
    expect(history).to_have_attribute("href", "/series/1")
    expect(history.locator("xpath=ancestor::tr")).to_contain_text("Cancelled")
