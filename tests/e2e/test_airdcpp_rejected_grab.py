"""Rejected DC results use explicit approval without bypassing replacement review."""

import json

import pytest
from playwright.sync_api import expect

from pullbox.ui.issue_search import dc_release
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.issue_search_batch import batch_html
from tests.ui.test_search_results_ui import _dc_candidate

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390), ("tron", 1280)])
@pytest.mark.parametrize("owned", [False, True])
def test_rejected_dc_confirmation_cancel_retry_and_queue(
    authed_page, seeded_server, theme, width, owned
):
    candidate = _dc_candidate(1, "New Thunderbolts 011.cbz")
    reason = candidate.validation.rejection_reason
    assert reason
    release = dc_release(
        candidate,
        issue={
            "id": 1,
            "series_id": 1,
            "issue_number": 1,
            "has_library_file": owned,
            "replacement_identity": "f" * 64 if owned else None,
        },
        token="t" * 40,
        rejected=True,
    )
    results = {"kind": "results", "html": batch_html(release, dc=True)}
    page = authed_page
    page.set_viewport_size({"width": width, "height": 800})
    page.add_init_script(f"localStorage.setItem('pullbox-theme', '{theme}');")
    page.route(
        "**/htmx/issues/1/search-results*",
        lambda route: route.fulfill(content_type="text/html", body=batch_html()),
    )
    page.route(
        "**/htmx/issues/1/dc-search-status*", lambda route: route.fulfill(json={"available": True})
    )
    page.route(
        "**/htmx/issues/1/dc-search-results*",
        lambda route: route.fulfill(
            content_type="text/event-stream", body="data: " + json.dumps(results) + "\n\n"
        ),
    )
    grabs = []

    def queue(route):
        grabs.append(route.request.post_data_json)
        if len(grabs) == 1:
            route.fulfill(status=409, json={"detail": "The selected AirDC++ client is not ready."})
        else:
            route.fulfill(status=201, json={"status": "sent"})

    page.route("**/api/v1/issues/1/dc-grab", queue)
    page.goto(f"{seeded_server}/issues/1?replacement=search")
    search = page.get_by_test_id("issue-search-page")
    search.get_by_role("tab", name="Rejected").click()
    trigger = search.get_by_test_id("issue-search-dc-rejected-row").get_by_role(
        "button", name="Review", exact=True
    )
    expect(trigger).to_be_visible()
    assert_no_axe_violations(
        page, name=f"airdc-results-{theme}-{owned}", include=[".issue-results"]
    )
    trigger.click()
    confirm = page.get_by_role(
        "dialog", name="Download replacement?" if owned else "Grab rejected result?", exact=True
    )
    if owned:
        expect(confirm).to_contain_text("stays in place until replacement succeeds")
    expect(
        confirm.get_by_text("File safety and metadata checks still apply", exact=False)
    ).to_be_visible()
    expect(confirm).to_contain_text(reason)
    assert grabs == []
    expect(confirm.locator(":scope > div")).to_have_css("opacity", "1")
    expect(confirm.locator(".bg-pb-card")).to_have_css("opacity", "1")
    assert_no_axe_violations(
        page, name=f"airdc-grab-{theme}-{owned}", include=["#pb-confirm-dialog"]
    )
    confirm.get_by_role("button", name="Cancel", exact=True).click()
    expect(search).to_be_visible()
    expect(trigger).to_be_enabled()
    assert grabs == []

    for attempt in range(2):
        trigger.click()
        confirm.get_by_role(
            "button", name="Replace copy" if owned else "Grab anyway", exact=True
        ).click()
        if attempt == 0:
            expect(
                page.get_by_text("The selected AirDC++ client is not ready.", exact=True)
            ).to_be_visible()
            expect(trigger).to_be_enabled()
            assert len(grabs) == 1

    queued = search.get_by_role("button", name="Queued", exact=True)
    expect(queued).to_be_disabled()
    expected = {"dc_route_token": "t" * 40, "override_rejection": True}
    if owned:
        expected["replace_existing_file"] = True
    assert grabs == [expected, expected]
    assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
