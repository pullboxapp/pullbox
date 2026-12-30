"""Provider priority uses stable keyed rows and the real authenticated API."""

import re

import pytest
from playwright.sync_api import expect

from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.pages.settings import SettingsPage

pytestmark = pytest.mark.e2e


def test_scheduled_catalog_settings_are_independent(authed_page, seeded_server):
    page = authed_page
    SettingsPage(page, seeded_server).goto("metadata")
    catalog = page.get_by_role("switch", name="Check unmonitored catalogs")
    live = page.get_by_role("switch", name="Allow scheduled LOCG lookups")
    save = page.get_by_role("button", name="Save refresh settings")
    expect(catalog).not_to_be_checked()
    expect(live).not_to_be_checked()
    for setting in [catalog, live]:
        setting.press("Space")
        save.click()
        expect(save).to_be_disabled()
        page.reload()
        expect(setting).to_be_checked()
        expect(live if setting is catalog else catalog).not_to_be_checked()
        setting.press("Space")
        save.click()
        expect(save).to_be_disabled()


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 320)])
def test_publisher_alias_settings(authed_page, seeded_server, theme, width):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 950})
    SettingsPage(page, seeded_server).goto("metadata")
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    card = page.locator("#publisher-aliases")
    card.get_by_text("View standard names").click()
    expect(card.get_by_text("Marvel Comics", exact=True)).to_be_visible()
    standards = card.get_by_role("region", name="Standard publisher names")
    expect(standards.get_by_text("Archie Comics", exact=True)).to_be_visible()
    assert standards.evaluate("el => el.scrollHeight > el.clientHeight")
    assert standards.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    card.get_by_label("Alternate name").fill("House of Ideas")
    card.locator("#publisher-alias-target").click()
    page.get_by_role("option", name="Marvel Comics", exact=True).click()
    card.get_by_role("button", name="Add alias").click()
    expect(card.get_by_role("status")).to_have_text("Publisher alias added.")
    assert card.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    assert_no_axe_violations(
        page, name=f"publisher-aliases-{theme}", include=["#publisher-aliases"]
    )
    card.get_by_role("button", name="Remove alias House of Ideas").click()
    expect(card.get_by_role("status")).to_have_text("Publisher alias removed.")


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 320)])
def test_metron_quotas_show_reported_limits_and_reset_times(
    authed_page, seeded_server, theme, width
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 1000})
    SettingsPage(page, seeded_server).goto("metadata")
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    sources = page.request.get(seeded_server + "/api/v1/metadata/sources").json()
    item = next(row for row in sources if row["source"] == "metron_api")
    reset = "2099-01-01T07:00:00Z"
    item.update(
        enabled=True,
        availability=None,
        credential_configured=True,
        quota={
            "burst": {"remaining": 8, "limit": 20, "reset_at": reset},
            "daily": {"remaining": 0, "limit": 8000, "reset_at": reset},
        },
    )
    page.route("**/api/v1/metadata/sources", lambda route: route.fulfill(json=sources))
    page.evaluate("window.dispatchEvent(new CustomEvent('metadata-credentials-updated'))")
    card = page.get_by_test_id("metron-access")
    expect(card).to_contain_text("15 requests per minute")
    expect(card).to_contain_text("8 of 20")
    expect(card).to_contain_text("0 of 8,000")
    expect(card).to_contain_text(page.evaluate("date => window._pb.formatFull(date)", reset))
    assert card.evaluate("node => node.scrollWidth <= node.clientWidth + 1")
    assert_no_axe_violations(
        page, name=f"metron-quota-{theme}", include=["[data-testid='metron-access']"]
    )
    item["quota"] = None
    page.evaluate("window.dispatchEvent(new CustomEvent('metadata-credentials-updated'))")
    expect(card).not_to_contain_text("8 of 20")


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 320)])
def test_gcd_settings_validate_real_dump_and_preserve_invalid_draft(
    authed_page, seeded_server, tmp_path, theme, width
):
    from tests.api.test_gcd_local import gcd_dump

    page = authed_page
    page.set_viewport_size({"width": width, "height": 1000})
    SettingsPage(page, seeded_server).goto("metadata")
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    card = page.get_by_test_id("gcd-local-access")
    field = card.get_by_label("GCD SQLite database")
    field.fill(str(gcd_dump(tmp_path / "gcd.db")))
    card.evaluate("node => { node.keepThisCard = true; }")
    with page.expect_response("**/api/v1/metadata/sources/gcd_local") as result:
        card.get_by_role("button", name="Validate and enable GCD", exact=True).click()
    assert result.value.status == 200
    expect(card.get_by_role("status")).to_contain_text("GCD is enabled")
    expect(card.get_by_role("button", name="Disable GCD", exact=True)).to_be_enabled()
    field.fill(str(tmp_path / "missing.db"))
    card.get_by_role("button", name="Validate and enable GCD", exact=True).click()
    expect(card.get_by_role("alert")).to_contain_text("cannot be read")
    expect(field).to_have_value(str(tmp_path / "missing.db"))
    assert card.evaluate("node => node.keepThisCard")
    card.get_by_role("button", name="Load saved GCD settings", exact=True).click()
    expect(field).to_have_value(str(tmp_path / "gcd.db"))
    assert card.evaluate("node => node.scrollWidth <= node.clientWidth + 1")
    assert_no_axe_violations(
        page, name=f"gcd-settings-{theme}-{width}", include=["[data-testid='gcd-local-access']"]
    )
    card.get_by_role("button", name="Disable GCD", exact=True).click()
    expect(card.get_by_role("status")).to_contain_text("GCD is disabled")


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 320)])
def test_account_hold_and_deferred_work_keep_draft_and_allow_paged_review(
    authed_page, seeded_server, theme, width
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 1000})
    SettingsPage(page, seeded_server).goto("metadata")
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    sources = page.request.get(seeded_server + "/api/v1/metadata/sources").json()
    for item in sources:
        if item["source"] == "metron_api":
            item.update(
                enabled=True,
                availability=None,
                credential_configured=True,
                account={"status": "authentication_failed", "retry_at": None, "probe_until": None},
                deferred_series=13,
                deferred_work=26,
            )
    page.route("**/api/v1/metadata/sources", lambda route: route.fulfill(json=sources))
    page.evaluate("window.dispatchEvent(new CustomEvent('metadata-credentials-updated'))")
    card = page.get_by_test_id("metadata-source-priority")
    order = card.get_by_test_id("metadata-order-global")
    expect(card.get_by_role("button", name="Test Metron", exact=True)).to_be_enabled()
    order.locator('[data-order-direction="down"]').first.click()
    draft = order.locator("[data-source-label]").all_text_contents()

    def retries(route):
        from urllib.parse import parse_qs, urlparse

        offset = int(parse_qs(urlparse(route.request.url).query).get("offset", [0])[0])
        route.fulfill(
            json={
                "total": 26,
                "limit": 10,
                "offset": offset,
                "has_more": offset < 20,
                "items": [
                    {
                        "id": index,
                        "series_id": 1,
                        "series_title": f"Waiting series {index}",
                        "source": "metron_api",
                        "task_id": "refresh_metadata",
                        "state": "authentication_required",
                        "retry_at": None,
                    }
                    for index in range(offset + 1, min(offset + 11, 27))
                ],
            }
        )

    page.route("**/api/v1/metadata/retries?**", retries)
    button = card.get_by_role("button", name="View deferred work for Metron", exact=True)
    expect(card.get_by_text("13 series have deferred metadata work.", exact=True)).to_be_visible()
    button.press("Enter")
    panel = page.get_by_test_id("metadata-deferred-work")
    expect(panel.get_by_text("Waiting series 1", exact=True)).to_be_visible()
    panel.get_by_role("button", name="Next", exact=True).press("Enter")
    expect(panel.get_by_text("Waiting series 11", exact=True)).to_be_visible()
    expect(panel.get_by_text("Waiting series 1", exact=True)).to_have_count(0)
    expect(order.locator("[data-source-label]")).to_have_text(draft)
    expect(card.get_by_role("button", name="Save metadata priority", exact=True)).to_be_enabled()
    assert panel.evaluate("node => node.scrollWidth <= node.clientWidth + 1")
    assert_no_axe_violations(
        page,
        name=f"metadata-deferred-{theme}-{width}",
        include=["[data-testid='metadata-source-health']"],
    )
    panel.evaluate("node => node.scrollIntoView({block: 'start'})")
    page.screenshot(
        path=f"test-results/metadata-deferred-{theme}-{width}.png", animations="disabled"
    )
    panel.evaluate("node => { node.keepThisPanel = true; }")
    page.route(
        "**/api/v1/metadata/retries?**",
        lambda route: route.fulfill(status=503, json={"detail": "Unavailable"}),
    )
    panel.get_by_role("button", name="Next", exact=True).press("Enter")
    expect(panel.get_by_role("alert")).to_contain_text("Could not load deferred work")
    expect(panel.get_by_text("Waiting series 11", exact=True)).to_be_visible()
    assert panel.evaluate("node => node.keepThisPanel") is True
    expect(panel.get_by_role("button", name="Close deferred work", exact=True)).to_have_count(0)
    button.press("Enter")
    expect(panel).to_be_hidden()
    expect(button).to_be_focused()


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 320)])
def test_deferred_toggle_matches_settings_footer_button(authed_page, seeded_server, theme, width):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 900})
    SettingsPage(page, seeded_server).goto("metadata")
    page.evaluate("theme => applyTheme(theme)", theme)
    card = page.get_by_test_id("metadata-source-health")
    toggle = card.get_by_role("button", name="View all deferred work", exact=True)
    reference = page.get_by_test_id("metron-access").get_by_role("button", name="Test token")
    styles = """el => {
        const s = getComputedStyle(el);
        return [s.display, s.minHeight, s.paddingInlineStart, s.paddingInlineEnd,
                s.borderTopWidth, s.borderTopStyle, s.borderRadius, s.fontSize];
    }"""
    expect(toggle).to_be_visible()
    for expanded in ("false", "true"):
        expect(toggle).to_have_attribute("aria-expanded", expanded)
        assert toggle.evaluate(styles) == reference.evaluate(styles)
        expect(toggle).to_have_css("column-gap", "8px")
        assert toggle.evaluate("el => !!el.closest('.settings-footer .settings-footer-actions')")
        toggle.press("Enter")
    expect(toggle).to_be_focused()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_all_deferred_work_switches_scope_and_toggles(authed_page, seeded_server):
    from urllib.parse import parse_qs, urlsplit

    page = authed_page
    sources = page.request.get(f"{seeded_server}/api/v1/metadata/sources").json()
    for row in sources:
        if row["source"] in {"metron_api", "gcd_local"}:
            row["deferred_work"] = 1
    page.route("**/api/v1/metadata/sources", lambda route: route.fulfill(json=sources))
    scopes = []
    pending = []

    def fetch_page(route):
        query = parse_qs(urlsplit(route.request.url).query)
        scopes.append((query.get("source", [None])[0], query["offset"][0]))
        if len(scopes) == 2:
            pending.append(route)
            return
        route.fulfill(json={"items": [], "total": 0, "limit": 10, "offset": 0, "has_more": False})

    page.route("**/api/v1/metadata/retries?**", fetch_page)
    SettingsPage(page, seeded_server).goto("metadata")
    page.evaluate("window.dispatchEvent(new CustomEvent('metadata-credentials-updated'))")
    panel = page.get_by_test_id("metadata-deferred-work")
    toggle = page.get_by_role("button", name="View all deferred work", exact=True)
    expect(panel).to_be_hidden()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    assert toggle.get_attribute("aria-controls") == panel.get_attribute("id")
    chevron = toggle.locator('svg[aria-hidden="true"]')
    expect(chevron).to_be_visible()
    metron = page.get_by_role("button", name="View deferred work for Metron", exact=True)
    gcd = page.get_by_role("button", name="View deferred work for GCD Local Database", exact=True)
    metron.click()
    expect(metron).to_have_attribute("aria-expanded", "true")
    expect(metron.locator("svg")).to_have_class(re.compile(r"\brotate-180\b"))
    expect(panel.get_by_role("heading", name="Metron deferred work")).to_be_visible()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    toggle.press("Enter")
    expect(panel.get_by_role("heading", name="All deferred metadata work")).to_be_visible()
    expect(panel.get_by_text("Loading deferred work...")).to_be_visible()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    expect(metron).to_have_attribute("aria-expanded", "false")
    expect(chevron).to_have_class(re.compile(r"\brotate-180\b"))
    toggle.press("Space")
    expect(panel).to_be_hidden()
    expect(toggle).to_be_focused()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(chevron).not_to_have_class(re.compile(r"\brotate-180\b"))
    assert scopes == [("metron_api", "0"), (None, "0")]
    toggle.click()
    expect(panel.get_by_text("0 pending tasks")).to_be_visible()
    pending[0].fulfill(json={"items": [], "total": 99, "limit": 10, "offset": 0, "has_more": False})
    expect(panel.get_by_text("0 pending tasks")).to_be_visible()
    toggle.click()
    expect(panel).to_be_hidden()
    assert scopes == [("metron_api", "0"), (None, "0"), (None, "0")]
    toggle.click()
    expect(panel.get_by_text("0 pending tasks")).to_be_visible()
    gcd.press("Enter")
    expect(panel.get_by_role("heading", name="GCD Local Database deferred work")).to_be_visible()
    expect(gcd).to_have_attribute("aria-expanded", "true")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    metron.press("Enter")
    expect(panel.get_by_role("heading", name="Metron deferred work")).to_be_visible()
    expect(gcd).to_have_attribute("aria-expanded", "false")
    expect(metron).to_have_attribute("aria-expanded", "true")
    expect(panel.get_by_text("0 pending tasks")).to_be_visible()
    before_close = scopes.copy()
    metron.press("Space")
    expect(panel).to_be_hidden()
    expect(metron).to_have_attribute("aria-expanded", "false")
    expect(metron).to_be_focused()
    assert scopes == before_close
    assert scopes[-3:] == [(None, "0"), ("gcd_local", "0"), ("metron_api", "0")]

    gcd.click()
    expect(panel.get_by_text("0 pending tasks")).to_be_visible()
    for row in sources:
        row["deferred_work"] = 0
    page.get_by_role("button", name="Refresh status", exact=True).click()
    expect(metron).to_be_hidden()
    expect(gcd).to_be_visible()
    gcd.press("Space")
    expect(panel).to_be_hidden()
    expect(gcd).to_be_hidden()
    expect(toggle).to_be_focused()


