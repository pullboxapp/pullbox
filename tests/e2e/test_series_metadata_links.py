"""Series provider links preserve drafts and use the shared modal/dropdown contracts."""

import pytest
from playwright.sync_api import expect

from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.pages.issue_detail import IssueDetailPage
from tests.e2e.pages.provider_link import (
    assert_metadata_card_layout,
    check_provider_picker,
    click_with_spinner,
)
from tests.e2e.pages.series_detail import SeriesDetailPage

pytestmark = pytest.mark.e2e


def test_unlink_series_shows_scope_before_confirmation(authed_page, seeded_server):
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 750})
    endpoint = "**/api/v1/series/1/metadata-links"
    identity = {"namespace": "locg", "external_id": "42"}
    data = {
        "current": {"title": "Test series"},
        "identities": [{**identity, "state": "verified"}],
        "sources": [],
    }
    review = {
        "removed": [identity],
        "cleared": ["description"],
        "preserved": ["title"],
        "issues": [
            {
                "issue_id": 1,
                "number": "21",
                "file_name": "sample.cbz",
                "documents": ["MetronInfo.xml"],
                "removed": [{"namespace": "locg", "external_id": "74"}],
                "preserved": [],
                "replaced": [],
                "replacements": [],
                "stories": 0,
                "cleared": ["credits"],
            }
        ],
        "sidecars": ["/comics/Test/series.json"],
        "review_key": "a" * 64,
    }
    sent = []

    def confirm(route):
        sent.append(route.request.post_data_json)
        data["identities"] = []
        route.fulfill(json=review)

    page.route(endpoint, lambda route: route.fulfill(json=data))
    page.route(endpoint + "/unlink/preview", lambda route: route.fulfill(json=review))
    page.route(endpoint + "/unlink/confirm", confirm)
    SeriesDetailPage(page, seeded_server).goto(1)
    button = page.get_by_role("button", name="Unlink LOCG 42")
    dialog = page.get_by_role("dialog", name="Unlink series provider")
    click_with_spinner(
        dialog, button, endpoint + "/unlink/preview", "Checking linked metadata and files"
    )
    for detail in (
        "Test series",
        "Link provider",
        "/comics/Test/series.json",
        "#21",
        "LOCG 74",
        "sample.cbz",
        "Creator credits",
    ):
        expect(dialog).to_contain_text(detail)
    page.keyboard.press("Escape")
    expect(button).to_be_focused()
    assert sent == []
    button.click()
    click_with_spinner(
        dialog,
        dialog.get_by_role("button", name="Unlink provider", exact=True),
        endpoint + "/unlink/confirm",
        "Unlinking provider",
    )
    expect(page.get_by_text("No verified provider links yet.", exact=True)).to_be_visible()
    assert sent == [{**identity, "review_key": review["review_key"]}]


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390)])
def test_empty_provider_search_is_not_an_outage_and_can_be_retried(
    authed_page, seeded_server, theme, width
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 1000})
    title = "Batman: The Dark Knight: Golden Dawn"
    page.route(
        "**/api/v1/series/1/metadata-links",
        lambda route: route.fulfill(
            json={
                "current": {"title": title},
                "identities": [],
                "sources": [{"source": "metron_api", "label": "Metron"}],
            }
        ),
    )
    searches = []
    candidate = {
        "source": "metron_api",
        "identity_namespace": "metron",
        "external_id": "123",
        "title": "Batman: The Dark Knight",
        "year_start": 2012,
        "publisher": "DC",
        "issue_count": 1,
    }

    def search(route):
        searches.append(route.request.post_data_json)
        matched = len(searches) == 2
        route.fulfill(
            json={
                "results": [candidate] if matched else [],
                "sources": [
                    {
                        "source": "metron_api",
                        "status": "ok" if matched else "empty",
                        "total": 1 if matched else 0,
                        "next_offset": None,
                    }
                ],
            }
        )

    page.route("**/api/v1/metadata/search", search)
    SeriesDetailPage(page, seeded_server).goto(1)
    page.evaluate("theme => applyTheme(theme)", theme)
    page.get_by_role("button", name="Link provider", exact=True).click()
    dialog = page.get_by_role("dialog", name="Link metadata provider", exact=True)
    query = dialog.get_by_label("Series title", exact=True)
    expect(query).to_have_value(title)
    check_provider_picker(dialog, "Series title")
    button = dialog.get_by_role("button", name="Search provider", exact=True)
    button.click()
    empty = dialog.get_by_text("No matches found. Try a shorter title or another provider.")
    expect(empty).to_be_visible()
    expect(dialog.get_by_role("alert")).to_be_hidden()
    expect(button).to_be_enabled()
    expect(query).to_have_value(title)
    assert_no_axe_violations(
        page,
        name=f"series-provider-empty-{theme}-{width}",
        include=['[aria-labelledby="series-link-title"]'],
    )
    assert len(searches) == 1
    query.fill("Golden Dawn")
    query.press("Enter")
    expect(dialog.get_by_role("button", name="Review Batman: The Dark Knight")).to_be_visible()
    expect(empty).to_be_hidden()
    expect(dialog.get_by_role("alert")).to_be_hidden()
    assert searches[1]["query"] == "Golden Dawn"
    # A subsequent empty response clears the previous candidates without closing the dialog.
    button.click()
    expect(empty).to_be_visible()
    expect(dialog.get_by_role("button", name="Review Batman: The Dark Knight")).to_be_hidden()
    expect(dialog.get_by_role("alert")).to_be_hidden()
    expect(dialog.get_by_role("button", name="Link this series")).to_be_hidden()
    assert len(searches) == 3


