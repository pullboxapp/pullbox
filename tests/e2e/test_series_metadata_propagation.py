"""Selected-field propagation uses the shared scrollable modal and progress contracts."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.e2e.accessibility import assert_no_axe_violations

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("remember", [True, False])
def test_size_approval_is_explicit_and_scoped_to_one_comic(authed_page, live_server, remember):
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 820})
    job_id = "a" * 32
    requests = []
    state = {
        "job": {"id": job_id, "state": "FAILED", "percent": 100},
        "mode": "sync",
        "counts": {"attention": 2},
        "page": 1,
        "pages": 1,
        "targets": [
            {
                "issue_id": 1,
                "label": "Issue 1",
                "outcome": "attention",
                "file_name": "Omnibus.cbz",
                "reason": "The expanded comic exceeds the archive size limit.",
                "size_review": {"expanded_bytes": 2608770303, "limit_bytes": 2097152000},
            },
            {
                "issue_id": 2,
                "label": "Issue 2",
                "outcome": "attention",
                "reason": "Review Summary.",
            },
        ],
    }
    base = "**/api/v1/series/1/metadata-propagation/"
    page.route(base + "job*", lambda route: route.fulfill(json=state))

    def approve(route):
        requests.append(route.request.post_data_json)
        state["targets"][0] = {"issue_id": 1, "label": "Issue 1", "outcome": "written"}
        state["counts"] = {"attention": 1, "written": 1}
        route.fulfill(status=202, json={"job_id": "b" * 32})

    page.route(base + ("allow-size-for-file" if remember else "allow-size-once"), approve)
    page.goto(live_server + "/series/1")
    page.get_by_role("button", name="Review comic files").click()
    dialog = page.get_by_role("dialog", name="Update series comic metadata")
    button = dialog.get_by_role("button", name="Allow once and sync", exact=True)
    expect(button).to_have_count(1)
    persistent = dialog.get_by_role("button", name="Allow for this file and sync", exact=True)
    expect(persistent).to_have_count(1)
    expect(dialog.get_by_text("2,608,770,303 bytes", exact=False)).to_be_visible()
    expect(dialog.get_by_text("2,097,152,000 bytes", exact=False)).to_be_visible()
    assert not requests
    (persistent if remember else button).click()
    expect(dialog.get_by_text("Updated", exact=True)).to_be_visible()
    expect(dialog.get_by_text("Review Summary.")).to_be_visible()
    expect(button).to_have_count(0)
    expect(persistent).to_have_count(0)
    expected = {"job_id": job_id, "issue_id": 1}
    if remember:
        expected["include_rescan"] = True
    assert requests == [expected]


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 1280), ("tron", 390)])
def test_preview_selection_progress_and_modal_bounds(authed_page, live_server, theme, width):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 800})
    state = {
        "job": {"id": "c" * 32, "state": "FAILED", "percent": 100},
        "mode": "sync",
        "counts": {"attention": 1},
        "fields": [],
        "targets": [],
    }
    writes = []
    page.route("**/api/v1/series/1/metadata-propagation/job*", lambda r: r.fulfill(json=state))

    def preview(route):
        assert route.request.post_data_json == {"fields": ["publication_titles"]}
        state.update(
            {
                "job": {"id": "a" * 32, "state": "COMPLETED", "percent": 100, "error": None},
                "mode": "preview",
                "fields": ["publication_titles"],
                "counts": {"ready": 2, "attention": 1},
                "ready_ids": [1, 2],
                "page": 1,
                "pages": 1,
                "retryable": False,
                "targets": [
                    {
                        "issue_id": i,
                        "label": f"Issue {i}",
                        "file_name": f"example-{i}.cbz",
                        "outcome": "ready",
                        "reason": "",
                        "changes": [
                            {
                                "document": "MetronInfo.xml",
                                "field": "MetronInfo/Series[1]/AlternativeNames[1]/AlternativeName[1]",
                                "before": "Old",
                                "after": "New",
                            }
                        ],
                    }
                    for i in [1, 2]
                ],
            }
        )
        state["targets"].append(
            {
                "issue_id": 3,
                "label": "Issue 3",
                "outcome": "attention",
                "file_name": "example-3.cbz",
                "reason": "This change would remove an embedded title identifier.",
                "protected_titles": {
                    "entries": [{"name": "Port <i>Nord</i>", "language": "fr"}],
                    "not_shown": 0,
                },
            }
        )
        route.fulfill(status=202, json={"job_id": "a" * 32, "state": "QUEUED"})

    def write(route):
        writes.append(route.request.post_data_json)
        state.update(
            {
                "mode": "write",
                "job": {"id": "b" * 32, "state": "RUNNING", "percent": 42, "error": None},
                "ready_ids": [],
                "targets": [],
                "counts": {"running": 1},
            }
        )
        route.fulfill(status=202, json={"job_id": "b" * 32, "state": "RUNNING"})

    page.route("**/api/v1/series/1/metadata-propagation/preview", preview)
    page.route("**/api/v1/series/1/metadata-propagation/write", write)
    page.goto(live_server + "/series/1")
    page.evaluate("theme => applyTheme(theme)", theme)
    page.get_by_role("button", name="Review comic files", exact=True).click()
    dialog = page.get_by_role("dialog", name="Update series comic metadata")
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role("checkbox", name="Total volumes", exact=True)).not_to_be_checked()
    expect(dialog.get_by_role("button", name="Preview comic files")).to_be_disabled()
    titles = dialog.get_by_role("checkbox", name="Alternate publication titles", exact=True)
    expect(titles).not_to_be_checked()
    titles.check()
    dialog.get_by_role("button", name="Preview comic files").click()
    expect(dialog.get_by_role("status").filter(has_text="2 ready")).to_be_visible()
    blocked = dialog.get_by_role("article").filter(has_text="Issue 3")
    protected = blocked.get_by_role("list", name="Titles to keep")
    expect(protected.get_by_text("Port <i>Nord</i> (fr)", exact=True)).to_be_visible()
    expect(protected.locator("i")).to_have_count(0)
    expect(blocked.get_by_role("checkbox", name="Update Issue 3")).not_to_be_visible()
    summary = blocked.get_by_text("Protected titles and languages", exact=True)
    summary.focus()
    page.keyboard.press("Enter")
    expect(protected).not_to_be_visible()
    page.keyboard.press("Enter")
    expect(protected).to_be_visible()
    expect(blocked.get_by_text("In Edit metadata, keep these entries", exact=False)).to_be_visible()
    assert_no_axe_violations(
        page,
        name=f"protected-titles-{theme}",
        include=["[data-testid='series-propagation-dialog']"],
    )
    dialog.get_by_role("checkbox", name="Update Issue 2").uncheck()
    dialog.get_by_role("button", name="Update 1 selected file", exact=True).click()
    expect(dialog.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "42")
    assert writes == [{"job_id": "a" * 32, "issue_ids": [1]}]
    assert page.evaluate("""() => { const d=document.querySelector('[data-testid="series-propagation-dialog"]');
      const r=d.getBoundingClientRect(); return r.top >= 0 && r.bottom <= innerHeight && r.left >= 0 && r.right <= innerWidth; }""")
    Path("test-results").mkdir(exist_ok=True)
    page.screenshot(path=f"test-results/series-propagation-{theme}-{width}.png")
    assert_no_axe_violations(
        page, name=f"propagation-{theme}", include=["[data-testid='series-propagation-dialog']"]
    )
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(page.get_by_role("button", name="Edit metadata", exact=True)).to_be_focused()


def test_protected_title_opens_series_editor_without_writing_or_reusing_preview(
    authed_page, live_server
):
    page = authed_page
    state = {
        "job": {"id": "a" * 32, "state": "COMPLETED", "percent": 100},
        "mode": "preview",
        "fields": ["publication_titles"],
        "counts": {"ready": 1, "attention": 1},
        "ready_ids": [1],
        "targets": [
            {
                "issue_id": 3,
                "label": "Issue 3",
                "outcome": "attention",
                "protected_titles": {
                    "entries": [{"name": "Nord", "language": "fr"}],
                    "not_shown": 0,
                },
            }
        ],
    }
    page.route("**/api/v1/series/1/metadata-propagation/job*", lambda r: r.fulfill(json=state))
    writes = []
    page.on(
        "request",
        lambda r: writes.append(r.url) if r.method == "POST" and r.url.endswith("/write") else None,
    )
    page.goto(live_server + "/series/1")
    opener = page.get_by_role("button", name="Review comic files", exact=True)
    opener.click()
    dialog = page.get_by_role("dialog", name="Update series comic metadata")
    blocked = dialog.get_by_role("article").filter(has_text="Issue 3")
    blocked.get_by_role("button", name="Edit series metadata", exact=True).click(timeout=3500)
    editor = page.get_by_role("dialog", name="Edit series metadata", exact=True)
    expect(dialog).not_to_be_visible()
    expect(editor).to_be_visible()
    expect(
        page.locator("#pb-confirm-dialog").get_by_role("button", name="Confirm")
    ).not_to_be_visible()
    editor.get_by_role("button", name="Alternate publication titles", exact=True).click()
    expect(editor.get_by_role("table", name="Alternate publication titles")).to_be_visible()
    editor.get_by_role("button", name="Close", exact=True).click()
    expect(page.get_by_role("button", name="Edit metadata", exact=True)).to_be_focused()
    opener.click()
    expect(dialog.get_by_role("button", name="Preview comic files")).to_be_enabled()
    expect(dialog.get_by_role("button", name="Update 1 selected file")).not_to_be_visible()
    assert not writes


def test_series_refresh_surfaces_only_unresolved_comic_work(authed_page, seeded_server):
    page = authed_page
    state = {
        "job": {"id": "a" * 32, "state": "RUNNING", "percent": 50},
        "mode": "sync",
        "fields": ["title"],
        "counts": {"current": 1},
        "targets": [],
    }
    page.route(
        "**/api/v1/series/1/metadata-propagation/job*", lambda route: route.fulfill(json=state)
    )
    page.route(
        "**/api/v1/series/1/refresh",
        lambda route: route.fulfill(json={"id": 1}, headers={"X-Pullbox-Series-Json": "current"}),
    )
    with page.expect_response("**/api/v1/series/1/metadata-propagation/job*"):
        page.goto(f"{seeded_server}/series/1")
    card = page.get_by_test_id("series-metadata-links")
    expect(card.get_by_text("Checking and synchronizing comic files...")).to_be_hidden()
    review = card.get_by_role("button", name="Review comic files", exact=True)
    expect(card.locator("summary").filter(has_text="File synchronization")).to_have_count(0)
    expect(review).to_be_hidden()
    expect(card.get_by_role("button", name="Review series.json", exact=True)).to_have_count(0)
    state.update(
        {
            "job": {"id": "a" * 32, "state": "COMPLETED", "percent": 100},
            "counts": {"attention": 1},
            "targets": [
                {
                    "issue_id": 1,
                    "label": "Issue 1",
                    "outcome": "attention",
                    "reason": "Different title",
                }
            ],
        }
    )
    with page.expect_navigation():
        page.get_by_test_id("series-action-refresh").click()
    review.click()
    dialog = page.get_by_role("dialog", name="Update series comic metadata")
    expect(dialog.get_by_text("Different title")).to_be_visible()
    expect(dialog.get_by_role("button", name="Update 1 selected file")).to_be_hidden()
    dialog.get_by_role("button", name="Close", exact=True).click()
    state.update({"counts": {"current": 1}, "targets": []})
    with page.expect_navigation():
        page.get_by_test_id("series-action-refresh").click()
    expect(review).to_be_hidden()
    expect(card.get_by_text("already current", exact=False)).to_be_hidden()
    expect(card.get_by_text("already up to date", exact=False)).to_be_hidden()