def test_metadata_priorities_save_reload_and_domain_reset(authed_page, seeded_server):
    page = authed_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    SettingsPage(page, seeded_server).goto("metadata")
    card = page.get_by_test_id("metadata-source-priority")
    expect(card).to_be_visible()
    global_order = card.get_by_test_id("metadata-order-global")
    rows = global_order.locator("[data-source-row]")
    initial = rows.locator("[data-source-label]").all_text_contents()
    assert len(initial) == 6 and initial.count("LOCG") == 1
    down = global_order.locator('[data-order-direction="down"]')
    down.first.press("Enter")
    expected = [initial[1], initial[0], *initial[2:]]
    expect(rows.locator("[data-source-label]")).to_have_text(expected)
    expect(
        global_order.get_by_role("button", name=f"Move {initial[0]} down", exact=True)
    ).to_be_focused()
    # This module shares a seeded library across browser tests.
    index = expected.index("LOCG")
    for _ in range(index):
        global_order.get_by_role("button", name="Move LOCG up").click()
    expected.insert(0, expected.pop(index))
    card.get_by_text("Advanced domain priorities", exact=True).click()
    for domain, label in [("issues", "Issue catalogs"), ("story_arcs", "Story arcs")]:
        toggle = card.get_by_label(f"Use a separate order for {label}")
        toggle.check()
        order = card.get_by_test_id(f"metadata-order-{domain}")
        expect(order.locator("[data-source-row]")).to_have_count(5)
        expect(order.get_by_text("LOCG", exact=True)).to_have_count(0)
        toggle.uncheck()
    card.get_by_label("Use a separate order for Core metadata").check()
    core = card.get_by_test_id("metadata-order-core")
    core.get_by_role("button", name="Move LOCG down").click()
    card.get_by_label("Use a separate order for Artwork").check()
    artwork = card.get_by_test_id("metadata-order-artwork")
    expect(artwork.locator("[data-source-row]")).to_have_count(5)
    for _ in range(2):
        artwork.get_by_role("button", name="Move LOCG down").click()
    with page.expect_response("**/api/v1/metadata/priorities") as saved:
        card.get_by_role("button", name="Save metadata priority", exact=True).click()
    assert saved.value.status == 200
    expect(card.get_by_role("status")).to_contain_text("Metadata priority saved")
    page.reload()
    expect(rows.locator("[data-source-label]")).to_have_text(expected)
    card.get_by_text("Advanced domain priorities", exact=True).click()
    expect(core.locator("[data-source-label]").nth(1)).to_have_text("LOCG")
    expect(artwork.locator("[data-source-label]").nth(2)).to_have_text("LOCG")
    card.get_by_label("Use a separate order for Core metadata").uncheck()
    expect(card.get_by_label("Use a separate order for Artwork")).to_be_checked()
    card.get_by_label("Use a separate order for Artwork").uncheck()
    for _ in range(index):
        global_order.get_by_role("button", name="Move LOCG down").click()
    global_order.locator('[data-order-direction="up"]').nth(1).click()
    expect(rows.locator("[data-source-label]")).to_have_text(initial)
    with page.expect_response("**/api/v1/metadata/priorities") as saved:
        card.get_by_role("button", name="Save metadata priority", exact=True).click()
    assert saved.value.status == 200
    assert all(not row["domain_priorities"] for row in saved.value.json())
    assert not errors


