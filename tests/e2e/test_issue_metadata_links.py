"""Issue metadata review uses the existing modal, paging and stable-page contracts."""

import pytest
from playwright.sync_api import expect

from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.pages.provider_link import assert_metadata_card_layout, click_with_spinner

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("missing_dump", [False, True])
def test_gcd_link_shows_the_complete_designation_beside_the_library_number(
    authed_page, seeded_server, missing_dump
):
    page = authed_page
    base = "**/api/v1/issues/1/metadata-links"
    current = {
        "series_title": "Daredevil",
        "series_id": 1,
        "issue_number_text": "1",
        "alternative_number": "688",
    }
    provider = {"source": "gcd_local", "label": "GCD Local", "series_external_id": "234245"}
    row = {
        "source": "gcd_api_v2" if missing_dump else "gcd_local",
        "identity_namespace": "gcd",
        "external_id": "2825108",
        "issue_number_text": "1",
        "issue_number_key": "1",
        "gcd_number": "1 (688)",
        "alternative_number_choice": "688",
    }
    cover = {**row, "external_id": "2825110", "gcd_number": "1 (688) [Rose Besch]"}
    page.route(
        base,
        lambda route: route.fulfill(
            json={
                "current": current,
                "identities": [],
                "sources": [provider, {**provider, "source": "gcd_api_v2", "label": "GCD API"}],
            }
        ),
    )
    reads = []

    def candidates(route):
        reads.append(route.request.post_data_json["source"])
        if missing_dump and reads[-1] == "gcd_local":
            route.fulfill(json={"status": "unavailable", "data": None})
        else:
            route.fulfill(json={"status": "ok", "data": {"results": [row, cover]}})

    page.route(base + "/candidates", candidates)
    page.route(
        base + "/preview",
        lambda route: route.fulfill(
            json={
                "current": current,
                "candidate": row,
                "source_revision": 1,
                "review": {"event_id": 42, "review_revision": 1, "fingerprint": "a" * 64},
            }
        ),
    )
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_test_id("issue-metadata-links").get_by_role("button", name="Link provider").click()
    dialog = page.get_by_role("dialog", name="Link issue metadata provider")
    click_with_spinner(
        dialog,
        dialog.get_by_role("button", name="Browse provider issues"),
        base + "/candidates",
        "Loading provider issues",
    )
    expect(dialog.get_by_test_id("issue-link-results")).to_contain_text("#1 (688) [Rose Besch]")
    assert reads == (["gcd_local", "gcd_api_v2"] if missing_dump else ["gcd_local"])
    click_with_spinner(
        dialog,
        dialog.get_by_role("button", name="Review issue 1 (688)", exact=True),
        base + "/preview",
        "Checking issue match",
    )
    review = dialog.get_by_test_id("issue-link-review")
    expect(review.get_by_text("#1 (688) · Daredevil", exact=True)).to_have_count(2)