@pytest.mark.parametrize("status", ["unavailable", "authentication_failed", "rate_limited"])
def test_provider_search_failures_are_not_shown_as_no_matches(authed_page, seeded_server, status):
    page = authed_page
    page.route(
        "**/api/v1/series/1/metadata-links",
        lambda route: route.fulfill(
            json={
                "current": {"title": "Batman"},
                "identities": [],
                "sources": [{"source": "metron_api", "label": "Metron"}],
            }
        ),
    )
    page.route(
        "**/api/v1/metadata/search",
        lambda route: route.fulfill(
            json={"results": [], "sources": [{"source": "metron_api", "status": status}]}
        ),
    )
    SeriesDetailPage(page, seeded_server).goto(1)
    page.get_by_role("button", name="Link provider", exact=True).click()
    dialog = page.get_by_role("dialog", name="Link metadata provider", exact=True)
    button = dialog.get_by_role("button", name="Search provider", exact=True)
    button.click()
    expect(dialog.get_by_role("alert")).to_be_visible()
    expect(dialog.get_by_text("No matches found.", exact=False)).to_be_hidden()
    expect(button).to_be_enabled()


@pytest.mark.parametrize("theme,width,from_issue", [("light", 1280, True), ("dark", 390, False)])
def test_provider_review_search_pagination_and_confirmation(
    authed_page, seeded_server, theme, width, from_issue
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 1000})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    current = {
        "title": "GCD library series",
        "year_start": 1986,
        "publisher": "DC",
        "issue_count": 126,
    }
    data = {
        "current": current,
        "identities": [
            {
                "namespace": "gcd",
                "external_id": "2999",
                "state": "verified",
                "page_url": "https://www.comics.org/series/2999/",
            }
        ],
        "sources": [{"source": "metron_api", "label": "Metron"}],
    }
    page.route("**/api/v1/series/1/metadata-links", lambda route: route.fulfill(json=data))
    profiles = [
        {
            **current,
            "source": "metron_api",
            "identity_namespace": "metron",
            "external_id": str(i),
            "title": f"Provider series {i}" if i <= 20 else f"The Collection {i}",
            "year_start": 1986 if i != 11 else 2026,
        }
        for i in range(1, 31)
    ]
    requests = []

    def search(route):
        query = route.request.post_data_json
        requests.append(query)
        offset = query["offsets"]["metron_api"]
        limit = query["limit_per_source"]
        route.fulfill(
            json={
                "results": profiles[::-1][offset : offset + limit],
                "sources": [
                    {
                        "source": "metron_api",
                        "status": "ok",
                        "next_offset": offset + limit if offset + limit < len(profiles) else None,
                    }
                ],
            }
        )

    page.route("**/api/v1/metadata/search", search)
    preview = {
        "current": current,
        "candidate": profiles[10],
        "additional_links": [
            {"namespace": "comicvine", "entity_kind": "series", "external_id": "500"}
        ],
        "source_revision": 1,
        "review": {
            "event_id": 1,
            "fingerprint": "a" * 64,
            "review_revision": 1,
            "owner_local_id": None,
            "current_external_id": None,
            "external_id": "11",
        },
    }
    page.route(
        "**/api/v1/series/1/metadata-links/preview", lambda route: route.fulfill(json=preview)
    )
    attempts = []

    def confirm(route):
        attempts.append(route.request.post_data_json)
        if len(attempts) == 1:
            route.fulfill(status=409, json={"detail": "Source settings changed. Preview again."})
        else:
            data["identities"].append(
                {"namespace": "metron", "external_id": "11", "state": "verified"}
            )
            route.fulfill(
                json={
                    "event_id": 2,
                    "replayed": False,
                    "filled_fields": 0 if from_issue else 3,
                    "issue_links": {
                        "linked": 0 if from_issue else 2,
                        "unmatched": 0 if from_issue else 1,
                        "examples": [] if from_issue else ["13A"],
                        "unavailable": from_issue,
                    },
                }
            )

    page.route("**/api/v1/series/1/metadata-links/confirm", confirm)
    if from_issue:
        issue = IssueDetailPage(page, seeded_server)
        issue.goto(1)
        issue.open_back_link()
    else:
        SeriesDetailPage(page, seeded_server).goto(1)
    page.evaluate("theme => applyTheme(theme)", theme)
    card = page.get_by_test_id("series-metadata-links")
    expect(card).to_contain_text("GCD 2999")
    provider = card.get_by_role("link", name="GCD 2999", exact=True)
    expect(provider).to_have_attribute("href", "https://www.comics.org/series/2999/")
    expect(provider).to_have_attribute("target", "_blank")
    expect(provider).to_have_attribute("rel", "noopener noreferrer")
    expect(card.get_by_role("heading", name="Metadata Sources", exact=True)).to_be_visible()
    expect(card.locator("[data-provider-row] .pill-success")).to_have_text("Linked")
    assert_metadata_card_layout(card, narrow=width < 600)
    card.evaluate("node => { node.keepThisCard = true; }")
    button = card.get_by_role("button", name="Link provider", exact=True)
    button.press("Enter")
    dialog = page.get_by_role("dialog", name="Link metadata provider", exact=True)
    expect(dialog.get_by_label("Series title", exact=True)).to_be_focused()
    expect(dialog.locator('[data-dropdown-select-contract="v1"]')).to_be_visible()
    click_with_spinner(
        dialog,
        dialog.get_by_role("button", name="Search provider", exact=True),
        "**/api/v1/metadata/search",
        "Searching for series",
    )
    expect(
        dialog.get_by_role("button", name="Review Provider series 1", exact=True)
    ).to_be_visible()
    expect(dialog.get_by_role("alert")).to_be_hidden()
    entries = dialog.locator("article")
    expect(entries).to_have_count(20)
    expect(entries.first).to_contain_text("The Collection 21")
    expect(entries.last).to_contain_text("Provider series 10")
    year = dialog.get_by_test_id("result-year-filter").locator("button").first
    year.click()
    page.get_by_role("option", name="2026", exact=True).click()
    expect(entries).to_have_count(1)
    expect(entries.first).to_contain_text("Provider series 11")
    year.click()
    page.get_by_role("option", name="All years", exact=True).click()
    dialog.get_by_role("button", name="Next", exact=True).press("Enter")
    assert len(requests) == 1
    expect(
        dialog.get_by_role("button", name="Review Provider series 11", exact=True)
    ).to_be_visible()
    dialog.get_by_role("button", name="Review Provider series 11", exact=True).click()
    expect(dialog.get_by_role("heading", name="Confirm this is the same series")).to_be_focused()
    expect(dialog.get_by_role("alert")).to_be_hidden()
    expect(dialog).to_contain_text("Pullbox links only confirmed matches.")
    expect(dialog).to_contain_text(
        "Missing covers and issue details are checked in the background."
    )
    expect(dialog).to_contain_text("ComicVine series 500")
    assert_no_axe_violations(
        page,
        name=f"series-provider-link-{theme}-{width}",
        include=['[aria-labelledby="series-link-title"]'],
    )
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth + 1")
    click_with_spinner(
        dialog,
        dialog.get_by_role("button", name="Link this series", exact=True),
        "**/api/v1/series/1/metadata-links/confirm",
        "Linking series",
    )
    expect(dialog.get_by_role("alert")).to_contain_text("Source settings changed")
    expect(
        dialog.get_by_test_id("series-link-review").get_by_text("Provider series 11", exact=True)
    ).to_be_visible()
    dialog.get_by_role("button", name="Back to matches", exact=True).click()
    dialog.get_by_role("button", name="Review Provider series 11", exact=True).click()
    hero = page.get_by_test_id("series-detail-meta-grid")
    if not from_issue:
        hero.evaluate("node => node.prepend('Stale publisher')")
    dialog.get_by_role("button", name="Link this series", exact=True).click()
    expect(dialog).to_be_hidden()
    expect(button).to_be_focused()
    expect(card).to_contain_text("Metron 11")
    if from_issue:
        expect(card.get_by_role("status")).to_contain_text("Use Refresh metadata")
        expect(card.get_by_role("status")).to_contain_text("could not check the issue catalog")
    else:
        expect(card.get_by_role("status")).to_contain_text("Filled 3 missing library fields")
        expect(card.get_by_role("status")).to_contain_text("Linked 2 existing issues")
        expect(card.get_by_role("status")).to_contain_text("#13A")
        expect(hero).not_to_contain_text("Stale publisher")
    expect(card.get_by_role("status")).not_to_contain_text("issue matches are unchanged")
    assert card.evaluate("node => node.keepThisCard")
    assert all("external_id" not in item for item in attempts)
    button.press("Enter")
    dialog.press("Escape")
    expect(button).to_be_focused()
    assert not errors