@pytest.mark.parametrize("external_change", [False, True])
def test_gcd_save_updates_only_the_seen_priority_revision(
    authed_page, seeded_server, tmp_path, external_change
):
    from tests.api.test_gcd_local import gcd_dump

    page = authed_page
    SettingsPage(page, seeded_server).goto("metadata")
    priority = page.get_by_test_id("metadata-source-priority")
    priority.evaluate("node => { node.keepThisNode = true; }")
    order = priority.get_by_test_id("metadata-order-global")
    order.locator('[data-order-direction="down"]').first.click()
    draft = order.locator("[data-source-label]").all_text_contents()
    gcd = page.get_by_test_id("gcd-local-access")

    if external_change:
        sources = page.request.get(seeded_server + "/api/v1/metadata/sources").json()
        base = next(source for source in sources if source["source"] == "gcd_local")
        response = page.request.put(
            seeded_server + "/api/v1/metadata/sources/gcd_local",
            headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
            data={
                "revision": base["revision"],
                "enabled": False,
                "priority": base["priority"],
                "domain_priorities": base["domain_priorities"],
                "settings": base["settings"],
            },
        )
        assert response.status == 200
        with page.expect_response("**/api/v1/metadata/sources"):
            gcd.get_by_role("button", name="Load saved GCD settings", exact=True).click()
        expect(gcd.get_by_role("button", name="Load saved GCD settings")).to_be_enabled()

    gcd.get_by_label("GCD SQLite database").fill(str(gcd_dump(tmp_path / "gcd.db")))
    with page.expect_response("**/api/v1/metadata/sources/gcd_local") as enabled:
        gcd.get_by_role("button", name="Validate and enable GCD", exact=True).click()
    assert enabled.value.status == 200
    expect(
        priority.get_by_role("button", name="Test GCD Local Database", exact=True)
    ).to_be_enabled()
    expect(order.locator("[data-source-label]")).to_have_text(draft)
    path_draft = str(tmp_path / "next-dump.db")
    gcd.get_by_label("GCD SQLite database").fill(path_draft)
    with page.expect_response("**/api/v1/metadata/priorities") as saved:
        priority.get_by_role("button", name="Save metadata priority", exact=True).click()
    assert saved.value.status == (409 if external_change else 200)
    expect(order.locator("[data-source-label]")).to_have_text(draft)
    expect(gcd.get_by_label("GCD SQLite database")).to_have_value(path_draft)
    assert priority.evaluate("node => node.keepThisNode") is True

    order.locator('[data-order-direction="down"]').nth(2).click()
    draft = order.locator("[data-source-label]").all_text_contents()
    with page.expect_response("**/api/v1/metadata/sources/gcd_local") as disabled:
        gcd.get_by_role("button", name="Disable GCD", exact=True).click()
    assert disabled.value.status == 200
    expect(gcd.get_by_role("status")).to_contain_text("GCD is disabled")
    with page.expect_response("**/api/v1/metadata/priorities") as saved:
        priority.get_by_role("button", name="Save metadata priority", exact=True).click()
    assert saved.value.status == (409 if external_change else 200)
    expect(order.locator("[data-source-label]")).to_have_text(draft)
    assert priority.evaluate("node => node.keepThisNode") is True


