"""Metadata settings timestamps follow the saved UI display preferences."""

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


@pytest.mark.parametrize(
    "zone,pattern,clock,seconds,zone_label,deadline",
    [
        ("Pacific/Honolulu", "DD/MM/YYYY", "12h", "true", "false", "14/01/2099, 03:02:03 PM"),
        ("UTC", "YYYY-MM-DD", "24h", "false", "true", "2099-01-15, 01:02 UTC"),
    ],
)
def test_api_hold_and_deferred_dates_use_display_settings(
    authed_page, seeded_server, monkeypatch, zone, pattern, clock, seconds, zone_label, deadline
):
    monkeypatch.delenv("TZ", raising=False)
    page = authed_page
    settings = SettingsPage(page, seeded_server)
    settings.goto("ui")
    assert page.request.put(
        f"{seeded_server}/api/v1/config",
        data={
            "values": {
                "display.timezone": zone,
                "display.date_format": pattern,
                "display.time_format": clock,
                "display.show_seconds": seconds,
                "display.show_timezone": zone_label,
                "display.show_ampm": "true",
            }
        },
        headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
    ).ok
    sources = page.request.get(f"{seeded_server}/api/v1/metadata/sources").json()
    providers = ("comicvine_api", "metron_api", "gcd_api_v2")
    stamp = "2099-01-15T01:02:03Z"
    for item in sources:
        if item["source"] in providers:
            item.update(
                enabled=True,
                availability=None,
                deferred_work=1,
                account={"status": "rate_limited", "retry_at": stamp},
            )
    page.route("**/api/v1/metadata/sources", lambda route: route.fulfill(json=sources))
    rows = [
        {
            "id": i,
            "series_id": i,
            "series_title": f"Waiting series {i}",
            "source": source,
            "task_id": "refresh_metadata",
            "state": "waiting",
            "retry_at": stamp,
        }
        for i, source in enumerate(providers, 1)
    ]
    page.route(
        "**/api/v1/metadata/retries?**",
        lambda route: route.fulfill(
            json={
                "items": rows,
                "total": 3,
                "offset": 0,
                "limit": 10,
                "has_more": False,
            }
        ),
    )
    settings.goto("metadata")
    health = page.get_by_test_id("metadata-source-health")
    health.get_by_role("button", name="Refresh status").click()
    health.get_by_role("button", name="View all deferred work").click()
    details = page.get_by_test_id("metadata-deferred-work")
    expect(details.get_by_text(f"Waiting until {deadline}", exact=True)).to_have_count(3)
    expect(
        health.get_by_text(
            f"Requests can resume after {deadline}. Other sources can still run.", exact=True
        )
    ).to_have_count(3)