def test_series_match_review_uses_issue_preview_and_rechecks_links(authed_page, seeded_server):
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 740})
    matches = [
        {"issue_id": n, "number": str(n), "source": "gcd_local", "external_id": str(700 + n)}
        for n in range(1, 23)
    ]
    state = {"run_id": "c" * 32, "phase": "finished", "matches": matches, "notices": []}
    page.route("**/api/v1/series/1/metadata-sync", lambda route: route.fulfill(json=state))
    base = "**/api/v1/issues/22/metadata-links"
    current = {"issue_id": 22, "series_id": 1, "series_title": "Example", "issue_number_text": "22"}
    source = {"source": "gcd_local", "label": "GCD Local", "series_external_id": "50"}
    page.route(
        base,
        lambda route: route.fulfill(
            json={"current": current, "sources": [source], "identities": []}
        ),
    )
    posts = []

    def preview(route):
        posts.append(route.request.post_data_json)
        route.fulfill(
            json={
                "current": current,
                "source_revision": 1,
                "candidate": {
                    **source,
                    "identity_namespace": "gcd",
                    "external_id": "722",
                    "issue_number_text": "22",
                    "title": "The Other Side",
                },
                "review": {"event_id": 9, "review_revision": 2, "fingerprint": "b" * 64},
            }
        )

    def confirm(route):
        posts.append(route.request.post_data_json)
        matches.pop()
        route.fulfill(json={"filled_fields": 0})

    page.route(base + "/preview", preview)
    page.route(base + "/confirm", confirm)
    SeriesDetailPage(page, seeded_server).goto(1)
    panel = page.get_by_test_id("series-sync-status")
    trigger = panel.get_by_role("button", name="Review matches")
    trigger.click()
    dialog = page.get_by_role("dialog", name="Review matches")
    expect(dialog).to_be_visible()
    expect(dialog.get_by_text("GCD Local · 701", exact=True)).to_be_visible()
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert_no_axe_violations(page, name="series-match-mobile", include=["#series-match-review"])
    dialog.get_by_role("button", name="Next").click()
    assert not posts
    dialog.get_by_role("button", name="Review issue #22", exact=False).click()
    expect(dialog).to_contain_text("The Other Side")
    assert_no_axe_violations(page, name="series-match-preview", include=["#series-match-review"])
    assert posts == [{"source": "gcd_local", "external_id": "722"}]
    dialog.get_by_role("button", name="Link this issue").click()
    expect(panel).to_contain_text("21 provider matches need review")
    expect(dialog.get_by_text("GCD Local · 722", exact=True)).to_have_count(0)
    assert len(posts) == 2 and posts[1]["fingerprint"] == "b" * 64
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(trigger).to_be_focused()
    page.keyboard.press("Enter")
    expect(dialog.get_by_role("heading", name="Review matches")).to_be_focused()
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(trigger).to_be_focused()
    matches.clear()
    page.reload()
    expect(panel).to_be_hidden()


