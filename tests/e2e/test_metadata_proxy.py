"""Metadata settings control the API and artwork route without exposing saved secrets."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from playwright.sync_api import expect

from tests.e2e.pages.settings import SettingsPage

pytestmark = pytest.mark.e2e


def test_metadata_proxy_settings(authed_page, seeded_server):
    page = authed_page
    SettingsPage(page, seeded_server).goto("metadata")
    card = page.get_by_test_id("metadata-proxy")
    toggle = card.get_by_role("switch", name="Enable proxy")
    expect(toggle).not_to_be_checked()
    toggle.click()
    expect(card.get_by_role("switch", name="LOCG (experimental)")).to_have_count(0)
    response = page.request.put(
        seeded_server + "/api/v1/config/metadata-proxy",
        data={"enabled": True, "host": "proxy.test", "locg": True},
        headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
    )
    assert response.status == 422
    card.get_by_label("Proxy host").fill("proxy.test")
    card.get_by_label("Proxy port").fill("3128")
    card.get_by_test_id("metadata-proxy-scheme").click()
    page.get_by_role("option", name="SOCKS5").click()
    card.get_by_label("Proxy username").fill("synthetic-user")
    card.get_by_label("Proxy password").fill("synthetic-password")
    card.get_by_role("switch", name="Metron").click()
    page.route(
        "**/config/metadata-proxy/test",
        lambda route: route.fulfill(json={"message": "Proxy connection succeeded."}),
    )
    card.get_by_role("button", name="Test connection").click()
    expect(card.get_by_role("status")).to_contain_text("succeeded")
    try:
        card.get_by_role("button", name="Save proxy").click()
        expect(card.get_by_role("status")).to_contain_text("saved")
        page.reload()
        expect(toggle).to_be_checked()
        expect(card.get_by_role("switch", name="Metron")).to_be_checked()
        expect(card.get_by_role("switch", name="GCD API")).not_to_be_checked()
        expect(card.get_by_role("switch", name="Comic Vine")).not_to_be_checked()
        expect(card.get_by_test_id("metadata-proxy-scheme")).to_contain_text("SOCKS5")
        expect(card.get_by_label("Proxy password")).to_have_value("")
        assert "synthetic-password" not in page.content()
        toggle.click()
        card.get_by_role("button", name="Save proxy").click()
        expect(card.get_by_role("status")).to_contain_text("saved")
        page.reload()
        expect(toggle).not_to_be_checked()
    finally:
        page.unroute_all(behavior="ignoreErrors")
        response = page.request.put(
            seeded_server + "/api/v1/config/metadata-proxy",
            data={"clear_credentials": True},
            headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
        )
        assert response.ok


def test_locg_diagnostics_follow_saved_route(authed_page, seeded_server, monkeypatch):
    from pullbox.api.v1 import locg_links
    from pullbox.providers.metadata.locg import LocgDiscovery
    from pullbox.services.locg_budget import ArtworkUsage, Budget

    store = AsyncMock()
    store.diagnostics.return_value = Budget(attempts=[])
    store.artwork.diagnostics.return_value = ArtworkUsage()
    discovery = LocgDiscovery(AsyncMock(), store=store)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    page = authed_page
    SettingsPage(page, seeded_server).goto("metadata")
    diagnostics = page.get_by_test_id("locg-diagnostics")
    route = page.get_by_test_id("locg-trawl")
    toggle = route.get_by_role("switch", name="Route LOCG through TRAWL")
    save = route.get_by_role("button", name="Save route")
    try:
        toggle.click()
        save.click()
        expect(route.get_by_role("status")).to_contain_text("now routes through TRAWL")
        enabled = diagnostics.get_by_text("Enabled via TRAWL", exact=True)
        expect(enabled).to_be_visible()
        page.reload()
        expect(enabled).to_be_visible()
        diagnostics.get_by_role("link", name="Configure proxy").click()
        expect(route).to_be_in_viewport()
        store.diagnostics.return_value = Budget(attempts=[], hold="a" * 32, last_status=403)
        page.reload()
        expect(diagnostics.get_by_text("Live lookups paused")).to_be_visible()
        expect(enabled).not_to_be_visible()
        page.route("**/metadata/locg/resume", lambda route: route.fulfill(json={"resumed": True}))
        diagnostics.get_by_role("checkbox", name="I confirmed access is restored").check()
        diagnostics.get_by_role("button", name="Resume LOCG").click()
        expect(enabled).to_be_visible()
        toggle.click()
        save.click()
        expect(diagnostics.get_by_text("Live lookups off")).to_be_visible()
        expect(enabled).not_to_be_visible()
    finally:
        response = page.request.put(
            seeded_server + "/api/v1/config/locg-trawl",
            data={"enabled": False},
            headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
        )
        assert response.ok


def test_locg_only_route_and_metadata_status(authed_page, seeded_server, monkeypatch):
    from pullbox.api.v1 import locg_links
    from pullbox.providers.metadata.locg import LocgDiscovery
    from pullbox.services.locg_budget import ArtworkUsage, Budget

    reader, store = AsyncMock(), AsyncMock()
    store.diagnostics.return_value = Budget(attempts=[])
    store.artwork.diagnostics.return_value = ArtworkUsage()
    discovery = LocgDiscovery(reader, store=store)
    monkeypatch.setattr(locg_links, "get_discovery", lambda request: discovery)
    page = authed_page
    settings = SettingsPage(page, seeded_server)
    settings.goto("metadata")
    diagnostics = page.get_by_test_id("locg-diagnostics")
    expect(diagnostics).to_contain_text("Live lookups off")
    expect(diagnostics).to_contain_text("24 hours")
    expect(diagnostics).to_contain_text("30 seconds")
    expect(diagnostics).to_contain_text("2 seconds apart")
    expect(diagnostics).to_contain_text("30 days")
    diagnostics.get_by_role("link", name="Configure proxy").click()
    proxy = page.get_by_test_id("metadata-proxy")
    expect(proxy).to_be_in_viewport()
    proxy.get_by_role("switch", name="Enable proxy").click()
    proxy.get_by_label("Proxy host").fill("proxy.test")
    locg = proxy.get_by_role("switch", name="LOCG (experimental)")
    expect(locg).not_to_be_checked()
    save = proxy.get_by_role("button", name="Save proxy")
    expect(save).to_be_disabled()
    locg.click()
    try:
        save.click()
        expect(proxy.get_by_role("status")).to_contain_text("saved")
        expect(diagnostics.get_by_text("Enabled via metadata proxy")).to_be_visible()
        settings.goto("metadata")
        expect(diagnostics).to_contain_text("Enabled via metadata proxy")
        store.diagnostics.return_value = Budget(
            attempts=[datetime.now(UTC)] * 60, total=60, cache_hits=9
        )
        page.reload()
        expect(diagnostics).to_contain_text("60 of 60 requests")
        expect(diagnostics).to_contain_text("60 requests and 9 cache hits")
        expect(diagnostics).to_contain_text("Waiting for the next request window")
        expect(diagnostics.get_by_role("button", name="Resume LOCG")).to_have_count(0)
        diagnostics.get_by_role("link", name="Configure proxy").click()
        expect(locg).to_be_checked()
        locg.click()
        proxy.get_by_role("switch", name="Metron").click()
        save.click()
        expect(proxy.get_by_role("status")).to_contain_text("saved")
        settings.goto("metadata")
        expect(diagnostics).to_contain_text("Live lookups off")
        assert not reader.mock_calls
    finally:
        response = page.request.put(
            seeded_server + "/api/v1/config/metadata-proxy",
            data={"clear_credentials": True, "locg": False},
            headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
        )
        assert response.ok
