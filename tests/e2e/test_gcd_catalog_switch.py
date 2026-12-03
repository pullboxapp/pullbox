"""A second Add Series tab keeps the old catalog until a replacement is accepted."""

import asyncio
import hashlib
import sqlite3
from contextlib import closing
from threading import Event

import pytest
from playwright.sync_api import expect

from pullbox.api.v1 import metadata_sources
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from tests.api.test_gcd_local import gcd_dump
from tests.e2e.pages.settings import SettingsPage

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("outcome", ["cancel", "changed", "success"])
def test_search_during_catalog_replacement(
    authed_page, seeded_server, tmp_path, monkeypatch, outcome
):
    page = authed_page
    active, candidate = (gcd_dump(tmp_path / name) for name in ("active.db", "candidate.db"))
    with closing(sqlite3.connect(candidate)) as db, db:
        db.execute(
            "UPDATE gcd_series SET name='Swamp Thing Revised', sort_name='Swamp Thing Revised' WHERE id=2999"
        )
    hashes = [hashlib.sha256(p.read_bytes()).digest() for p in (active, candidate)]
    SettingsPage(page, seeded_server).goto("metadata")
    card = page.get_by_test_id("gcd-local-access")
    path = card.get_by_label("GCD SQLite database", exact=True)
    validate = card.get_by_role("button", name="Validate and enable GCD")
    path.fill(str(active))
    validate.click()
    expect(card.get_by_role("status")).to_contain_text("GCD is enabled")
    status_url = seeded_server + "/api/v1/metadata/sources/gcd_local/catalogs"
    old = page.request.get(status_url).json()
    started, release, finished = Event(), Event(), Event()
    check, save = GcdLocalSource.check, metadata_sources._save_source

    async def hold_candidate(source):
        await check(source)
        if source.snapshot.path == str(candidate):
            started.set()
            assert await asyncio.to_thread(release.wait, 20)

    async def observe_save(*args, **kwargs):
        try:
            return await save(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(GcdLocalSource, "check", hold_candidate)
    monkeypatch.setattr(metadata_sources, "_save_source", observe_save)
    search = page.context.new_page()
    url = seeded_server + "/series/add?q=Swamp+Thing&source=gcd_local"
    title = search.get_by_test_id("add-series-result-title")
    try:
        search.goto(url)
        expect(title).to_have_text("Swamp Thing (1985)")
        path.fill(str(candidate))
        validate.click()
        assert started.wait(5), "candidate did not reach its final catalog read"
        expect(card.get_by_role("progressbar")).to_be_visible()
        search.reload()
        expect(title).to_have_text("Swamp Thing (1985)")
        assert page.request.get(status_url).json() == old
        if outcome == "cancel":
            card.get_by_role("button", name="Cancel validation").click()
            expect(card.get_by_role("alert")).to_contain_text("Validation stopped")
        elif outcome == "changed":
            candidate.touch()
        release.set()
        assert finished.wait(5), "candidate save did not finish"
        if outcome == "success":
            expect(card.get_by_role("status")).to_contain_text("GCD is enabled")
            new = page.request.get(status_url).json()
            assert new["revision"] == old["revision"] + 1
            assert (new["current"]["file_name"], new["previous"]["file_name"]) == (
                candidate.name,
                active.name,
            )
        else:
            if outcome == "changed":
                expect(card.get_by_role("alert")).to_contain_text("Validate the candidate again")
            assert page.request.get(status_url).json() == old
        search.reload()
        expect(title).to_have_text(
            "Swamp Thing Revised (1985)" if outcome == "success" else "Swamp Thing (1985)"
        )
        assert [hashlib.sha256(p.read_bytes()).digest() for p in (active, candidate)] == hashes
    finally:
        release.set()
        search.close()
