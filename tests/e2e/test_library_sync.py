"""An explicit sidecar write never selects comics in the same preview."""

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from tests.e2e.accessibility import assert_no_axe_violations
from tests.integration.metadata_identity.test_library_sync import library

pytestmark = pytest.mark.e2e


def test_sync_selection(authed_page, seeded_server, tmp_path):
    path, sid, iid = seeded_server.run_on_server(library(get_session_factory(), tmp_path))
    original = path.read_bytes()
    sidecar = path.parent / "series.json"
    page = authed_page
    page.set_viewport_size({"width": 320, "height": 860})
    page.goto(f"{seeded_server}/utilities")
    page.get_by_test_id("utilities-overview-card-synchronize-metadata").click()
    panel = page.locator("#sync-results")
    panel.get_by_label("Series title").fill("Example")
    panel.get_by_role("button", name="Preview synchronization").click()
    comic = panel.locator(f'input[name="selected"][value="{iid}"]')
    series = panel.locator(f'input[name="selected"][value="{-sid}"]')
    expect(series).to_be_visible(timeout=20000)
    expect(panel).to_contain_text("Compiled series fields and verified provider IDs")
    expect(series).not_to_be_checked()
    expect(comic).not_to_be_checked()
    assert not sidecar.exists() and path.read_bytes() == original
    assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    assert_no_axe_violations(page, name="sync-preview", include=["#sync-results"])
    series.check()
    panel.get_by_role("button", name="Write selected files").click()
    expect(panel).to_contain_text("Written", timeout=20000)
    assert sidecar.exists() and path.read_bytes() == original
    page.reload()
    expect(panel).to_contain_text("Written")
    expect(comic).to_have_count(0)
