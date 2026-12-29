"""Browser coverage for source-preserving storage choices when adding an arc."""

from __future__ import annotations

import re
from urllib.parse import parse_qs

import pytest
from jinja2 import Environment, FileSystemLoader, select_autoescape
from playwright.sync_api import Page, Route, expect

from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.story_arc_file_helpers import configure_arc_file_defaults

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize(("count", "monitored"), [(12, False), (999, True)])
def test_grid_review_badge_fits_opposite_monitored_check(
    page: Page, count: int, monitored: bool
) -> None:
    template = Environment(
        loader=FileSystemLoader("src/pullbox/ui/templates"), autoescape=select_autoescape()
    ).get_template("partials/story_arc_grid_card.html")
    summary = f"{count} missing matches"
    card = template.render(
        item={
            "id": 1,
            "name": "Devil's Reign",
            "review_count": count,
            "review_summary": summary,
            "review_tone": "warning",
            "monitored": monitored,
            "completion_pct": 0,
            "search_eligible_count": 0,
        },
    )
    page.set_content(f'<main style="width:172px">{card}</main>')
    page.add_style_tag(path="src/pullbox/ui/static/css/tailwind.css")
    badge = page.get_by_test_id("story-arc-grid-review")
    expect(badge).to_have_text(str(count))
    expect(badge).to_have_attribute("data-tip", summary)
    frame = page.locator(".series-wall-cover-wrap").bounding_box()
    pill = badge.bounding_box()
    icon = badge.locator("svg").bounding_box()
    assert frame and pill and icon
    right_gap = frame["x"] + frame["width"] - pill["x"] - pill["width"]
    assert 4 <= right_gap <= 12
    assert 4 <= pill["y"] - frame["y"] <= 12
    text = badge.evaluate("""el => {
        const range = document.createRange();
        range.selectNodeContents(el.lastChild);
        return range.getBoundingClientRect().toJSON();
    }""")
    assert pill["x"] < icon["x"] < icon["x"] + icon["width"] <= text["left"]
    assert icon["y"] < (text["top"] + text["bottom"]) / 2 < icon["y"] + icon["height"]
    assert text["right"] < pill["x"] + pill["width"]
    check = page.get_by_test_id("story-arc-monitored-indicator")
    if monitored:
        mark = check.bounding_box()
        assert mark and 4 <= mark["x"] - frame["x"] <= 12
        assert abs(mark["y"] - pill["y"]) <= 1
        assert mark["x"] + mark["width"] < pill["x"]
    else:
        expect(check).to_have_count(0)


@pytest.mark.parametrize("decision", ["keep", "replace"])
@pytest.mark.parametrize("activation", ["click", "keyboard"])
def test_changed_copy_preview_button_toggles_only_its_chapter(
    authed_page: Page, seeded_server: str, decision: str, activation: str
) -> None:
    page = authed_page
    page.goto(f"{seeded_server}/story-arcs")
    template = Environment(
        loader=FileSystemLoader("src/pullbox/ui/templates"), autoescape=select_autoescape()
    ).get_template("partials/story_arc_file_sync.html")
    html = template.render(
        file_sync={
            "arc_id": 2,
            "revision": 1,
            "enabled": True,
            "total": 2,
            "completed": 0,
            "failed": 2,
            "changed_count": 2,
            "pending": 0,
            "changed_copies": [
                {"work_id": n, "series": "Civil War", "chapter": n, "number": str(n)}
                for n in (71, 115)
            ],
        }
    )
    held: list[Route] = []
    page.route("**/file-sync/*/replacement", lambda route: held.append(route))
    page.evaluate(
        """html => {
        const host = document.getElementById('content');
        host.insertAdjacentHTML('afterbegin', html);
        htmx.process(host.firstElementChild);
    }""",
        html,
    )
    first, other = page.locator("#story-arc-file-sync li").all()
    toggle = first.get_by_role("button", name="Preview replacement")
    expect(toggle).to_have_class(re.compile(r"\bbtn-ghost\b"))
    panel = first.locator("#arc-copy-review-71")
    expect(toggle).to_have_attribute("aria-controls", "arc-copy-review-71")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    with page.expect_request("**/file-sync/71/replacement"):
        toggle.press("Enter")
    hide = first.get_by_role("button", name="Hide preview")
    expect(hide).to_have_attribute("aria-expanded", "true")
    hide.press("Space")
    expect(panel).to_be_hidden()
    held[0].fulfill(content_type="text/html", body="<p>First preview</p>")
    expect(panel.get_by_text("First preview")).to_be_attached()
    expect(panel).to_be_hidden()
    with page.expect_request("**/file-sync/71/replacement"):
        toggle.click()
    expect(panel.get_by_text("First preview")).to_have_count(0)
    held[1].fulfill(content_type="text/html", body="<p>Fresh preview</p>")
    expect(panel.get_by_text("Fresh preview")).to_be_visible()
    hide.click()
    expect(panel).to_be_hidden()
    expect(other.get_by_role("button", name="Preview replacement")).to_have_attribute(
        "aria-expanded", "false"
    )
    assert [(r.request.method, r.request.url.rsplit("/", 2)[1]) for r in held] == [
        ("GET", "71"),
        ("GET", "71"),
    ]
    review = template.environment.get_template("partials/story_arc_copy_review.html").render(
        arc_id=2,
        work_id=71,
        review={
            "copy": {
                "difference": {
                    "pages": "All 22 pages are identical and in the same reading order.",
                    "details": ["MetronInfo.xml added."],
                    "consequence": "Replace only to update metadata.",
                }
            },
            "trash_root": "/trash",
            "token": "exact-preview",
            "target_path": "/arc/book.cbz",
            "source_path": "/library/book.cbz",
            "source_size": 1234,
            "target_size": 1233,
        },
    )
    # Make the gap between a visible preview and HTMX binding a form reproducible.
    page.evaluate("htmx.config.defaultSettleDelay = 2000")
    with page.expect_request("**/file-sync/71/replacement"):
        toggle.click()
    held[-1].fulfill(content_type="text/html", body=review)
    expect(panel.get_by_text("MetronInfo.xml added.")).to_be_visible()
    action = panel.get_by_role(
        "button", name="Keep current copy" if decision == "keep" else "Replace arc copy"
    )
    endpoint = f"{seeded_server}/story-arcs/2/file-sync/71/replacement"
    with page.expect_request(
        lambda request: request.is_navigation_request() or request.url == endpoint
    ) as submission:
        if activation == "keyboard":
            action.press("Enter")
        else:
            action.click()
    request = submission.value
    assert not request.is_navigation_request()
    assert request.method == "POST" and request.url == endpoint
    assert request.headers["hx-request"] == "true"
    assert request.headers["x-csrf-token"]
    assert parse_qs(request.post_data or "") == {
        "decision": [decision],
        "preview_token": ["exact-preview"],
    }
    assert panel.locator("form").evaluate("form => [form.method, form.action]") == [
        "post",
        endpoint,
    ]
    expect(action).to_be_disabled()
    held[-1].fulfill(status=204)
    expect(action).to_be_enabled()
    assert [route.request.method for route in held] == ["GET", "GET", "GET", "POST"]


