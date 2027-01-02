"""Exercise the production acquisition buttons in an isolated result set."""

import pytest
from playwright.sync_api import Page, expect

from pullbox.ui.routes import templates

pytestmark = pytest.mark.e2e


@pytest.fixture
def actions_page(authed_page: Page, seeded_server: str) -> Page:
    from pullbox.ui.issue_search_actions import release_action

    issue = {"id": 45, "series_id": 3, "issue_number": 12, "series_title": "Night Signal"}
    item = {
        "title": "Night Signal 012.cbz",
        "indexer_name": "Relay",
        "download_url": "https://example.invalid/a",
        "indexer_id": 71,
        "coverage": ["12"],
    }
    actions = [
        release_action(item, issue=issue, search_log_id=69),
        release_action(
            {**item, "source_kind": "direct", "direct_attempt_id": 52, "coverage": ["11", "12"]},
            issue=issue,
        ),
        release_action({**item, "source_kind": "dc"}, issue=issue, dc_token="opaque"),
        release_action({**item, "coverage": [str(n) for n in range(1, 121)]}, issue=issue),
    ]
    markup = templates.env.from_string("""
        {% from "components/issue_search_actions.html" import release_button, block_button, acquisition_status %}
        <section class="issue-workspace" id="releases">
          {{ acquisition_status() }}
          {% for action in actions %}
          <div data-row-key="row-{{ loop.index }}">{{ release_button(action) }}</div>
          {% endfor %}
          <aside data-release-inspector data-row-key="row-1">
            {{ release_button(actions[0]) }}{{ block_button(actions[0]) }}
          </aside>
        </section>
    """).render(actions=actions)
    page = authed_page
    page.goto(seeded_server + "/library")
    page.locator("#content").evaluate(
        """async (node, html) => {
            const {mountIssueSearchActions} = await import('/static/js/issue-search-actions.js');
            node.innerHTML = html;
            const root = node.querySelector('#releases');
            mountIssueSearchActions(root);
            root.addEventListener('issue-search:blocked', e => window.blocked = e.detail);
        }""",
        markup,
    )
    return page


def test_pending_and_unknown_outcomes_hold_competing_actions(actions_page: Page) -> None:
    page = actions_page
    requests = []
    page.route("**/api/v1/issues/45/grab", lambda route: requests.append(route))
    actions = page.locator("[data-release-action]")
    initial_width = actions.first.bounding_box()["width"]
    actions.first.focus()
    with page.expect_request("**/api/v1/issues/45/grab"):
        actions.first.press("Enter")
    expect(actions.first).to_have_attribute("aria-busy", "true")
    expect(actions.first).to_have_attribute("aria-disabled", "true")
    expect(actions.first).to_be_focused()
    actions.first.press("Enter")
    expect(actions.first.locator("[data-grab-spinner]")).to_be_visible()
    assert actions.first.bounding_box()["width"] == initial_width
    expect(actions.nth(1)).to_be_disabled()
    expect(actions.last).to_be_disabled()
    page.locator("#releases").evaluate("""root => {
        const clone = root.querySelector('[data-row-key]').cloneNode(true);
        clone.querySelector('button').disabled = false;
        root.append(clone);
        root.dispatchEvent(new Event('issue-search:accepted'));
    }""")
    expect(actions.last).to_be_disabled()
    expect(actions.last.locator("[data-grab-spinner]")).to_be_hidden()
    expect(actions.last).not_to_have_attribute("aria-busy", "true")
    assert requests[0].request.headers["x-pullbox-expected-file"] == "missing"
    assert requests[0].request.post_data_json["search_log_id"] == 69
    assert requests[0].request.post_data_json["indexer_id"] == 71
    requests[0].abort()
    check = page.get_by_role("button", name="Check status", exact=True)
    expect(check).to_be_visible()
    expect(check).to_be_focused()
    expect(actions.first).to_be_disabled()
    queue = []
    page.route("**/api/v1/downloads/queue", lambda route: route.fulfill(json=queue))
    check.click()
    again = page.get_by_role("button", name="Check again", exact=True)
    expect(again).to_be_visible()
    expect(actions.first).to_be_disabled()
    queue.append({"id": 200, "issue_id": 45, "state": "sent", "title": "Night Signal 012.cbz"})
    again.click()
    expect(page.locator("[data-acquisition-message]")).to_have_text("Download queued")
    expect(page.locator("[data-acquisition-status] a")).to_have_attribute("href", "/downloads")
    expect(actions.nth(1)).to_be_disabled()
    assert len(requests) == 1


