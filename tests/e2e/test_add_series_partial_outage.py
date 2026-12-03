"""An unavailable account cannot block adding a healthy provider's series."""

import sqlite3
from contextlib import closing

import httpx
import pytest
from playwright.sync_api import expect

from pullbox.providers.metadata import sources
from tests.api.test_gcd_local import gcd_dump
from tests.e2e.test_metron_settings import TOKEN, save_metron
from tests.e2e.test_series_link_cooldown import provider_clock as provider_clock
from tests.e2e.whats_new_upgrade import legacy_snapshot
from tests.e2e.whats_new_upgrade import seeded_server as seeded_server
from tests.e2e.whats_new_upgrade import upgraded_library as upgraded_library
from tests.unit.test_metron_source import envelope, series_row, source

pytestmark = pytest.mark.e2e


def test_add_gcd_series_while_metron_times_out(
    authed_page, upgraded_library, tmp_path, monkeypatch, provider_clock
):
    page = authed_page
    url, (database, folder, original) = upgraded_library
    with closing(sqlite3.connect(database)) as db, db:
        db.execute(
            "UPDATE library_roots SET is_default_managed_destination=1, allow_managed_writes=1 WHERE id=1"
        )
    catalog = gcd_dump(tmp_path / "catalog.db")
    queries = []

    def upstream(request):
        assert request.url.path == "/api/series/"
        queries.append(request.url.params["name"])
        if len(queries) == 1:
            raise httpx.ReadTimeout("private transport diagnostic", request=request)
        row = {
            **series_row(2999),
            "series": "Swamp Thing (1985)",
            "year_began": 1985,
            "gcd_id": None,
            "cv_id": None,
        }
        return httpx.Response(200, json=envelope([row]))

    monkeypatch.setattr(sources, "_metron", lambda _: source(upstream))
    page.goto(url + "/settings?tab=metadata")
    settings = page.get_by_test_id("metron-access")
    settings.get_by_label("Enable Metron").check()
    settings.get_by_label("Metron API token", exact=True).fill(TOKEN)
    save_metron(page)
    gcd = page.get_by_test_id("gcd-local-access")
    gcd.get_by_label("GCD SQLite database", exact=True).fill(str(catalog))
    gcd.get_by_role("button", name="Validate and enable GCD").click()
    expect(gcd.get_by_role("status")).to_contain_text("GCD is enabled")

    page.goto(url + "/series/add?q=Swamp+Thing")
    notices = page.get_by_test_id("add-series-source-outcomes")
    expect(notices).to_contain_text("timed out", use_inner_text=True)
    first_notice = notices.inner_text()
    card = page.get_by_test_id("add-series-result-card")
    expect(card).to_have_count(1)
    with page.expect_response("**/api/v1/metadata/series/preview") as preview:
        card.get_by_role("button", name="Add", exact=True).click()
    assert preview.value.json()["source"] == "gcd_local"
    dialog = page.get_by_test_id("add-series-dialog")
    expect(dialog.locator(".add-series-modal-subtitle")).to_contain_text("3 issues")
    with page.expect_response("**/api/v1/series") as saved:
        dialog.get_by_role("button", name="Add series", exact=True).click()
    assert saved.value.status == 201, saved.value.text()
    record = saved.value.json()
    expect(card.get_by_test_id("add-series-existing-title-link")).to_have_attribute(
        "href", f"/series/{record['id']}"
    )
    assert queries == ["Swamp Thing"]
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as db:
        assert db.execute(
            "SELECT identity_namespace, external_id FROM series_external_identities WHERE series_id=?",
            (record["id"],),
        ).fetchall() == [("gcd", "2999")]
        assert db.execute(
            "SELECT e.identity_namespace, e.external_id FROM issues i JOIN issue_external_identities e "
            "ON e.issue_id=i.id WHERE i.series_id=? ORDER BY e.external_id",
            (record["id"],),
        ).fetchall() == [("gcd", "10"), ("gcd", "11"), ("gcd", "12")]
    assert "private transport diagnostic" not in first_notice
    assert "GCD API:" not in first_notice
    assert "Metron: request timed out; try again in 300 seconds." in first_notice
    provider_clock.elapsed = 299
    page.reload()
    expect(notices).to_contain_text("Metron: request timed out; try again in 1 second.")
    assert queries == ["Swamp Thing"]

    provider_clock.elapsed = 301
    page.reload()
    expect(card).to_have_count(2)
    expect(notices).not_to_contain_text("Metron:")
    expect(card.get_by_test_id("add-series-existing-title-link")).to_have_count(1)
    expect(card.get_by_role("button", name="Add", exact=True)).to_have_attribute(
        "data-series-source", "metron_api"
    )
    assert queries == ["Swamp Thing"] * 2
    page.goto(url + "/series/add?q=Swamp+Thing&source=gcd_api_v2")
    expect(notices).to_contain_text("GCD API: disabled by a deployment setting")
    assert legacy_snapshot(database, folder) == original
