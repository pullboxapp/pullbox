"""Reconciliation stages local metadata changes for explicit approval."""

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.models import Imprint, Issue, Publisher, Series
from tests.e2e.accessibility import assert_no_axe_violations
from tests.fixtures.publisher_reconciliation import entry, imprint_snapshot

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("width,theme", [(1280, "light"), (320, "dark")])
def test_character_preview(authed_page, seeded_server, monkeypatch, width, theme):
    from pullbox.services import character_reconciliation as review

    async def preview(session, *, page):
        group = review.IssueGroup(
            page,
            f"Example Annual (2026) #{page}",
            "LOCG",
            (
                review.Member("Guest", (review.Entry("Story Excerpt", "The Last Chapter"),), False),
                review.Member(
                    "Robin", (review.Entry("Text Story", "A Letter to the Editor"),), True
                ),
            ),
        )
        return review.Preview((group,), 42, 21, page)

    monkeypatch.setattr(review, "preview", preview)
    page = authed_page
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{seeded_server}/utilities/reconcile-metadata")
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    panel = page.locator("#character-preview")
    panel.get_by_role("button", name="Preview character memberships").click()
    expect(panel.get_by_role("link")).to_have_attribute("href", "/issues/1")
    expect(panel).to_contain_text("Check the character's identity")
    expect(panel.locator("form[method=post],input[type=checkbox]")).to_have_count(0)
    assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    assert_no_axe_violations(
        page, name=f"character-preview-{theme}", include=["#character-preview"]
    )
    panel.get_by_test_id("series-pagination-next").click()
    expect(panel.get_by_role("link")).to_have_attribute("href", "/issues/2")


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
            db.add(series)
            await db.flush()
            issue = Issue(series_id=series.id, issue_number=1)
            db.add(issue)
            await db.flush()
            await imprint_snapshot(db, issue, "BOOM! - Archaia")
            return series.id, issue.id, dc.id, vertigo.id

    return seeded_server.run_on_server(seed())