def test_dc_uncertain_delivery_must_be_confirmed_for_the_same_download(actions_page: Page) -> None:
    page = actions_page
    page.route(
        "**/api/v1/issues/45/dc-grab",
        lambda route: route.fulfill(
            status=201, json={"status": "retry_pending", "download_id": 200}
        ),
    )
    job = {"issue_id": 45, "title": "Night Signal 012.cbz"}
    queue = [{**job, "id": 150, "state": "sent"}, {**job, "id": 200, "state": "retry_pending"}]
    page.route("**/api/v1/downloads/queue", lambda route: route.fulfill(json=queue))
    page.locator('[data-row-key="row-3"] button').click()
    check = page.get_by_role("button", name="Check status", exact=True)
    expect(check).to_be_visible(timeout=1500)
    check.click()
    again = page.get_by_role("button", name="Check again", exact=True)
    expect(again).to_be_visible()
    expect(page.locator("[data-release-action]").first).to_be_disabled()
    queue[1]["state"] = "sent"
    again.click()
    expect(page.locator("[data-acquisition-message]")).to_have_text("Download queued")


def test_undecodable_gateway_failure_is_uncertain(actions_page: Page) -> None:
    page = actions_page
    page.route(
        "**/api/v1/issues/45/grab", lambda route: route.fulfill(status=502, body="Bad gateway")
    )
    page.locator("[data-release-action]").first.click()
    expect(page.locator("[data-check-grab]")).to_be_visible(timeout=1500)
    expect(page.locator("[data-release-action]").last).to_be_disabled()


def test_changed_library_copy_requires_a_fresh_search(actions_page: Page) -> None:
    page = actions_page
    detail = "The library copy changed. Search again before downloading."
    page.route(
        "**/api/v1/issues/45/grab", lambda route: route.fulfill(status=409, json={"detail": detail})
    )
    page.locator("[data-release-action]").first.click()
    expect(page.locator("[data-acquisition-message]")).to_have_text(detail)
    expect(page.locator("[data-release-action]").last).to_be_disabled(timeout=1500)
    expect(page.locator("[data-check-grab]")).to_be_hidden()


def test_concurrent_grab_keeps_the_issue_locked(actions_page: Page) -> None:
    page = actions_page
    detail = (
        "This issue already has a download in progress. "
        "Review it in Downloads before grabbing another result."
    )
    page.route(
        "**/api/v1/issues/45/dc-grab",
        lambda route: route.fulfill(status=409, json={"detail": detail}),
    )
    page.locator('[data-row-key="row-3"] button').click()
    expect(page.locator("[data-acquisition-message]")).to_contain_text(detail)
    expect(page.locator("[data-release-action]").first).to_be_disabled(timeout=1500)
    expect(page.locator("[data-acquisition-status] a")).to_be_visible()


def test_large_pack_can_be_reviewed_on_a_phone(actions_page: Page) -> None:
    page = actions_page
    # Start from the list. On phones the open inspector covers all result rows.
    page.locator("[data-release-inspector]").evaluate("drawer => drawer.hidden = true")
    page.set_viewport_size({"width": 320, "height": 480})
    page.locator('[data-row-key="row-4"] button').click(timeout=4000)
    dialog = page.get_by_role("dialog", name="Grab pack?")
    title = dialog.get_by_role("heading", name="Grab pack?")
    title.scroll_into_view_if_needed(timeout=4000)
    expect(title).to_be_in_viewport(timeout=1500)
    dialog.get_by_role("button", name="Cancel").click(timeout=4000)
    expect(page.locator("[data-release-action]").first).to_be_enabled()


def test_pack_review_cancel_and_confirmed_retry(actions_page: Page) -> None:
    page = actions_page
    requests = []

    def submit(route):
        requests.append(route.request.post_data_json)
        if len(requests) == 1:
            route.fulfill(status=409, json={"detail": "No eligible route."})
        else:
            route.fulfill(status=201, json={"status": "queued"})

    page.route("**/api/v1/issues/45/direct-grab", submit)
    pack = page.locator('[data-row-key="row-2"] button')
    pack.click()
    dialog = page.get_by_role("dialog", name="Grab pack?")
    expect(dialog).to_contain_text("#11, #12")
    expect(dialog).to_contain_text("Relay")
    dialog.get_by_role("button", name="Cancel").click()
    expect(pack).to_be_enabled()
    expect(pack).to_be_focused()
    assert not requests
    pack.click()
    dialog.get_by_role("button", name="Grab pack").click()
    expect(page.locator("[data-acquisition-message]")).to_have_text("No eligible route.")
    expect(pack).to_be_enabled()
    pack.click()
    dialog.get_by_role("button", name="Grab pack").click()
    expect(pack).to_have_text("Queued")
    expect(pack).to_be_disabled()
    assert requests == [{"direct_attempt_id": 52}] * 2


def test_block_from_inspector_preserves_row_identity(actions_page: Page) -> None:
    page = actions_page
    requests = []
    page.route(
        "**/api/v1/blocklist",
        lambda route: (requests.append(route.request.post_data_json), route.fulfill(json={})),
    )
    page.get_by_role("button", name="Block", exact=True).click()
    dialog = page.get_by_role("dialog", name="Block release?")
    dialog.get_by_role("button", name="Block").click()
    page.wait_for_function("window.blocked?.key === 'row-1'", timeout=1500)
    assert requests == [{"series_id": 3, "issue_id": 45, "release_title": "Night Signal 012.cbz"}]
