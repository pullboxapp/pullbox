"""The reconciliation preview is usable without automatic writes or provider calls."""

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.models import Publisher
from tests.e2e.accessibility import assert_no_axe_violations
from tests.fixtures.publisher_reconciliation import entry

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("width,theme", [(1280, "light"), (320, "dark")])
def test_reconcile_publishers(authed_page, seeded_server, width, theme, monkeypatch):
    from pullbox.services import publisher_relationships as relationships

    async def compare(session):
        return relationships.Report(
            3,
            (
                relationships.Relationship(
                    10,
                    "Tim Ginger",
                    "Top Shelf",
                    "Top Shelf",
                    "IDW",
                    "IDW Publishing",
                    "Top Shelf Productions",
                ),
                relationships.Relationship(
                    11,
                    "John Carpenter's Tales of Science Fiction: Vortex 2.0",
                    "Storm King Comics",
                    "Storm King Comics",
                    "Storm King Productions",
                    "Storm King Productions",
                    "Storm King Comics",
                    "Check this label.",
                ),
            ),
        )

    monkeypatch.setattr(relationships, "preview", compare)
    applied = []

    async def apply(session, user_id, confirmation, selected):
        applied.append(selected)
        return len(selected)

    monkeypatch.setattr(relationships, "apply", apply)

    async def seed():
        async with get_session_factory().begin() as db:
            source = Publisher(name="Zenescope")
            db.add(source)
            await db.flush()
            await entry(db, source, "Grimm Tales of Terror")

    seeded_server.run_on_server(seed())
    page = authed_page
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{seeded_server}/utilities")
    page.get_by_test_id("utilities-overview-card-reconcile-metadata").click()
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    panel = page.locator("#reconcile-metadata")
    expect(panel.get_by_role("link", name="Tim Ginger")).to_have_attribute("href", "/series/10")
    expect(panel.get_by_text("Needs review", exact=True)).to_be_visible()
    button = panel.get_by_role("button", name="Apply selected", exact=True)
    form = panel.locator("form[action$='/relationships']")
    confirm = form.get_by_role("button", name="Apply selected relationships")
    expect(confirm).to_be_disabled()
    expect(form.get_by_role("checkbox")).to_have_count(1)
    form.get_by_role("button", name="Select verified").click()
    expect(form.get_by_role("checkbox", name="Tim Ginger")).to_be_checked()
    expect(confirm).to_be_enabled()
    expect(button).to_be_disabled()
    form.get_by_role("button", name="Clear selection").click()
    expect(confirm).to_be_disabled()
    expect(button).to_be_disabled()
    panel.get_by_role("button", name="Select all").click()
    expect(button).to_be_enabled()
    panel.locator("form[action$='/reconcile-metadata']").get_by_role(
        "button", name="Clear selection"
    ).click()
    expect(button).to_be_disabled()
    panel.get_by_role("checkbox", name="Zenescope to Zenescope Entertainment").check()
    expect(panel.get_by_text("Grimm Tales of Terror", exact=True)).to_be_visible()
    assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    notice = panel.get_by_role("status")
    assert_no_axe_violations(page, name=f"reconcile-{theme}", include=["#reconcile-metadata"])
    button.click()
    expect(notice).to_contain_text("Updated 1 record.")
    expect(panel.get_by_role("link", name="Tim Ginger")).to_be_visible()
    page.reload()
    expect(panel.get_by_text("Grimm Tales of Terror", exact=True)).to_have_count(0)
    assert not applied
    form.get_by_role("checkbox", name="Tim Ginger").check()
    confirm.click()
    expect(notice).to_contain_text("Updated 1 publisher relationship.")
    assert applied == [[10]]
    expect(panel.get_by_text("Needs review", exact=True)).to_be_visible()
    expect(confirm).to_be_disabled()
    assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
