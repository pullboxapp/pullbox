"""Issue metadata review uses the existing modal, paging and stable-page contracts."""

import pytest
from playwright.sync_api import expect

from tests.e2e.accessibility import assert_no_axe_violations

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390), ("tron", 1280)])
def test_issue_field_sources_distinguish_passive_release_context(
    authed_page, seeded_server, theme, width
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 1000})
    provider_fields = [
        ("title", "Title", "comicvine_local", "ComicVine Local"),
        ("description", "Summary", "comicvine_api", "ComicVine API"),
        ("cover_date", "Cover Date", "metron_api", "Metron"),
        ("page_count", "Catalog Page Count", "gcd_local", "GCD Local"),
        ("language", "Language", "gcd_api_v2", "GCD API"),
        ("gtin", "ComicInfo Barcode (GTIN)", "gcd_local", "GCD Local"),
    ]
    origins = [
        {"field": field, "source": source, "user_override": False, "passive_release": None}
        for field, _display, source, _label in provider_fields
    ]
    origins.extend(
        [
            {
                "field": "store_date",
                "source": None,
                "user_override": False,
                "passive_release": {
                    "locg_series_id": "77",
                    "release_ids": ["1001", "1002"],
                    "fetched_at": "2026-10-04T00:00:00Z",
                    "issue_identity": {
                        "namespace": "metron",
                        "entity_kind": "issue",
                        "external_id": "123",
                    },
                    "issue_number_text": "1",
                    "matched_store_date": "2026-09-30",
                    "match_kind": "exact_issue",
                },
            },
            {"field": "credits", "source": None, "user_override": True},
            {"field": "issue_number_text", "source": None, "user_override": False},
        ]
    )
    page.route(
        "**/api/v1/issues/1/metadata-links",
        lambda route: route.fulfill(
            json={
                "current": {"title": "Library title"},
                "identities": [],
                "sources": [],
                "can_refresh": False,
                "origins": origins,
            }
        ),
    )
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{seeded_server}/issues/1")
    page.evaluate("theme => applyTheme(theme)", theme)
    panel = page.get_by_test_id("issue-metadata-links")
    summary = panel.locator("details > summary")
    expect(summary).to_be_visible()
    table = panel.get_by_role("table", name="Field Sources")
    expect(summary.locator("..")).to_have_js_property("open", False)
    summary.focus()
    summary.press("Enter")
    expect(summary).to_be_focused()
    expect(table).to_be_visible()
    expect(table.get_by_role("columnheader")).to_have_text(["Field", "Source"])
    for field, label in [
        *((display, label) for _field, display, _source, label in provider_fields),
        ("Store Date", "LOCG release context"),
        ("Creator Credits", "Your edit"),
        ("Issue Number", "Existing library metadata"),
    ]:
        row = table.get_by_role("row").filter(
            has=page.get_by_role("rowheader", name=field, exact=True)
        )
        expect(row.get_by_role("cell")).to_have_text([label])
    expect(table.locator("input, select, textarea, button, a")).to_have_count(0)
    assert table.evaluate("el => el.getBoundingClientRect().right <= window.innerWidth")
    assert_no_axe_violations(
        page,
        name=f"issue-field-sources-{theme}-{width}",
        include=['[data-testid="issue-metadata-links"]'],
    )
    summary.press("Enter")
    expect(table).to_be_hidden()
    expect(summary).to_be_focused()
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
            "cover_date": "2024-01-01",
        }
        for i in range(1, 26)
    ]

    def candidates(route):
        provider_page = route.request.post_data_json["page"]
        rows = results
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
    expect(dialog.get_by_role("button", name="Review issue 11", exact=True)).to_have_count(0)
    dialog.get_by_role("button", name="Next", exact=True).click()
    expect(dialog.get_by_role("button", name="Review issue 11", exact=True)).to_be_visible()
    if remote_page:
        dialog.get_by_role("button", name="Next", exact=True).click()
        expect(dialog.get_by_role("button", name="Review issue 25", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="Next", exact=True).click()
        expect(dialog.get_by_text("Issues 26-33", exact=True)).to_be_visible()
        expect(dialog.get_by_role("button", name="Review issue 26", exact=True)).to_be_visible()
        expect(dialog.get_by_role("button", name="Next", exact=True)).to_be_disabled()
        dialog.get_by_role("button", name="Previous", exact=True).click()
        expect(dialog.get_by_role("button", name="Review issue 21", exact=True)).to_be_visible()
        expect(dialog.get_by_role("button", name="Review issue 25", exact=True)).to_be_visible()
        dialog.get_by_role("button", name="Previous", exact=True).click()
    dialog.get_by_role("button", name="Previous", exact=True).click()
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
    panel.get_by_text("Field Sources", exact=True).click()
    expect(panel.get_by_role("rowheader", name="Summary", exact=True)).to_be_visible()
    assert not errors


def test_refresh_only_offers_review_for_an_existing_difference(authed_page, seeded_server):
    page = authed_page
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
    result = {"outcomes": [], "file_sync": "review"}
    page.route("**/api/v1/issues/1/refresh-metadata", lambda route: route.fulfill(json=result))
    page.goto(f"{seeded_server}/issues/1")
    card = page.get_by_test_id("issue-metadata-links")
    review = card.get_by_role("button", name="Review comic file", exact=True)
    refresh = card.get_by_role("button", name="Refresh metadata")
    expect(review).to_be_hidden()
    refresh.click()
    review.click(timeout=4000)
    editor = page.get_by_role("dialog", name="Edit issue metadata", exact=True)
    expect(editor).to_be_visible()
    editor.get_by_role("button", name="Close", exact=True).click()
    result["file_sync"] = "current"
    refresh.click()
    expect(card.get_by_text("Issue metadata refreshed.", exact=True)).to_be_visible()
    expect(review).to_be_hidden()
    expect(card.get_by_text("The comic file is already up to date.", exact=False)).to_be_hidden()
