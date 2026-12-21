"""The reconciliation preview is usable without automatic writes or provider calls."""

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.models import Imprint, Issue, Publisher, Series
from tests.e2e.accessibility import assert_no_axe_violations
from tests.fixtures.publisher_reconciliation import entry, imprint_snapshot

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def imprint_records(seeded_server):
    async def seed():
        async with get_session_factory().begin() as db:
            archaia = Publisher(name="Archaia")
            dc = Publisher(name="DC")
            db.add_all([archaia, dc])
            await db.flush()
            vertigo = Imprint(name="Vertigo Comics", publisher_id=dc.id)
            db.add(vertigo)
            await db.flush()
            series = Series(title="Persephone", sort_title="Persephone", publisher_id=archaia.id)
            hearts = Series(
                title="Bleeding Hearts",
                sort_title="Bleeding Hearts",
                publisher_id=dc.id,
                imprint_id=vertigo.id,
            )
            db.add_all([series, hearts])
            await db.flush()
            issue = Issue(series_id=series.id, issue_number=1)
            db.add(issue)
            await db.flush()
            await imprint_snapshot(db, hearts, vertigo.name)
            await imprint_snapshot(db, issue, "BOOM! - Archaia")
            return series.id, issue.id

    return seeded_server.run_on_server(seed())


@pytest.mark.parametrize("width,theme", [(1280, "light"), (320, "dark")])
def test_reconcile_publishers(
    authed_page, seeded_server, imprint_records, width, theme, monkeypatch
):
    from pullbox.services import publisher_relationships as relationships

    sid, iid = imprint_records

    async def compare(session):
        return relationships.Report(
            4,
            (
                relationships.Relationship(
                    sid,
                    "Persephone",
                    "Archaia",
                    "Archaia",
                    "Boom! Studios",
                    "BOOM! Studios",
                    "Archaia",
                ),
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
                    None,
                    "Check this label.",
                ),
                relationships.Relationship(
                    12,
                    "John Carpenter's Tales of Science Fiction: The Envoy",
                    "Storm King Comics",
                    "Storm King Comics",
                    "Storm King Productions",
                    "Storm King Productions",
                    None,
                    brands=("Storm King Comics Ten Year Anniversary",),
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
    expect(form.get_by_role("checkbox")).to_have_count(3)
    imprints = panel.locator("#imprint-preview")
    expect(imprints.get_by_role("link", name="Persephone #1")).to_have_attribute(
        "href", f"/issues/{iid}"
    )
    expect(imprints).to_contain_text("Publisher change first")
    expect(imprints).to_contain_text("BOOM! Studios / Archaia")
    expect(imprints).to_contain_text("Spelling only")
    expect(imprints.locator("input, button, form")).to_have_count(0)
    brand = form.get_by_role("listitem").filter(has_text="The Envoy")
    expect(brand).to_contain_text("Cover brand: Storm King Comics Ten Year Anniversary")
    expect(brand).to_contain_text("Imprint: None")
    expect(brand).to_contain_text("Proposed publisher: Storm King Productions")
    expect(brand).not_to_contain_text("confirms this imprint")
    form.get_by_role("button", name="Select verified").click()
    expect(form.get_by_role("checkbox", name="Tim Ginger")).to_be_checked()
    expect(brand.get_by_role("checkbox")).to_be_checked()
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
    brand.get_by_role("checkbox").check()
    confirm.click()
    expect(notice).to_contain_text("Updated 1 publisher relationship.")
    assert applied == [[12]]
    expect(panel.get_by_text("Needs review", exact=True)).to_be_visible()
    expect(confirm).to_be_disabled()
    assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