@pytest.mark.parametrize("supported", [False, True, "conflict"])
def test_gcd_edition_evidence_before_issue_review(authed_page, seeded_server, supported):
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 840})
    base = "**/api/v1/issues/1/metadata-links"
    current = {
        "issue_number_text": "1",
        "series_title": "Superman and the Authority",
        "series_id": 1,
    }
    page.route(
        base,
        lambda route: route.fulfill(
            json={
                "current": current,
                "identities": [],
                "sources": [
                    {"source": "gcd_api_v2", "label": "GCD API", "series_external_id": "192844"}
                ],
            }
        ),
    )
    candidate = {
        "source": "gcd_api_v2",
        "identity_namespace": "gcd",
        "external_id": "2453726",
        "issue_number_text": "[nn]",
        "page_count": 148,
        "store_date": "2022-11-22",
    }
    comparison = {
        "library": {
            "year": 2021,
            "format_label": "TPB",
            "file_pages": 152,
            "store_date": "2021-11-30",
        },
        "provider": {
            "year": 2022,
            "format_label": "trade paperback",
            "page_count": 148,
            "store_date": "2022-11-22",
        },
        "warning": "The Store dates differ. Check the binding and printing before linking.",
    }
    if supported == "conflict":
        candidate.update(store_date=None, gcd_store_date_partial="2022-08")
        comparison["provider"].update(store_date=None, partial_store_date="2022-08")
    page.route(
        base + "/candidates",
        lambda route: route.fulfill(
            json={
                "status": "ok",
                "data": {"results": [candidate]},
                "edition_comparison": comparison,
            }
        ),
    )
    confirmations = []

    def confirm(route):
        confirmations.append(route.request.post_data_json)
        route.fulfill(json={"filled_fields": 0})

    page.route(base + "/confirm", confirm)
    if supported:
        page.route(
            base + "/preview",
            lambda route: route.fulfill(
                json={
                    "current": current,
                    "candidate": candidate,
                    "edition_comparison": comparison,
                    **(
                        {"edition_conflict": True}
                        if supported == "conflict"
                        else {"edition_support": "LOCG 2346682"}
                    ),
                    "source_revision": 1,
                    "review": {"event_id": 42, "review_revision": 1, "fingerprint": "a" * 64},
                }
            ),
        )
    else:
        page.route(
            base + "/preview",
            lambda route: route.fulfill(
                status=409,
                json={"detail": "Check the GCD series link and printing on Series Details."},
            ),
        )
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_test_id("issue-metadata-links").get_by_role("button", name="Link provider").click()
    dialog = page.get_by_role("dialog", name="Link issue metadata provider")
    dialog.get_by_role("button", name="Browse provider issues").click()
    evidence = dialog.get_by_role("group", name="Edition comparison")
    expect(evidence).to_contain_text("152 file pages")
    expect(evidence).to_contain_text("148 catalog pages")
    expect(evidence).to_contain_text("trade paperback")
    expect(evidence).to_contain_text("Store dates differ")
    for day in ("2021-11-30",) if supported == "conflict" else ("2021-11-30", "2022-11-22"):
        expect(evidence).to_contain_text(
            page.evaluate("day => window._pb.formatCalendarDate(day)", day)
        )
    assert evidence.evaluate("node => node.scrollWidth <= node.clientWidth")
    dialog.get_by_role("button", name="Review issue [nn]").click()
    if supported:
        if supported == "conflict":
            expect(evidence).to_contain_text("2022-08")
            expect(dialog).to_contain_text("Check the binding and printing")
            expect(dialog).not_to_contain_text("agree on the edition")
        else:
            expect(dialog).to_contain_text("LOCG 2346682")
        expect(dialog).to_contain_text("No metadata or files will change.")
        expect(evidence).to_contain_text("Store dates differ")
        expect(dialog.get_by_role("button", name="Link this issue")).not_to_be_visible()
        assert not confirmations
        dialog.get_by_role("button", name="Confirm GCD edition").click(timeout=5000)
        expect(dialog).to_be_hidden()
        assert len(confirmations) == 1 and confirmations[0]["confirm_edition"] is True
        return
    expect(dialog.get_by_role("alert")).to_contain_text("Check the GCD series link")
    expect(evidence).to_be_visible()
    expect(dialog.get_by_role("button", name="Link this issue")).not_to_be_visible()