@pytest.mark.parametrize("delayed_endpoint", ["library-roots", "naming/preview"])
def test_arc_file_defaults_wait_for_media_loads_and_persist_prefix(
    authed_page: Page, seeded_server: str, delayed_endpoint: str
) -> None:
    # Late media data expands cards above the arc form. Record premature
    # pointer actions deterministically instead of relying on a mid-click race.
    premature_actions: list[str] = []
    authed_page.expose_function(
        "recordPrematureArcAction", lambda value: premature_actions.append(value)
    )
    authed_page.add_init_script(
        """(() => {
        const originalFetch = window.fetch;
        window.arcMediaPending = true;
        window.fetch = async function(input, options) {
            if (String(input).endsWith('/api/v1/config/DELAYED_ENDPOINT')) {
                window.arcMediaPending = true;
                try {
                    const [response] = await Promise.all([
                        originalFetch.call(this, input, options),
                        new Promise(resolve => setTimeout(resolve, 1200)),
                    ]);
                    return response;
                } finally {
                    window.arcMediaPending = false;
                }
            }
            return originalFetch.call(this, input, options);
        };
        document.addEventListener('pointerdown', event => {
            if (window.arcMediaPending && event.target.closest('#story-arc-files')) {
                window.recordPrematureArcAction(event.target.outerHTML);
            }
        }, true);
    })()""".replace("DELAYED_ENDPOINT", delayed_endpoint)
    )
    authed_page.goto(f"{seeded_server}/settings?tab=media", wait_until="load")
    response = authed_page.request.put(
        f"{seeded_server}/api/v1/config",
        headers={"X-CSRF-Token": authed_page.evaluate("readCsrfTokenFromBody()")},
        data={
            "values": {
                "story_arc_files_enabled": "false",
                "story_arc_files_library_root_id": "",
                "story_arc_files_destination": "",
                "story_arc_files_prefix_reading_order": "false",
            }
        },
    )
    assert response.status == 200, response.text()
    authed_page.reload(wait_until="load")
    configure_arc_file_defaults(authed_page, seeded_server, prefix=True)
    configure_arc_file_defaults(authed_page, seeded_server, prefix=False)
    assert premature_actions == []
    assert not authed_page.evaluate("window.arcMediaPending")


@pytest.mark.parametrize("prefix", [False, True])
def test_new_arc_copy_policy_keeps_original_names_with_optional_prefix(
    authed_page: Page, seeded_server: str, prefix: bool
) -> None:
    page = authed_page
    page_errors: list[str] = []
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    configure_arc_file_defaults(page, seeded_server, prefix=prefix)
    assert_no_axe_violations(
        page,
        name=f"story-arc-file-defaults-{prefix}",
        include=["[data-testid='settings-story-arc-files']"],
    )
    page.goto(f"{seeded_server}/story-arcs/add", wait_until="domcontentloaded")
    page.get_by_text("Create Story Arc", exact=True).click()
    form = page.get_by_test_id("story-arcs-create-form")
    form.get_by_label("Name", exact=True).fill(f"Copy policy browser test {prefix}")
    expect(form.get_by_label("Separate folder")).to_have_count(0)
    expect(form.get_by_test_id("story-arc-create-storage")).to_contain_text(
        "Copy issues into arc folders"
    )
    expect(form.get_by_test_id("story-arc-create-storage")).to_contain_text(
        "The Court of Owls/01 - Batman 001.cbz" if prefix else "The Court of Owls/Batman 001.cbz"
    )
    assert_no_axe_violations(
        page,
        name=f"story-arc-create-copy-{prefix}",
        include=["[data-testid='story-arcs-create-form']"],
    )
    form.get_by_role("button", name="Create empty Story Arc").click()
    expect(page.get_by_text("Story arc created. Add issues when you are ready.")).to_be_visible()
    expect(page).to_have_url(re.compile(r"/story-arcs/\d+$"))
    expect(page.get_by_test_id("story-arc-detail-page")).to_be_visible()
    expect(page.get_by_test_id("story-arc-placement-policy-form")).to_have_count(0)
    expect(page.get_by_test_id("story-arc-arc-files-summary")).to_contain_text(
        "Copied to arc folder"
    )
    assert page_errors == []