@pytest.mark.parametrize("width,theme", [(1280, "light"), (320, "dark")])
def test_reconcile_publishers(
    authed_page, seeded_server, imprint_records, width, theme, monkeypatch
):
    from pullbox.services import publisher_relationships as relationships

    sid, iid, publisher_id, imprint_id = imprint_records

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
                    10010,
                    "Tim Ginger",
                    "Top Shelf",
                    "Top Shelf",
                    "IDW",
                    "IDW Publishing",
                    "Top Shelf Productions",
                ),
                relationships.Relationship(
                    10011,
                    "John Carpenter's Tales of Science Fiction: Vortex 2.0",
                    "Storm King Comics",
                    "Storm King Comics",
                    "Storm King Productions",
                    "Storm King Productions",
                    None,
                    "Check this label.",
                ),
                relationships.Relationship(
                    10012,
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
            hearts = Series(
                title="Bleeding Hearts",
                sort_title="Bleeding Hearts",
                publisher_id=publisher_id,
                imprint_id=imprint_id,
            )
            db.add_all([source, hearts])
            await db.flush()
            await imprint_snapshot(db, hearts, "Vertigo Comics")
            await entry(db, source, "Grimm Tales of Terror")

    seeded_server.run_on_server(seed())
    page = authed_page
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{seeded_server}/utilities")
    page.get_by_test_id("utilities-overview-card-reconcile-metadata").click()
    page.get_by_role("link", name="Preview publishers and imprints").click()
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    panel = page.locator("#reconcile-metadata")
    expect(panel.get_by_role("link", name="Tim Ginger")).to_have_attribute("href", "/series/10010")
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
    imprint_button = imprints.get_by_role("button", name="Apply selected imprints")
    expect(imprint_button).to_be_disabled()
    expect(imprints.get_by_role("checkbox")).to_have_count(1)
    expect(imprints.get_by_role("checkbox", name="Series: Bleeding Hearts")).to_be_visible()
    imprints.get_by_role("button", name="Select ready imprints").click()
    expect(imprint_button).to_be_enabled()
    expect(button).to_be_disabled()
    expect(confirm).to_be_disabled()
    imprints.get_by_role("button", name="Clear selection").click()
    expect(imprint_button).to_be_disabled()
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
    assert applied == [[10012]]
    expect(panel.get_by_text("Needs review", exact=True)).to_be_visible()
    expect(confirm).to_be_disabled()
    assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    imprints.get_by_role("checkbox", name="Series: Bleeding Hearts").check()
    imprint_button.click()
    expect(notice).to_contain_text("Updated 1 imprint. No files were changed.")
    expect(imprints).not_to_contain_text("Bleeding Hearts")
    expect(imprints).to_contain_text("Publisher change first")
    expect(imprints.locator("input, button, form")).to_have_count(0)
    assert applied == [[10012]]


@pytest.mark.parametrize(
    "width,theme,source,name",
    [
        (1280, "light", "Ablaze", "Ablaze Publishing"),
        (320, "dark", "Action Lab", "Action Lab Comics"),
    ],
)
def test_confirm_locked_spelling_separately(authed_page, seeded_server, width, theme, source, name):
    async def seed():
        async with get_session_factory().begin() as db:
            locked = Publisher(name=source)
            ordinary = Publisher(name="Aspen" if width == 1280 else "AfterShock")
            db.add_all([locked, ordinary])
            await db.flush()
            await entry(db, locked, "Locked example", locked=True)
            await entry(db, locked, "Shared arc", arc=True)
            await entry(db, ordinary, f"Independent {source}")

    seeded_server.run_on_server(seed())
    page = authed_page
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{seeded_server}/utilities/reconcile-metadata")
    page.get_by_role("link", name="Preview publishers and imprints").click()
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    panel = page.locator("#reconcile-metadata")
    form = panel.get_by_role("form", name=f"Standardize {source} to {name}?")
    expect(form.get_by_role("link", name="Locked example")).to_be_visible()
    expect(form).to_contain_text("1 series and 1 Story Arc")
    confirm = form.get_by_role("button", name="Confirm spelling change")
    panel.get_by_role("button", name="Select all").click()
    expect(panel.get_by_role("button", name="Apply selected", exact=True)).to_be_enabled()
    expect(form.get_by_role("checkbox")).not_to_be_checked()
    expect(confirm).to_be_disabled()
    assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    assert_no_axe_violations(page, name=f"spelling-{theme}", include=["#reconcile-metadata"])
    form.get_by_role("checkbox").check()
    confirm.click()
    expect(panel.get_by_role("status")).to_contain_text("Updated 2 records.")
    expect(form).to_have_count(0)
    expect(panel.get_by_text(f"Independent {source}", exact=True)).to_be_visible()


@pytest.mark.parametrize("width,theme", [(1280, "light"), (320, "dark")])
def test_preview_publications(authed_page, seeded_server, imprint_records, width, theme):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{seeded_server}/utilities/reconcile-metadata")
    panel = page.locator("#publication-preview")
    panel.get_by_label("Series title").fill("Persephone")
    panel.get_by_role("button", name="Preview publication details").click()
    expect(panel.get_by_role("link", name="Persephone")).to_have_attribute(
        "href", f"/series/{imprint_records[0]}"
    )
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    expect(panel).to_contain_text("Not enough evidence")
    expect(panel.locator("form[method=post], input[type=checkbox]")).to_have_count(0)
    assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    assert_no_axe_violations(page, name=f"publications-{theme}", include=["#publication-preview"])
    run = page.url.split("publication_run=")[1].split("#")[0]
    panel.get_by_role("link", name="Sort Z to A").click()
    expect(panel.get_by_role("link", name="Sort A to Z")).to_be_visible()
    page.reload()
    expect(panel.get_by_role("link", name="Persephone")).to_be_visible()
    panel.get_by_role("link", name="View history").click()
    row = page.locator(f"#utility-job-{run}")
    row.get_by_role("link", name="Preview publication details").click()
    expect(panel.get_by_role("link", name="Persephone")).to_be_visible()
    assert f"publication_run={run}" in page.url


@pytest.mark.parametrize("width,theme", [(1280, "light"), (320, "dark")])
def test_publication_field_decisions(authed_page, seeded_server, monkeypatch, width, theme):
    from pullbox.schemas.publication import PublicationRead
    from pullbox.services import publication_reconciliation as pub

    async def compare(session, *, page, query):
        saved = pub._compare(
            PublicationRead(binding="hardcover"), "tpb", [], set(), printing=False, reviewed=False
        )
        series = pub.Record(1, "A Collection", "TPB", saved)
        issue = pub.Record(
            2,
            "A Collection #1",
            "Issue",
            (
                pub.Field(
                    "Binding",
                    "",
                    "Trade Paperback",
                    ("LOCG: Trade Paperback",),
                    "Unverified printing.",
                ),
                pub.Field("Numbering", "", "Book 1", ("LOCG: Book 1",), ""),
            ),
        )
        notices = (
            pub.ComparisonNotice("Metron", "disabled"),
            pub.ComparisonNotice("LOCG", "expired"),
            pub.ComparisonNotice("GCD", "conflict"),
        )
        return pub.Preview((pub.Group(series, (issue,), 1, notices, ()),), 1, page, query, ())

    monkeypatch.setattr(pub, "preview", compare)
    page = authed_page
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{seeded_server}/utilities/reconcile-metadata?publication_page=1")
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    panel = page.locator("#publication-preview")
    expect(panel).to_contain_text("Verified fields: 1")
    expect(panel).to_contain_text("Partially verified: 1")
    expect(panel).to_contain_text("Metron is disabled")
    expect(panel).to_contain_text("LOCG: The cached response expired")
    expect(panel).to_contain_text("GCD: provider IDs disagree")
    expect(panel).to_contain_text("Information only: 1")
    panel.get_by_text("Compare series details").click()
    expect(panel.get_by_text("legacy label differs")).to_be_visible()
    panel.get_by_text("with separate details").click()
    panel.get_by_text("Compare issue details").click()
    details = panel.locator("li li")
    expect(details.locator("dl > div").filter(has_text="Binding")).to_contain_text("Needs review")
    expect(details.locator("dl > div").filter(has_text="Numbering")).to_contain_text("Verified")
    expect(panel.locator("form[method=post], input[type=checkbox]")).to_have_count(0)
    assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    assert_no_axe_violations(
        page, name=f"publication-fields-{theme}", include=["#publication-preview"]
    )


@pytest.fixture(scope="module")
def publication_series(seeded_server):
    from tests.integration.metadata_identity.test_publication_reconciliation import seed

    async def create():
        async with get_session_factory().begin() as db:
            _, metron, _ = await seed(db)
            return metron.id

    return seeded_server.run_on_server(create())


@pytest.mark.parametrize("width,theme", [(1280, "light"), (320, "dark")])
def test_apply_selected_publication_field(
    authed_page, seeded_server, publication_series, width, theme
):
    from sqlalchemy import delete

    from pullbox.models.publication import PublicationClassification

    async def reset_edition():
        async with get_session_factory().begin() as db:
            await db.execute(
                delete(PublicationClassification).where(
                    PublicationClassification.series_identity_id == publication_series
                )
            )

    seeded_server.run_on_server(reset_edition())
    page = authed_page
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(
        f"{seeded_server}/utilities/reconcile-metadata?publication_page=1&publication_q=A+Collection"
    )
    page.evaluate("theme => document.documentElement.dataset.theme = theme", theme)
    panel = page.locator("#publication-preview")
    button = panel.get_by_role("button", name="Apply selected fields")
    expect(button).to_be_disabled()
    panel.get_by_text("Compare series details").click()
    panel.get_by_text("with separate details").click()
    panel.get_by_text("Compare issue details").click()
    expect(panel.locator("li li input")).to_have_count(0)
    panel.get_by_role("button", name="Select verified fields on this page").click()
    expect(panel.locator("input:checked")).to_have_count(2)
    panel.get_by_role("button", name="Clear selection").click()
    expect(button).to_be_disabled()
    panel.get_by_role("checkbox", name="Edition: Omnibus for A Collection (2020)").check()
    expect(panel).to_contain_text("1 of 2 verified fields selected")
    assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    assert_no_axe_violations(
        page, name=f"publication-apply-{theme}", include=["#publication-preview"]
    )
    button.click()
    expect(panel.get_by_role("status")).to_contain_text("Updated 1 publication field.")
    expect(panel.get_by_label("Series title")).to_have_value("A Collection")
    expect(panel).to_contain_text("Verified fields: 1")
    expect(button).to_be_disabled()
    panel.get_by_role("button", name="Select verified fields on this page").click()
    button.click()
    expect(button).to_have_count(0)
    expect(panel).to_contain_text("Verified fields: 0")


def test_legacy_checksum_review_requires_selection(authed_page, seeded_server, monkeypatch):
    from types import SimpleNamespace

    from pullbox.services import checksum_reconciliation

    confirmed = []

    async def preview(session, *, manual):
        return [
            SimpleNamespace(
                title="Harbor Lights",
                number=str(n),
                air_dc=not manual and n == 2,
                digest="c" * 64,
                receipt=SimpleNamespace(
                    tth="A" * 39,
                    file_id=n,
                    issue_id=n,
                    pages=32,
                    size=23000000,
                    original="a" * 64,
                    path=f"/comics/Harbor Lights (2024)/Harbor Lights {n}.cbz",
                ),
                confirmation=lambda user_id, number=n: f"signed-{number}",
            )
            for n in (1, 2)
        ]

    async def apply(session, user_id, tokens, *, manual):
        confirmed.append((manual, tokens))
        return len(tokens)

    monkeypatch.setattr(checksum_reconciliation, "preview", preview)
    monkeypatch.setattr(checksum_reconciliation, "apply", apply)
    page = authed_page
    page.set_viewport_size({"width": 320, "height": 844})
    page.goto(f"{seeded_server}/utilities/reconcile-metadata")
    panel = page.locator("#legacy-checksums")
    panel.get_by_role("button", name="Review legacy checksums").click()
    confirm = panel.get_by_role("button", name="Confirm selected checksums")
    expect(confirm).to_be_disabled()
    panel.get_by_role("button", name="Select all").click()
    expect(confirm).to_be_enabled()
    panel.get_by_role("button", name="Clear selection").click()
    expect(confirm).to_be_disabled()
    panel.get_by_role("checkbox", name="Harbor Lights #2").check()
    panel.get_by_text("Compare SHA-256 checksums").first.click()
    assert panel.evaluate("e => e.scrollWidth <= e.clientWidth")
    assert_no_axe_violations(page, name="legacy-checksums", include=["#legacy-checksums"])
    confirm.click()
    expect(panel).to_contain_text("Confirmed 1 checksum. No files were changed.")
    assert confirmed == [(False, ["signed-2"])]
    panel.get_by_role("button", name="Review current copies").click()
    trust = panel.get_by_role("button", name="Trust selected copies")
    expect(trust).to_be_disabled()
    expect(panel.get_by_role("button", name="Select all")).to_have_count(0)
    expect(panel).to_contain_text("No original checksum")
    panel.get_by_role("checkbox", name="Harbor Lights #1").check()
    expect(trust).to_be_enabled()
    assert panel.evaluate("e => e.scrollWidth <= e.clientWidth")
    assert_no_axe_violations(page, name="manual-baselines", include=["#legacy-checksums"])
    trust.click()
    expect(panel).to_contain_text("Confirmed 1 checksum. No files were changed.")
    assert confirmed == [(False, ["signed-2"]), (True, ["signed-1"])]