def test_issue_unlink_requires_a_current_preview(authed_page, seeded_server):
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 750})
    base = "**/api/v1/issues/1/metadata-links"
    ref = {"namespace": "metron", "external_id": "123"}
    data = {
        "current": {"issue_number_text": "1"},
        "sources": [],
        "identities": [{**ref, "state": "verified"}],
    }
    preview = {
        "removed": [ref, {"namespace": "gcd", "external_id": "500"}],
        "cleared": ["credits"],
        "preserved": ["title"],
        "replaced": [],
        "file_name": "Sample.cbz",
        "documents": ["MetronInfo.xml"],
        "stories": 0,
        "review_key": "a" * 64,
    }
    requests = []
    page.route(base, lambda route: route.fulfill(json=data))
    page.route(base + "/unlink/preview", lambda route: route.fulfill(json=preview))

    def confirm(route):
        requests.append(route.request.post_data_json)
        data["identities"] = []
        route.fulfill(json=preview)

    page.route(base + "/unlink/confirm", confirm)
    page.goto(f"{seeded_server}/issues/1")
    button = page.get_by_role("button", name="Unlink Metron 123")
    dialog = page.get_by_role("dialog", name="Unlink issue provider")
    click_with_spinner(
        dialog, button, base + "/unlink/preview", "Checking linked metadata and files"
    )
    expect(dialog).to_contain_text("GCD 500")
    expect(dialog).to_contain_text("Sample.cbz")
    expect(dialog).to_contain_text("Creator credits")
    expect(dialog).to_contain_text("Link provider")
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(button).to_be_focused()
    assert not requests
    button.click()
    click_with_spinner(
        dialog,
        dialog.get_by_role("button", name="Unlink provider", exact=True),
        base + "/unlink/confirm",
        "Unlinking provider",
    )
    expect(page.get_by_text("No verified provider links yet.", exact=True)).to_be_visible()
    assert requests == [{**ref, "review_key": preview["review_key"]}]


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390), ("tron", 1280)])
def test_issue_card_leaves_field_provenance_to_the_editor(authed_page, seeded_server, theme, width):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 1000})
    page.route(
        "**/api/v1/issues/1/metadata-links",
        lambda route: route.fulfill(
            json={
                "current": {"title": "Library title"},
                "identities": [{"namespace": "metron", "external_id": "123", "state": "verified"}],
                "sources": [],
                "can_refresh": False,
                "origins": [{"field": "title", "source": "metron_api", "user_override": False}],
            }
        ),
    )
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{seeded_server}/issues/1")
    page.evaluate("theme => applyTheme(theme)", theme)
    panel = page.get_by_test_id("issue-metadata-links")
    expect(panel.get_by_text("Metron 123", exact=True)).to_be_visible()
    expect(panel.get_by_text("Field Sources", exact=True)).to_have_count(0)
    expect(panel.get_by_role("table", name="Field Sources", include_hidden=True)).to_have_count(0)
    assert_metadata_card_layout(panel, narrow=width < 600)
    assert_no_axe_violations(
        page,
        name=f"issue-metadata-sources-{theme}-{width}",
        include=['[data-testid="issue-metadata-links"]'],
    )
    assert not errors


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390), ("tron", 1280)])
@pytest.mark.parametrize("remote_page", [False, True])
def test_issue_provider_review_and_refresh_without_page_reload(
    authed_page, seeded_server, theme, width, remote_page
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 1000})
    data = {
        "current": {
            "series_id": 1,
            "series_title": "Batman",
            "issue_number_text": "1",
            "title": "Library title",
            "cover_date": "2024-01-01",
        },
        "identities": [
            {
                "namespace": "gcd",
                "external_id": "500",
                "state": "verified",
                "page_url": "https://www.comics.org/issue/500/",
            },
            {"namespace": "comicvine", "external_id": "800", "state": "stale"},
        ],
        "sources": [{"source": "metron_api", "label": "Metron", "series_external_id": "42"}],
        "can_refresh": True,
        "origins": [{"field": "description", "source": "gcd_local", "user_override": False}],
    }
    page.route("**/api/v1/issues/1/metadata-links", lambda route: route.fulfill(json=data))
    results = [
        {
            "source": "metron_api",
            "identity_namespace": "metron",
            "external_id": str(i),
            "series_external_id": "42",
            "issue_number_text": str(i),
            "title": f"Provider issue {i}",
            "page_count": 32,
            "cover_date": "2024-01-01" if i <= 20 else "2025-02-01",
        }
        for i in range(1, 26)
    ]
    pages = []

    def candidates(route):
        provider_page = route.request.post_data_json["page"]
        pages.append(provider_page)
        rows = results[::-1]
        if provider_page == 2:
            rows = [
                {**results[0], "external_id": str(i), "issue_number_text": str(i)}
                for i in range(26, 34)
            ]
        route.fulfill(
            json={
                "status": "ok",
                "data": {
                    "results": rows,
                    "next_page": 2 if remote_page and provider_page == 1 else None,
                    "total": 33 if remote_page else 25,
                },
            }
        )

    page.route("**/api/v1/issues/1/metadata-links/candidates", candidates)
    preview = {
        "current": data["current"],
        "candidate": results[0],
        "additional_links": [
            {"namespace": "gcd", "entity_kind": "series", "external_id": "799"},
            {"namespace": "gcd", "entity_kind": "issue", "external_id": "801"},
        ],
        "source_revision": 1,
        "review": {
            "event_id": 1,
            "fingerprint": "a" * 64,
            "review_revision": 1,
            "external_id": "1",
        },
    }
    page.route(
        "**/api/v1/issues/1/metadata-links/preview", lambda route: route.fulfill(json=preview)
    )

    def confirm(route):
        data["identities"].append({"namespace": "metron", "external_id": "1", "state": "verified"})
        data["sources"] = []
        route.fulfill(json={"event_id": 2, "replayed": False, "filled_fields": 1})

    page.route("**/api/v1/issues/1/metadata-links/confirm", confirm)
    refresh_requests = []

    def refresh(route):
        refresh_requests.append(route.request.method)
        route.fulfill(json={"issue_id": 1, "outcomes": []})

    def details(route):
        text = "Updated issue metadata" if refresh_requests else "Values from linked provider"
        route.fulfill(
            content_type="text/html",
            body=f'<div id="issue-metadata-content"><p>{text}</p></div>',
        )

    page.route("**/api/v1/issues/1/refresh-metadata", refresh)
    page.route("**/htmx/issues/1/metadata", details)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{seeded_server}/issues/1")
    page.evaluate("theme => applyTheme(theme)", theme)
    panel = page.get_by_test_id("issue-metadata-links")
    expect(panel.get_by_role("heading", name="Metadata Sources", exact=True)).to_be_visible()
    rows = panel.locator("[data-provider-row]")
    link = rows.get_by_role("link", name="GCD 500", exact=True)
    expect(link).to_have_attribute("href", "https://www.comics.org/issue/500/")
    expect(link).to_have_attribute("target", "_blank")
    expect(link).to_have_attribute("rel", "noopener noreferrer")
    expect(rows.filter(has_text="ComicVine 800").get_by_role("link")).to_have_count(0)
    expect(rows.filter(has_text="GCD 500").locator(".pill-success")).to_have_text("Linked")
    expect(rows.filter(has_text="ComicVine 800").locator(".pill-warning")).to_have_text(
        "Needs review"
    )
    library_file = page.get_by_test_id("issue-library-file-section")
    expect(panel.get_by_role("button", name="Edit metadata", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Write file metadata", exact=True)).to_have_count(0)
    expect(library_file.get_by_role("button", name="Edit metadata", exact=True)).to_have_count(0)
    expect(library_file.get_by_test_id("issue-library-file-path-panel")).to_be_visible()
    panel.get_by_role("button", name="Link provider", exact=True).click()
    dialog = page.get_by_role("dialog", name="Link issue metadata provider")
    expect(dialog.get_by_role("button", name="Close review")).to_be_visible()
    expect(dialog.get_by_label("Provider", exact=True)).to_be_visible()
    expect(dialog.get_by_role("textbox")).to_have_count(0)
    dialog.get_by_role("button", name="Browse provider issues").click()
    expect(dialog.get_by_role("button", name="Review issue 1", exact=True)).to_be_visible()
    cancel = dialog.locator("footer").get_by_role("button", name="Cancel")
    expect(cancel).to_be_in_viewport()
    before = cancel.bounding_box()
    assert dialog.locator(".modal-body").evaluate(
        "el => { el.scrollTop = el.scrollHeight; return el.scrollTop > 0 }"
    )
    assert cancel.bounding_box() == before
    expect(dialog.locator("article")).to_have_count(20)
    expect(dialog.locator("article").first).to_contain_text("Matching number")
    expect(dialog.get_by_role("button", name="Review issue 21", exact=True)).to_have_count(0)
    dialog.get_by_role("button", name="Next", exact=True).click()
    expect(dialog.get_by_role("button", name="Review issue 21", exact=True)).to_be_visible()
    expect(dialog.get_by_role("button", name="Review issue 25", exact=True)).to_be_visible()
    assert pages == [1]
    if remote_page:
        dialog.get_by_role("button", name="Load more results").click()
        expect(dialog.get_by_text("Issues 21-33", exact=True)).to_be_visible()
        expect(dialog.get_by_role("button", name="Review issue 26", exact=True)).to_be_visible()
        expect(dialog.get_by_role("button", name="Next", exact=True)).to_be_disabled()
    year = dialog.get_by_test_id("result-year-filter").locator("button").first
    year.click()
    page.get_by_role("option", name="2025", exact=True).click()
    expect(dialog.locator("article")).to_have_count(5)
    year.click()
    page.get_by_role("option", name="All years", exact=True).click()
    dialog.get_by_role("button", name="Next", exact=True).click()
    dialog.get_by_role("button", name="Previous", exact=True).click()
    assert pages == ([1, 2] if remote_page else [1])
    dialog.get_by_role("button", name="Review issue 1", exact=True).click()
    expect(dialog.get_by_text("Confirm this is the same issue")).to_be_focused()
    expect(dialog).to_contain_text("GCD series 799")
    expect(dialog).to_contain_text("GCD issue 801")
    assert_no_axe_violations(
        page,
        name=f"issue-provider-review-{theme}-{width}",
        include=['[aria-labelledby="issue-link-title"]'],
    )
    dialog.get_by_role("button", name="Link this issue").click()
    expect(dialog).to_be_hidden()
    expect(panel.get_by_text("Metron 1", exact=False)).to_be_visible()
    expect(rows.filter(has_text="Metron 1").get_by_role("link")).to_have_count(0)
    expect(panel.get_by_role("status")).to_contain_text("Filled 1 missing library field.")
    expect(page.get_by_text("Values from linked provider", exact=True)).to_be_visible()
    assert not refresh_requests
    panel.evaluate("el => el.dataset.preserved = 'yes'")
    panel.get_by_role("button", name="Refresh metadata", exact=True).click()
    expect(page.get_by_text("Updated issue metadata", exact=True)).to_be_visible()
    assert refresh_requests == ["POST"]
    expect(panel).to_have_attribute("data-preserved", "yes")
    expect(panel.get_by_role("button", name="Refresh metadata", exact=True)).to_be_enabled()
    expect(panel.get_by_text("Field Sources", exact=True)).to_have_count(0)
    assert not errors


def test_refresh_only_offers_review_for_an_existing_difference(authed_page, seeded_server):
    page = authed_page
    page.clock.install()
    page.route(
        "**/api/v1/issues/1/metadata-links",
        lambda route: route.fulfill(
            json={
                "current": {},
                "identities": [],
                "sources": [],
                "can_refresh": True,
                "origins": [],
            }
        ),
    )
    reason = "ComicInfo.xml: Review Title in Edit metadata. The file was not changed."
    result = {"outcomes": [], "file_sync": "review", "file_sync_reason": reason}
    page.route("**/api/v1/issues/1/refresh-metadata", lambda route: route.fulfill(json=result))
    page.goto(f"{seeded_server}/issues/1")
    card = page.get_by_test_id("issue-metadata-links")
    review = card.get_by_role("button", name="Review comic file", exact=True)
    refresh = card.get_by_role("button", name="Refresh metadata")
    expect(review).to_be_hidden()
    refresh.click()
    confirmation = card.get_by_text("Issue metadata refreshed.", exact=True)
    expect(confirmation).to_be_visible()
    page.clock.fast_forward(5100)
    expect(confirmation).to_be_hidden(timeout=1000)
    expect(review).to_be_visible()
    expect(card.get_by_text(reason, exact=True)).to_be_visible()
    review.click(timeout=4000)
    editor = page.get_by_role("dialog", name="Edit issue metadata", exact=True)
    expect(editor).to_be_visible()
    editor.get_by_role("button", name="Close", exact=True).click()
    result["file_sync"] = "current"
    refresh.click()
    expect(card.get_by_text("Issue metadata refreshed.", exact=True)).to_be_visible()
    expect(review).to_be_hidden()
    expect(card.get_by_text(reason, exact=True)).to_be_hidden()
    expect(card.get_by_text("The comic file is already up to date.", exact=False)).to_be_hidden()
    result["notices"] = ["Check the provider link."]
    refresh.click()
    warning = card.get_by_text("Check the provider link.", exact=False)
    expect(warning).to_be_visible()
    page.clock.fast_forward(6000)
    expect(warning).to_be_visible()
