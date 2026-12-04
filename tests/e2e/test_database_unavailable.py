"""An offline library must not turn a failed in-page action into a new navigation."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e


def test_offline_content_action_stays_on_page_without_retry(authed_page, seeded_server):
    url = f"{seeded_server}/series"
    authed_page.goto(url)
    methods = []
    message = "Pullbox cannot reach the library database. Check the status of your last action."

    def unavailable(route):
        methods.append(route.request.method)
        route.fulfill(
            status=503, json={"error": {"code": "DATABASE_UNAVAILABLE", "message": message}}
        )

    authed_page.route("**/probe-offline-action", unavailable)
    authed_page.evaluate(
        """() => { htmx.ajax("POST", "/probe-offline-action", {target:"#content"}); }"""
    )
    toast = authed_page.locator('#toast-container [data-toast-id="database-unavailable"]')
    expect(toast).to_contain_text(message)
    expect(authed_page).to_have_url(url)
    assert methods == ["POST"]


def test_busy_import_skip_keeps_row_and_shows_retry_message(authed_page, seeded_server):
    authed_page.goto(f"{seeded_server}/series")
    message = "Couldn't skip this file. The library is busy. Try again."
    url = "/import/1/files/1/safety/skip"
    methods = []

    def busy(route):
        methods.append(route.request.method)
        route.fulfill(
            status=503, json={"error": {"code": "IMPORT_REVIEW_SKIP_BUSY", "message": message}}
        )

    authed_page.route("**" + url, busy)
    authed_page.evaluate(
        """url => {
        const row = document.createElement("div");
        row.id = "review-row";
        row.innerHTML = '<button hx-target="#review-row" hx-swap="outerHTML">Skip</button>';
        row.firstChild.setAttribute("hx-post", url);
        document.querySelector("#content").appendChild(row);
        htmx.process(row);
    }""",
        url,
    )
    skip = authed_page.get_by_role("button", name="Skip", exact=True)
    skip.click()
    expect(authed_page.locator("#toast-container")).to_contain_text(message, timeout=3000)
    expect(skip).to_be_enabled()
    assert methods == ["POST"]
