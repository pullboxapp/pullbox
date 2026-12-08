"""GCD Settings distinguishes the mounted dump, saved validation, and editable path."""

import asyncio
import hashlib
from threading import Event

import pytest
from playwright.sync_api import expect
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.api.v1 import metadata_sources
from tests.api.test_gcd_local import gcd_dump
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.pages.settings import SettingsPage

pytestmark = pytest.mark.e2e


def test_gcd_save_commits_before_the_catalog_card_refreshes(
    authed_page, seeded_server, tmp_path, monkeypatch
):
    committed = Event()
    activate = metadata_sources.activate_validated_candidate
    commit = AsyncSession.commit

    async def mark_activation(session, *args, **kwargs):
        await activate(session, *args, **kwargs)
        session.info["test_gcd_activation_pending_commit"] = True

    async def delay_activation_commit(session):
        if not session.info.pop("test_gcd_activation_pending_commit", False):
            await commit(session)
            return
        # Let a post-response commit lose the race with the browser's catalog read.
        await asyncio.sleep(1)
        await commit(session)
        committed.set()

    monkeypatch.setattr(metadata_sources, "activate_validated_candidate", mark_activation)
    monkeypatch.setattr(AsyncSession, "commit", delay_activation_commit)
    path = gcd_dump(tmp_path / "first.db")
    page = authed_page
    SettingsPage(page, seeded_server).goto("metadata")
    card = page.get_by_test_id("gcd-local-access")
    card.get_by_label("GCD SQLite database", exact=True).fill(str(path))
    with page.expect_response("**/api/v1/metadata/sources/gcd_local") as saved:
        card.get_by_role("button", name="Validate and enable GCD").click()
    assert saved.value.ok
    assert committed.is_set(), "Save reported success before the catalog commit"
    expect(card.get_by_role("group", name="Last validated catalog")).to_contain_text(path.name)


def test_saved_catalog_survives_invalid_candidate_and_reports_missing_mount(
    authed_page, seeded_server, tmp_path
):
    page = authed_page
    page.set_viewport_size({"width": 360, "height": 850})
    first, second = (gcd_dump(tmp_path / name) for name in ("first.db", "second.db"))
    SettingsPage(page, seeded_server).goto("metadata")
    card = page.get_by_test_id("gcd-local-access")
    expect(card.get_by_role("link", name="Grand Comics Database", exact=True)).to_have_attribute(
        "href", "https://www.comics.org/"
    )
    expect(card.get_by_role("link", name="CC BY-SA 4.0", exact=True)).to_have_attribute(
        "href", "https://creativecommons.org/licenses/by-sa/4.0/"
    )
    expect(card).to_contain_text("The local dump does not include cover images.")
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
    expect(current).to_contain_text(hashlib.sha256(second.read_bytes()).hexdigest())
    expect(current).to_contain_text(
        page.evaluate("size => _pb.formatBytes(size)", second.stat().st_size)
    )
    for label in ("Last validated:", "File modified at validation:"):
        value = (
            current.locator("dl div").filter(has=page.get_by_text(label, exact=True)).locator("dd")
        )
        expect(value).not_to_have_text("")
        expect(value).not_to_have_text("Invalid Date")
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


def test_refresh_catalog_status_preserves_the_unsaved_replacement(
    authed_page, seeded_server, tmp_path
):
    page = authed_page
    mount = tmp_path / "mount"
    mount.mkdir()
    active, draft = gcd_dump(mount / "active.db"), gcd_dump(tmp_path / "replacement.db")
    SettingsPage(page, seeded_server).goto("metadata")
    card = page.get_by_test_id("gcd-local-access")
    field = card.get_by_label("GCD SQLite database", exact=True)
    field.fill(str(active))
    card.get_by_role("button", name="Validate and enable GCD").click()
    current = card.get_by_role("group", name="Last validated catalog")
    expect(current).to_contain_text(active.name)
    expect(current).to_contain_text("File matches")
    history_url = seeded_server + "/api/v1/metadata/sources/gcd_local/catalogs"
    original = page.request.get(history_url).json()
    field.fill(str(draft))
    moved = mount.rename(tmp_path / "detached")
    calls = []
    page.on(
        "request",
        lambda r: calls.append((r.method, r.url)) if "/metadata/sources" in r.url else None,
    )
    refresh = card.get_by_role("button", name="Refresh catalog status")
    page.route(history_url, lambda route: route.fulfill(status=503, body="unavailable"))
    refresh.click(timeout=3000)
    expect(card).to_contain_text("Catalog details unavailable")
    expect(field).to_have_value(str(draft))
    page.unroute(history_url)
    refresh.click()
    expect(current).to_contain_text("File missing")
    moved.rename(mount)
    refresh.click()
    expect(current).to_contain_text("File matches")
    expect(field).to_have_value(str(draft))
    active.touch()
    refresh.click()
    expect(current).to_contain_text("File changed since validation")
    expect(field).to_have_value(str(draft))
    assert calls == [("GET", history_url)] * 4
    saved = page.request.get(history_url).json()
    assert saved == {**original, "current": {**original["current"], "file_state": "changed"}}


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
