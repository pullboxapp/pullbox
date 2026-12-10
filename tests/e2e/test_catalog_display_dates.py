"""Local catalog timestamps follow the saved UI display preferences."""

import pytest
from playwright.sync_api import expect

from tests.e2e.pages.settings import SettingsPage

pytestmark = pytest.mark.e2e


def test_catalog_dates_use_saved_display_settings(authed_page, seeded_server, monkeypatch):
    monkeypatch.delenv("TZ", raising=False)
    page = authed_page
    settings = SettingsPage(page, seeded_server)
    settings.goto("ui")
    saved = page.request.put(
        f"{seeded_server}/api/v1/config",
        data={
            "values": {
                "display.timezone": "Pacific/Honolulu",
                "display.date_format": "DD/MM/YYYY",
                "display.time_format": "12h",
                "display.show_seconds": "true",
                "display.show_timezone": "false",
                "display.show_ampm": "true",
            }
        },
        headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
    )
    assert saved.ok
    catalog = {
        "phase": "current",
        "installed_version": "test",
        "source_cutoff_at": "2026-01-15T01:02:03Z",
        "last_checked_at": "2026-01-15T02:03:04Z",
    }
    page.route("**/api/v1/catalog", lambda route: route.fulfill(json=catalog))
    page.route(
        "**/api/v1/metadata/sources/gcd_local/catalogs",
        lambda route: route.fulfill(
            json={
                "current": {
                    "file_name": "gcd.db",
                    "size_bytes": 1024,
                    "file_state": "matches",
                    "validated_at": "2026-01-15T03:04:05Z",
                    "modified_at": "2026-01-15T04:05:06Z",
                },
                "previous": None,
            }
        ),
    )
    settings.goto("metadata")
    expect(page.get_by_role("status").filter(has_text="Local catalog ready")).to_contain_text(
        "Data through 14/01/2026, 03:02:03 PM"
    )
    last_checked = page.locator("dt").filter(has_text="Last checked:").locator("+ dd")
    expect(last_checked).to_have_text("14/01/2026, 04:03:04 PM")
    gcd = page.get_by_role("group", name="Last validated catalog")
    expect(gcd.locator("dt").filter(has_text="Last validated:").locator("+ dd")).to_have_text(
        "14/01/2026, 05:04:05 PM"
    )
    expect(
        gcd.locator("dt").filter(has_text="File modified at validation:").locator("+ dd")
    ).to_have_text("14/01/2026, 06:05:06 PM")

    catalog.update(source_cutoff_at=None, last_checked_at=None)
    page.reload()
    expect(last_checked).to_have_text("Not yet")
    expect(page.get_by_text("Data through", exact=False)).to_be_hidden()