def test_last_provider_match_clears_without_dismissing_other_warnings(authed_page, seeded_server):
    page = authed_page
    match = {
        "issue_id": 8,
        "number": "8",
        "source": "metron_api",
        "external_id": "805",
        "parent_id": "50",
    }
    state = {
        "run_id": "e" * 32,
        "phase": "finished",
        "matches": [match],
        "notices": ["GCD API: check settings."],
    }
    page.route("**/api/v1/series/1/metadata-sync", lambda route: route.fulfill(json=state))
    base = "**/api/v1/issues/8/metadata-links"
    current = {"series_id": 1, "series_title": "Example", "issue_number_text": "8"}
    source = {"source": "metron_api", "label": "Metron", "series_external_id": "51"}
    page.route(
        base,
        lambda route: route.fulfill(
            json={"current": current, "sources": [source], "identities": []}
        ),
    )
    page.route(
        base + "/preview",
        lambda route: route.fulfill(
            json={
                "current": current,
                "source_revision": 1,
                "candidate": {
                    **source,
                    "identity_namespace": "metron",
                    "external_id": "805",
                    "issue_number_text": "8",
                    "title": "A Match",
                },
                "review": {"event_id": 9, "review_revision": 2, "fingerprint": "a" * 64},
            }
        ),
    )

    def confirm(route):
        state["matches"] = []
        route.fulfill(json={"filled_fields": 0})

    page.route(base + "/confirm", confirm)
    SeriesDetailPage(page, seeded_server).goto(1)
    panel = page.get_by_test_id("series-sync-status")
    trigger = panel.get_by_role("button", name="Review matches")
    trigger.click()
    dialog = page.get_by_role("dialog", name="Review matches")
    review = dialog.get_by_role("button", name="Review issue #8", exact=False)
    review.click()
    expect(dialog.get_by_role("alert")).to_contain_text("changed or is unavailable")
    expect(dialog.get_by_role("button", name="Link this issue")).to_be_hidden()
    dialog.get_by_role("button", name="Back to matches").click()
    expect(review).to_be_focused()
    source["series_external_id"] = "50"
    page.keyboard.press("Enter")
    dialog.get_by_role("button", name="Link this issue").click()
    expect(dialog).to_be_hidden()
    expect(trigger).to_be_hidden()
    expect(page.get_by_role("button", name="Link provider", exact=True)).to_be_focused()
    expect(panel).to_contain_text("GCD API: check settings.")


