"""An Add confirmation belongs to the GCD Local catalog the user reviewed."""

import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.database import get_session_factory
from pullbox.models import Series
from tests.api.test_gcd_local import gcd_dump
from tests.e2e.conftest import _run_async_blocking, _running_live_server
from tests.e2e.pages.settings import SettingsPage

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def live_server(browser_name):
    with _running_live_server() as url:
        yield url


async def registered_titles():
    async with get_session_factory()() as session:
        return list(
            await session.scalars(select(Series.title).where(Series.title.like("Swamp Thing%")))
        )


def test_recheck_open_add_dialog_after_catalog_switch(authed_page, seeded_server, tmp_path):
    settings = authed_page
    old, new = (gcd_dump(tmp_path / name) for name in ("old.db", "new.db"))
    with closing(sqlite3.connect(old)) as db, db:
        db.execute("UPDATE gcd_issue SET number='1 [2nd Printing]' WHERE id=12")
    with closing(sqlite3.connect(new)) as db, db:
        db.execute("UPDATE gcd_series SET name='Swamp Thing Revised', issue_count=4 WHERE id=2999")
        db.execute("INSERT INTO gcd_issue VALUES (16,2999,'51','New issue',6,0,NULL,'','','',32)")

    SettingsPage(settings, seeded_server).goto("metadata")
    card = settings.get_by_test_id("gcd-local-access")

    def enable(catalog):
        card.get_by_label("GCD SQLite database", exact=True).fill(str(catalog))
        with settings.expect_response("**/api/v1/metadata/sources/gcd_local") as saved:
            card.get_by_role("button", name="Validate and enable GCD").click()
        assert saved.value.ok, saved.value.text()
        expect(card.get_by_role("status")).to_contain_text("GCD is enabled")

    enable(old)
    roots = settings.request.get(seeded_server + "/api/v1/config/library-roots").json()
    root = Path(next(r["path"] for r in roots if r["is_default_managed_destination"]))
    before = set(root.iterdir())
    search = settings.context.new_page()
    try:
        search.goto(seeded_server + "/series/add?q=Swamp+Thing&source=gcd_local")
        result = search.get_by_test_id("add-series-result-card")
        result.get_by_role("button", name="Add", exact=True).click()
        dialog = search.get_by_test_id("add-series-dialog")
        review = dialog.get_by_role("region", name="Catalog review")
        expect(review).to_contain_text("1 [2nd Printing]")
        enable(new)
        with search.expect_response("**/api/v1/series") as rejected:
            dialog.get_by_role("button", name="Add 2 supported issues").click()
        assert rejected.value.status == 409, rejected.value.text()
        expect(dialog.get_by_role("alert")).to_contain_text("Preview the series again")
        assert _run_async_blocking(registered_titles()) == []
        assert set(root.iterdir()) == before
        expect(review).to_be_hidden()
        folder = dialog.get_by_test_id("add-series-folder-preview")
        expect(folder).to_have_text("Retry the preview to confirm the folder.")
        add = dialog.get_by_role("button", name="Add series", exact=True)
        expect(add).to_be_disabled()

        dialog.get_by_role("button", name="Retry preview").click()
        expect(dialog.get_by_role("heading")).to_have_text("Swamp Thing Revised (1985)")
        expect(dialog.locator(".add-series-modal-subtitle")).to_contain_text("4 issues")
        expect(folder).to_contain_text("Swamp Thing Revised")
        expect(review).to_be_hidden()
        expect(add).to_be_enabled()
        assert _run_async_blocking(registered_titles()) == []
        with search.expect_response("**/api/v1/series") as added:
            add.click()
        assert added.value.status == 201, added.value.text()
        result.get_by_test_id("add-series-existing-title-link").click()
        table = search.get_by_test_id("series-detail-issues-table")
        for number in ("13a", "13b", "50-x", "51"):
            expect(table.get_by_role("link", name=re.compile(f"^#{number}$", re.I))).to_be_visible()
        assert _run_async_blocking(registered_titles()) == ["Swamp Thing Revised"]
    finally:
        search.close()
