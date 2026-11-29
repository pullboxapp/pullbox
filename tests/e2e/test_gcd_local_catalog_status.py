"""GCD Settings distinguishes the mounted dump, saved validation, and editable path."""

import hashlib

import pytest
from playwright.sync_api import expect

from tests.api.test_gcd_local import gcd_dump
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.pages.settings import SettingsPage

pytestmark = pytest.mark.e2e


def test_saved_catalog_survives_invalid_candidate_and_reports_missing_mount(
    authed_page, seeded_server, tmp_path
):
    page = authed_page
    page.set_viewport_size({"width": 360, "height": 850})
    first, second = (gcd_dump(tmp_path / name) for name in ("first.db", "second.db"))
    SettingsPage(page, seeded_server).goto("metadata")
    card = page.get_by_test_id("gcd-local-access")
    field = card.get_by_label("GCD SQLite database", exact=True)
    validate = card.get_by_role("button", name="Validate and enable GCD")
    current = card.get_by_role("group", name="Last validated catalog")
    previous = card.get_by_role("group", name="Previous catalog")
    for path in (first, second, second):
        field.fill(str(path))
        with page.expect_response("**/api/v1/metadata/sources/gcd_local") as saved:
            validate.click()
        assert saved.value.ok
        expect(current).to_contain_text(path.name)
    expect(previous).to_contain_text(first.name)
    expect(current).to_contain_text(hashlib.sha256(second.read_bytes()).hexdigest()[:12])
    expect(current).to_contain_text("File matches")
    field.fill(str(tmp_path / "not-a-dump.db"))
    restore = previous.get_by_role("button", name="Restore previous catalog")
    expect(restore).to_be_disabled()
    validate.click()
    expect(card.get_by_role("alert")).to_contain_text("cannot be read")
    expect(current).to_contain_text(second.name)
    expect(previous).to_contain_text(first.name)
    second.unlink()
    page.reload()
    expect(current).to_contain_text("File missing")
    expect(previous).to_contain_text("File matches")
    assert current.evaluate("el => el.scrollWidth <= el.clientWidth + 1")
    assert_no_axe_violations(
        page, name="gcd-local-catalog-status", include=["[data-testid='gcd-local-access']"]
    )
    # Another operator disables GCD after this page reviewed the saved dump.
    sources = page.request.get(seeded_server + "/api/v1/metadata/sources").json()
    policy = next(row for row in sources if row["source"] == "gcd_local")
    disabled = page.request.put(
        seeded_server + "/api/v1/metadata/sources/gcd_local",
        headers={"X-CSRF-Token": page.evaluate("readCsrfTokenFromBody()")},
        data={
            "revision": policy["revision"],
            "enabled": False,
            "priority": policy["priority"],
            "domain_priorities": policy["domain_priorities"],
            "settings": policy["settings"],
        },
    )
    assert disabled.ok
    restore.click()
    expect(card.get_by_role("alert")).to_contain_text("Load saved GCD settings")
    expect(field).to_have_value(str(second))
    # Re-enable the same current path and remove it again to exercise actual recovery.
    gcd_dump(second)
    page.reload()
    validate.click()
    expect(card.get_by_role("status")).to_contain_text("GCD is enabled")
    second.unlink()
    page.reload()
    expect(current).to_contain_text("File missing")
    restore.click(timeout=3000)
    expect(card.get_by_role("status")).to_contain_text("Previous catalog restored")
    expect(field).to_have_value(str(first))
    page.reload()
    expect(current).to_contain_text(first.name)
    expect(previous).to_contain_text("File missing")
    expect(restore).not_to_be_visible()


def test_replace_missing_catalog_then_restore_last_working_file(
    authed_page, seeded_server, tmp_path
):
    page = authed_page
    SettingsPage(page, seeded_server).goto("metadata")
    card = page.get_by_test_id("gcd-local-access")
    field = card.get_by_label("GCD SQLite database", exact=True)
    validate = card.get_by_role("button", name="Validate and enable GCD")
    current = card.get_by_role("group", name="Last validated catalog")
    previous = card.get_by_role("group", name="Previous catalog")
    first, second, third = (gcd_dump(tmp_path / n) for n in ("A.db", "B.db", "C.db"))
    for path in (first, second, third):
        if path == third:
            second.unlink()
        field.fill(str(path))
        validate.click()
        expect(current).to_contain_text(path.name)
    page.reload()
    expect(previous).to_contain_text(first.name)
    previous.get_by_role("button", name="Restore previous catalog").click()
    expect(current).to_contain_text(first.name)
    expect(previous).to_contain_text(third.name)
    expect(field).to_have_value(str(first))