def test_metadata_priority_conflict_keeps_draft_and_rows(authed_page, seeded_server):
    page = authed_page
    SettingsPage(page, seeded_server).goto("metadata")
    card = page.get_by_test_id("metadata-source-priority")
    expect(card).to_be_visible()
    card.evaluate("node => { node.keepThisNode = true; }")
    order = card.get_by_test_id("metadata-order-global")
    order.locator('[data-order-direction="down"]').first.click()
    draft = order.locator("[data-source-label]").all_text_contents()
    page.route(
        "**/api/v1/metadata/priorities",
        lambda route: route.fulfill(
            status=409,
            json={"detail": "Source settings changed; reload before saving"},
        ),
    )
    card.get_by_role("button", name="Save metadata priority", exact=True).click()
    expect(card.get_by_role("alert")).to_contain_text("Settings changed")
    expect(order.locator("[data-source-label]")).to_have_text(draft)
    assert card.evaluate("node => node.keepThisNode") is True
    card.get_by_role("button", name="Load saved priority", exact=True).click()
    expect(card.get_by_role("button", name="Save metadata priority", exact=True)).to_be_disabled()
    assert card.evaluate("node => node.keepThisNode") is True


def test_metadata_health_is_scoped_and_keeps_priority_draft(authed_page, seeded_server):
    page = authed_page
    SettingsPage(page, seeded_server).goto("metadata")
    card = page.get_by_test_id("metadata-source-priority")
    expect(card).to_be_visible()
    card.get_by_test_id("metadata-order-global").locator(
        '[data-order-direction="down"]'
    ).first.click()
    page.route(
        "**/api/v1/metadata/sources/comicvine_local/test",
        lambda route: route.fulfill(
            json={
                "outcome": {
                    "source": "comicvine_local",
                    "status": "rate_limited",
                    "retry_after_seconds": 30,
                },
                "recorded": True,
            }
        ),
    )
    health = card.get_by_test_id("metadata-source-health")
    health.get_by_role("button", name="Test ComicVine Local Catalog", exact=True).click()
    expect(health.get_by_role("status")).to_contain_text("Rate limited")
    expect(health.get_by_role("status")).to_contain_text("30")
    expect(card.get_by_role("button", name="Save metadata priority", exact=True)).to_be_enabled()
    disabled = health.get_by_role("button", name="Test GCD API", exact=True)
    expect(disabled).to_be_disabled()
    assert "feature_disabled" not in disabled.inner_text()