def test_series_sync_retry_failed_lookups(authed_page, seeded_server):
    page = authed_page
    status = {
        "run_id": "a" * 32,
        "phase": "finished",
        "total": 28,
        "done": 28,
        "review": 2,
        "examples": ["8", "2"],
        "can_retry": True,
        "failures": [
            {"number": "8", "provider": "LOCG", "message": "Issue details timed out."},
            {
                "number": "2",
                "provider": "LOCG",
                "message": "HTTP 200, details could not be verified.",
            },
        ],
    }
    posts = []

    def sync(route):
        if route.request.method == "POST":
            posts.append(route.request.post_data_json)
            status.update(
                phase="issues",
                total=2,
                done=0,
                retrying=True,
                can_retry=False,
                waiting=True,
                wait_reason="LOCG request cooldown",
            )
        route.fulfill(json=status)

    page.route("**/api/v1/series/1/metadata-sync", sync)
    SeriesDetailPage(page, seeded_server).goto(1)
    panel = page.get_by_test_id("series-sync-status")
    expect(panel).to_contain_text("#8 · LOCG: Issue details timed out.")
    expect(panel).to_contain_text("#2 · LOCG: HTTP 200")
    expect(panel).not_to_contain_text("Check issue links")
    retry = panel.get_by_role("button", name="Retry failed lookups")
    retry.click()
    expect(panel).to_have_attribute("data-phase", "issues")
    expect(panel).to_be_hidden()
    expect(page.get_by_test_id("series-action-refresh")).to_be_disabled()
    expect(retry).not_to_be_visible()
    assert posts == [{"run_id": "a" * 32, "action": "retry"}]


