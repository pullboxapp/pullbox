"""Supplemental character review is operator-only, opt-in and read-only."""

from sqlalchemy import select

from pullbox.models import IssueAppearance
from tests.integration.metadata_identity.test_character_reconciliation import supplemental
from tests.ui.test_creator_matches import credits

pytest_plugins = ["conftest_security"]
URL = "/utilities/reconcile-metadata"


async def test_preview_is_opt_in_and_read_only(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        await credits(db, 1, ("locg",))
        await supplemental(db)
    initial = await authenticated_client.get(URL)
    assert "Preview character memberships" in initial.text
    assert "Tomorrow &lt;Part 1&gt;" not in initial.text
    response = await authenticated_client.get(URL, params={"character_page": 1})
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    panel = response.text.split('id="character-preview"', 1)[1].split("</section>", 1)[0]
    assert 'href="/issues/1"' in panel
    assert "Guest" in panel and "Story Excerpt" in panel and "Tomorrow &lt;Part 1&gt;" in panel
    assert "Text Story" in panel and "Reader" in panel and "Unknown Hero" not in panel
    assert "hx-post" not in panel and 'type="checkbox"' not in panel
    assert (await authenticated_client.get(URL + "?character_page=0")).status_code == 422
    async with sec_db() as db:
        assert len((await db.scalars(select(IssueAppearance))).all()) == 5