def test_metadata_credential_refresh_preserves_unsaved_priority(authed_page, seeded_server):
    page = authed_page
    SettingsPage(page, seeded_server).goto("metadata")
    card = page.get_by_test_id("metadata-source-priority")
    order = card.get_by_test_id("metadata-order-global")
    order.locator('[data-order-direction="down"]').first.click()
    draft = order.locator("[data-source-label]").all_text_contents()
    sources = page.request.get(seeded_server + "/api/v1/metadata/sources").json()
    for item in sources:
        if item["source"] == "comicvine_api":
            item["credential_configured"] = True
            item["availability"] = None
    page.route("**/api/v1/metadata/sources", lambda route: route.fulfill(json=sources))
    page.evaluate("window.dispatchEvent(new CustomEvent('metadata-credentials-updated'))")
    expect(card.get_by_role("button", name="Test ComicVine API", exact=True)).to_be_enabled()
    expect(order.locator("[data-source-label]")).to_have_text(draft)
    expect(card.get_by_role("button", name="Save metadata priority", exact=True)).to_be_enabled()


def test_metadata_save_keeps_controls_and_focus_while_pending(authed_page, seeded_server):
    page = authed_page
    SettingsPage(page, seeded_server).goto("metadata")
    card = page.get_by_test_id("metadata-source-priority")
    card.get_by_test_id("metadata-order-global").locator(
        '[data-order-direction="down"]'
    ).first.click()
    page.evaluate("""() => {
      const original = window.fetch.bind(window);
      window.fetch = (url, options) => url.endsWith('/api/v1/metadata/priorities')
        ? new Promise(() => {}) : original(url, options);
    }""")
    button = card.get_by_role("button", name="Save metadata priority", exact=True)
    button.evaluate("node => { node.keepThisButton = true; }")
    button.click()
    button = card.get_by_role("button", name="Saving...", exact=True)
    expect(button).to_be_visible()
    expect(button).to_be_disabled()
    assert button.evaluate("node => node.keepThisButton") is True
    expect(card.get_by_role("button", name="Reset", exact=True)).to_be_disabled()
    expect(card.get_by_test_id("metadata-order-global").locator("[data-source-row]")).to_have_count(
        6
    )


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [1280, 320])
def test_metadata_priority_accessibility_and_boundary_focus(
    authed_page, seeded_server, theme, width
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 900})
    page.emulate_media(reduced_motion="reduce")
    SettingsPage(page, seeded_server).goto("metadata")
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    card = page.get_by_test_id("metadata-source-priority")
    order = card.get_by_test_id("metadata-order-global")
    first = order.locator("[data-source-label]").first.inner_text()
    order.locator('[data-order-direction="down"]').first.press("Enter")
    order.get_by_role("button", name=f"Move {first} up", exact=True).press("Enter")
    expect(order.get_by_role("button", name=f"Move {first} down", exact=True)).to_be_focused()
    card.get_by_text("Advanced domain priorities", exact=True).click()
    card.get_by_label("Use a separate order for Artwork").check()
    assert card.evaluate("element => element.scrollWidth <= element.clientWidth + 1")
    assert_no_axe_violations(
        page,
        name=f"metadata-priority-{theme}-{width}",
        include=["[data-testid='metadata-source-priority']"],
    )
    card.screenshot(
        path=f"test-results/metadata-priority-{theme}-{width}.png", animations="disabled"
    )