def test_series_retry_clears_old_failures_without_inline_progress(authed_page, seeded_server):
    page = authed_page
    page.clock.install()
    run = {
        "run_id": "a" * 32,
        "phase": "finished",
        "done": 1,
        "total": 1,
        "can_retry": True,
        "failures": [{"number": "700", "provider": "LOCG", "message": "Check the link."}],
    }

    def sync(route):
        if route.request.method == "POST":
            run.update(run_id="b" * 32, phase="issues", done=0, can_retry=False, retrying=True)
        route.fulfill(json=run)

    page.route("**/api/v1/series/1/metadata-sync", sync)
    SeriesDetailPage(page, seeded_server).goto(1)
    card = page.get_by_test_id("series-metadata-links")
    retry = card.get_by_role("button", name="Retry failed lookups")
    expect(retry).to_be_visible()
    page.clock.fast_forward(6000)
    expect(card.get_by_text("#700 · LOCG: Check the link.")).to_be_visible()
    retry.click()
    panel = card.get_by_test_id("series-sync-status")
    expect(panel).to_have_attribute("data-phase", "issues")
    expect(panel).to_be_hidden()
    expect(card.get_by_test_id("series-action-refresh")).to_be_disabled()
    run.update(phase="finished", done=1, failures=[])
    page.clock.fast_forward(3100)
    expect(panel).to_have_attribute("data-phase", "finished")
    expect(card.get_by_test_id("series-action-refresh")).to_be_enabled()
    complete = card.get_by_text("Lookup retry complete.", exact=False)
    expect(complete).to_be_hidden()
    with page.expect_response("**/api/v1/series/1/metadata-sync"):
        page.reload()
    expect(card.get_by_test_id("series-sync-status")).to_be_hidden()
    expect(complete).to_be_hidden()


def test_series_refresh_replaces_only_the_same_edition_warning(authed_page, seeded_server):
    page = authed_page
    label = "GCD API lists issue ID 2655859 as unnumbered [nn]. "
    old = label + "Library #1 has no verified GCD issue link."
    new = label + "Store date: 2021-10-27 for library #1, 2022-08 (partial) on GCD."
    run = {
        "run_id": "b" * 32,
        "phase": "finished",
        "done": 1,
        "total": 1,
        "notices": ["Unrelated warning.", old],
    }
    page.route("**/api/v1/series/1/metadata-sync", lambda route: route.fulfill(json=run))
    page.route(
        "**/api/v1/series/1/refresh",
        lambda route: route.fulfill(status=409, json={"detail": new}),
    )
    SeriesDetailPage(page, seeded_server).goto(1)
    panel = page.get_by_test_id("series-sync-status")
    expect(panel).to_contain_text(old)
    page.get_by_test_id("series-action-refresh").click()
    expect(panel).to_contain_text(new)
    expect(panel).not_to_contain_text(old)
    expect(panel).to_contain_text("Unrelated warning.")


def test_fast_series_refresh_consumes_marker_without_inline_completion(authed_page, seeded_server):
    page = authed_page
    run = {"run_id": "b" * 32, "phase": "finished", "done": 2, "total": 2}
    page.route("**/api/v1/series/1/metadata-sync", lambda route: route.fulfill(json=run))
    page.route(
        "**/api/v1/series/1/refresh",
        lambda route: route.fulfill(
            json={"locg_linked_count": 2}, headers={"X-Pullbox-Series-Sync": "queued"}
        ),
    )
    SeriesDetailPage(page, seeded_server).goto(1)
    complete = page.get_by_text("Metadata check complete. 2 of 2 issues checked.", exact=True)
    expect(complete).to_be_hidden()
    with page.expect_navigation():
        page.get_by_test_id("series-action-refresh").click()
    expect(page.get_by_test_id("series-sync-status")).to_have_attribute("data-phase", "finished")
    expect(complete).to_be_hidden()
    expect(page.get_by_text("LOCG linked 2 existing issues.")).to_be_hidden()
    with page.expect_response("**/api/v1/series/1/metadata-sync"):
        page.reload()
    expect(complete).to_be_hidden()
    assert not page.evaluate("window.history.state?.pullboxSeriesRefresh")


