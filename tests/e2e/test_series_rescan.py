"""Rescan progress and saved results stay on the series page without navigation."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e


def _assert_action_widths_match(page, *, with_results=False):
    buttons = [
        page.get_by_test_id("series-action-search"),
        page.get_by_test_id("series-action-rescan"),
    ]
    if with_results:
        buttons.append(page.get_by_role("button", name="Rescan results", exact=True))
    expect(
        page.get_by_test_id("series-metadata-links").get_by_test_id("series-action-refresh")
    ).to_be_visible()
    widths = []
    for button in buttons:
        expect(button).to_be_visible()
        widths.append(button.bounding_box()["width"])
    assert max(widths) - min(widths) <= 1, widths


def test_rescan_progress_completes_without_replacing_the_page(authed_page, seeded_server, tmp_path):
    page = authed_page
    state = {"started": False, "complete": False}

    def report(route):
        if route.request.method == "POST":
            state["started"] = True
            route.fulfill(status=202, json={"job_id": "rescan-test", "state": "QUEUED"})
            return
        job = None
        if state["started"]:
            job = {
                "id": "rescan-test",
                "state": "COMPLETED" if state["complete"] else "RUNNING",
                "active": not state["complete"],
                "percent": 100 if state["complete"] else 25,
                "error": None,
            }
        route.fulfill(
            json={
                "job": job,
                "counts": {"added": 1, "review": 2} if state["complete"] else {},
                "items": [
                    {
                        "id": "file-1",
                        "path": "/comics/Batman/mystery.cbz",
                        "reason": "No unique issue matches.",
                    },
                    {
                        "id": "file-2",
                        "path": "/comics/Batman/legacy.cbz",
                        "reason": "Review the current file before confirming its checksum.",
                        "checksum_review": True,
                    },
                ]
                if state["complete"]
                else [],
                "page": 1,
                "pages": 1,
            }
        )

    page.route("**/api/v1/series/1/rescan**", report)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{seeded_server}/series/1")
    _assert_action_widths_match(page)
    page.evaluate(
        "window.rescanPageSentinel = document.querySelector('[data-testid=series-detail-page]')"
    )
    page.get_by_test_id("series-action-rescan").click()
    dialog = page.get_by_role("dialog", name="Rescan folder")
    expect(dialog).to_be_visible()
    expect(dialog).to_be_focused()
    expect(dialog.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "25")
    expect(page.get_by_test_id("series-action-rescan")).to_be_disabled()
    state["complete"] = True
    expect(dialog.get_by_text("Rescan complete", exact=True)).to_be_visible(timeout=10000)
    expect(dialog.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "100")
    expect(dialog.get_by_text("1 added", exact=False)).to_be_visible()
    expect(dialog.get_by_role("button", name="Review in Import")).to_be_visible()
    expect(dialog.get_by_role("link", name="Review legacy checksums")).to_have_attribute(
        "href", "/utilities/reconcile-metadata?checksums=true#legacy-checksums"
    )
    expect(page.get_by_test_id("series-action-rescan")).to_be_enabled()
    assert page.evaluate(
        "window.rescanPageSentinel === document.querySelector('[data-testid=series-detail-page]')"
    )
    page.screenshot(path=str(tmp_path / "series-rescan-complete.png"))
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(page.get_by_test_id("series-action-rescan")).to_be_focused()
    results = page.get_by_role("button", name="Rescan results", exact=True)
    results.click()
    expect(dialog).to_be_visible()
    expect(dialog).to_be_focused()
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(results).to_be_focused()
    requests = []

    def start_import(route):
        requests.append(route.request.post_data_json)
        route.fulfill(status=201, json={"id": 17})

    page.route("**/api/v1/import", start_import)
    page.route(
        "**/import?tab=collection&resume_job_id=17",
        lambda route: route.fulfill(content_type="text/html", body="Import review"),
    )
    page.set_viewport_size({"width": 390, "height": 844})
    _assert_action_widths_match(page, with_results=True)
    results.click()
    bounds = dialog.bounding_box()
    assert bounds is not None and bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= 390
    expect(dialog.get_by_role("button", name="Close", exact=True)).to_be_in_viewport()
    page.screenshot(path=str(tmp_path / "series-rescan-mobile.png"))
    dialog.get_by_role("button", name="Review in Import").click()
    expect(page).to_have_url(f"{seeded_server}/import?tab=collection&resume_job_id=17")
    assert requests == [
        {
            "source_path": "/comics/Batman/mystery.cbz",
            "file_paths": ["/comics/Batman/mystery.cbz"],
            "source_type": "filesystem",
            "file_handling_mode": "in_place",
        }
    ]


def test_closing_running_rescan_focuses_results(authed_page, seeded_server):
    page = authed_page
    job = {"id": "rescan-test", "state": "RUNNING", "active": True, "percent": 25}
    started = False

    def report(route):
        nonlocal started
        if route.request.method == "POST":
            started = True
            route.fulfill(status=202, json={"job_id": job["id"], "state": "QUEUED"})
            return
        route.fulfill(json={"job": job if started else None, "counts": {}, "items": []})

    page.route("**/api/v1/series/1/rescan**", report)
    page.goto(f"{seeded_server}/series/1")
    start = page.get_by_test_id("series-action-rescan")
    start.click()
    dialog = page.get_by_role("dialog", name="Rescan folder")
    expect(dialog.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "25")
    expect(start).to_be_disabled()
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    results = page.get_by_role("button", name="Rescan results", exact=True)
    expect(results).to_be_focused()
    page.keyboard.press("Enter")
    expect(dialog).to_be_focused()
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(results).to_be_focused()


def test_rescan_sync_review_opens_matching_file_report(authed_page, seeded_server):
    page = authed_page
    page.set_viewport_size({"width": 365, "height": 800})
    sync = {"id": "b" * 32, "state": "COMPLETED", "active": False, "total": 1, "attention": 1}
    page.route(
        "**/api/v1/series/1/rescan**",
        lambda route: route.fulfill(
            json={
                "job": {"id": "a" * 32, "state": "COMPLETED", "active": False, "percent": 100},
                "sync": sync,
                "counts": {"added": 1, "review": 1},
                "page": 1,
                "pages": 1,
                "items": [
                    {
                        "id": "missing",
                        "path": "/library/Gone.cbz",
                        "reason": "File is missing.",
                        "issue_id": 2,
                        "retry_later": True,
                    }
                ],
            }
        ),
    )
    page.route(
        "**/api/v1/series/1/metadata-propagation/job**",
        lambda route: route.fulfill(
            json={
                "job": sync,
                "mode": "sync",
                "rescan": True,
                "counts": {"attention": 1},
                "page": 1,
                "pages": 1,
                "targets": [
                    {
                        "issue_id": 3,
                        "label": "Issue 3",
                        "outcome": "attention",
                        "reason": "Review Summary in Edit metadata.",
                    }
                ],
            }
        ),
    )
    page.goto(f"{seeded_server}/series/1")
    page.get_by_role("button", name="Rescan results").click()
    scan = page.get_by_role("dialog", name="Rescan folder")
    expect(scan.get_by_role("button", name="Review in Import")).to_have_count(0)
    expect(scan.get_by_role("link", name="Review issue")).to_have_attribute("href", "/issues/2")
    scan.get_by_role("button", name="Review comic files").click()
    expect(scan).not_to_be_visible()
    review = page.get_by_test_id("series-propagation-dialog")
    expect(review.get_by_text("Review Summary in Edit metadata.")).to_be_visible()
    expect(review.get_by_role("link", name="Review issue")).to_have_attribute("href", "/issues/3")
    expect(review.get_by_role("button", name="Preview comic files")).to_have_count(0)
    page.keyboard.press("Escape")
    expect(review).not_to_be_visible()


@pytest.mark.parametrize("remember", [False, True])
def test_size_retry_checks_only_the_selected_file(authed_page, seeded_server, remember):
    from tests.e2e.accessibility import assert_no_axe_violations

    page = authed_page
    page.set_viewport_size({"width": 340, "height": 750})
    requests = []
    job = {"id": "a" * 32, "state": "COMPLETED", "active": False, "percent": 100}
    review = {"expanded_bytes": 2608777759, "limit_bytes": 2097152000, "sync_only": True}
    items = [
        {
            "id": "b" * 32,
            "path": "/comics/Legacy.cbz",
            "reason": "Too large.",
            "size_review": review,
        },
        {"id": "c" * 32, "path": "/comics/Other.cbz", "reason": "Another issue."},
    ]

    def report(route):
        if route.request.method == "POST":
            requests.append(route.request.post_data_json)
            items.pop(0)
            route.fulfill(json={"outcome": "unchanged", "reason": "Existing edition verified."})
        else:
            route.fulfill(
                json={
                    "job": job,
                    "counts": {"review": len(items)},
                    "items": items,
                    "page": 1,
                    "pages": 1,
                }
            )

    page.route("**/api/v1/series/1/rescan**", report)
    page.goto(f"{seeded_server}/series/1")
    page.get_by_role("button", name="Rescan results").click()
    dialog = page.get_by_role("dialog", name="Rescan folder")
    expect(dialog.get_by_text("2,608,777,759 bytes", exact=False)).to_be_visible()
    expect(dialog.get_by_text("metadata sync only", exact=False)).to_be_visible()
    expect(dialog.get_by_role("button", name="Review in Import")).to_have_count(1)
    assert dialog.evaluate("e => e.scrollWidth <= e.clientWidth")
    assert_no_axe_violations(
        page, name="rescan-size", include=["[aria-labelledby=series-rescan-title]"]
    )
    assert not requests
    dialog.get_by_role(
        "button", name="Allow for this file" if remember else "Allow once", exact=True
    ).click()
    expect(dialog.get_by_text("Too large.")).to_have_count(0)
    expect(dialog.get_by_text("Another issue.")).to_be_visible()
    assert requests == [{"job_id": job["id"], "item_id": "b" * 32, "remember": remember}]