def test_series_sync_leaves_spacing_and_controls_to_activity(authed_page, seeded_server):
    page = authed_page
    status = {
        "run_id": "1" * 32,
        "phase": "issues",
        "total": 3,
        "done": 0,
        "waiting": True,
        "wait_reason": "Waiting for LOCG request spacing",
    }
    page.route("**/api/v1/series/1/metadata-sync", lambda route: route.fulfill(json=status))
    SeriesDetailPage(page, seeded_server).goto(1)
    card = page.get_by_test_id("series-metadata-links")
    expect(card.get_by_test_id("series-sync-status")).to_have_attribute("data-phase", "issues")
    expect(card.get_by_test_id("series-action-refresh")).to_be_disabled()
    expect(card.get_by_test_id("series-sync-status")).to_be_hidden()
    expect(card.get_by_text("Waiting for LOCG request spacing", exact=False)).to_be_hidden()
    for label in ("Pause sync", "Resume sync", "Cancel sync"):
        expect(card.get_by_role("button", name=label)).to_have_count(0)


def test_series_sync_manual_pause_does_not_restore_cooldown_warning(authed_page, seeded_server):
    page = authed_page
    state = {
        "phase": "issues",
        "paused": True,
        "waiting": True,
        "wait_reason": "LOCG request cooldown",
        "notices": ["Provider still unavailable. Check Metadata settings before resuming."],
    }
    page.route("**/api/v1/series/1/metadata-sync", lambda route: route.fulfill(json=state))
    SeriesDetailPage(page, seeded_server).goto(1)
    panel = page.get_by_test_id("series-sync-status")
    expect(panel).to_have_attribute("data-phase", "issues")
    expect(panel).to_be_hidden()


def test_series_sync_keeps_provider_action_when_paused(authed_page, seeded_server):
    page = authed_page
    message = "Metron: temporary outage after 3 retries. Check provider status, then resume in Background Activity."
    state = {
        "phase": "issues",
        "paused": True,
        "total": 3,
        "done": 1,
        "pause_error": message,
    }
    page.route("**/api/v1/series/1/metadata-sync", lambda route: route.fulfill(json=state))
    SeriesDetailPage(page, seeded_server).goto(1)
    panel = page.get_by_test_id("series-sync-status")
    expect(panel.get_by_text(message)).to_be_visible()
    expect(panel.get_by_role("link", name="Metron settings")).to_have_attribute(
        "href", "/settings?tab=metadata#metron-access"
    )
    expect(panel).not_to_contain_text("issues checked")
    expect(panel.get_by_role("button")).to_have_count(0)


def test_sync_credential_failures_link_to_the_affected_providers(authed_page, seeded_server):
    page = authed_page
    state = {
        "phase": "finished",
        "failures": [
            {
                "number": "12",
                "provider": provider,
                "code": "authentication_failed",
                "message": "credentials were rejected; check Metadata settings.",
            }
            for provider in ("ComicVine API", "GCD API", "ComicVine API")
        ],
    }
    page.route("**/api/v1/series/1/metadata-sync", lambda route: route.fulfill(json=state))
    SeriesDetailPage(page, seeded_server).goto(1)
    panel = page.get_by_test_id("series-sync-status")
    expect(panel.get_by_role("link", name="Comic Vine API settings")).to_have_attribute(
        "href", "/settings?tab=metadata#comicvine-access"
    )
    expect(panel.get_by_role("link", name="GCD API settings")).to_have_attribute(
        "href", "/settings?tab=metadata#gcd-api-access"
    )


@pytest.mark.parametrize(
    ("reason", "label"),
    [("challenge", "Browser verification required"), ("denied", "Access denied")],
)
def test_series_sync_locg_deferrals(authed_page, seeded_server, reason, label):
    page = authed_page
    status = {
        "phase": "finished",
        "total": 28,
        "done": 28,
        "notices": [],
        "locg_access": reason,
        "locg_unreleased": 2,
        "locg_examples": ["28", "27"],
    }
    page.route("**/api/v1/series/1/metadata-sync", lambda route: route.fulfill(json=status))
    SeriesDetailPage(page, seeded_server).goto(1)
    card = page.get_by_test_id("series-sync-status")
    expect(card).to_contain_text(label)
    expect(card).to_contain_text("LOCG details skipped in this run: #28, #27")
    expect(card).not_to_contain_text("Store date")
    expect(card).not_to_contain_text("Check issue links")
    settings = card.get_by_role("link", name="LOCG settings")
    expect(settings).to_be_visible()
    expect(settings).to_have_attribute("href", "/settings?tab=metadata#locg-diagnostics")
