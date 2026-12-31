"""Character enrichment preview and background execution with a local provider fake."""

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityEvidenceKind, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.database import get_session_factory
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_sources import MetadataFetch, SourceStatus
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.conftest import _running_live_server
from tests.e2e.test_utilities_enrichment import _seed

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def live_server(browser_name):
    # The roster uses the same provider and universe IDs for every browser.
    with _running_live_server() as url:
        yield url


def open_provider_character(page, name):
    # roster() seeds provider evidence, not saved issue memberships.
    cast = page.locator("#issue-characters")
    extra = cast.locator("details")
    expect(extra.locator("summary")).to_contain_text("Additional provider characters")
    if extra.get_attribute("open") is None:
        extra.locator("summary").click()
    extra.get_by_role("button", name=f"View issues for {name}", exact=True).click()
    dialog = page.get_by_role("dialog", name="Character appearances", exact=True)
    expect(dialog.get_by_role("button", name="Provider evidence")).to_have_attribute(
        "aria-pressed", "true"
    )
    return dialog


def test_character_review_actions(authed_page, seeded_server):
    from tests.integration.metadata_identity.test_character_matches import roster

    async def prepare():
        async with get_session_factory().begin() as db:
            await roster(db)

    seeded_server.run_on_server(prepare())
    page = authed_page
    page.goto(f"{seeded_server}/utilities/enrich-metadata")
    page.get_by_role("link", name="Character matches", exact=True).click()
    page.get_by_label("Series title", exact=True).fill("Capes test")
    page.get_by_role("button", name="Search", exact=True).click()
    page.get_by_role("link", name="Review matches", exact=True).click()
    panel = page.locator("#character-match-review")
    panel.get_by_role("link", name="Confirmed (1)", exact=True).click()
    expect(panel).to_contain_text("2 shared issues")
    expect(panel.get_by_text("Automatic", exact=True)).to_be_visible()
    assert_no_axe_violations(page, name="match-review", include=["#profile-enrichment"])
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    panel.get_by_role("button", name="Undo decision for Knockout").click()
    panel.get_by_role("link", name="Suggested (1)", exact=True).click()
    expect(panel).to_contain_text("Previously undone")
    for label, tab in (
        ("Confirm match for Knockout", "Confirmed"),
        ("Reject Knockout", "Rejected"),
    ):
        panel.get_by_role("button", name=label, exact=True).click()
        expect(panel).to_contain_text("No suggested matches")
        panel.get_by_role("link", name=f"{tab} (1)", exact=True).click()
        if tab == "Confirmed":
            expect(panel.get_by_text("Manual", exact=True)).to_be_visible()
        panel.get_by_role("button", name="Undo decision for Knockout").click()
        expect(panel).to_contain_text("Decision undone.")
        panel.get_by_role("link", name="Suggested (1)", exact=True).click()
        expect(panel).to_contain_text("2 shared issues")


def test_grouped_character_review(authed_page, seeded_server):
    from tests.integration.metadata_identity.test_character_matches import add_gcd, roster

    async def prepare():
        async with get_session_factory().begin() as db:
            sid, issues, *_ = await roster(
                db,
                title="Group test",
                count=8,
                name="Bolt",
                cv_name="Bolt",
                alternate=None,
                cv_id="1395",
                locg_id="17478",
            )
            await add_gcd(db, sid, issues[0], name="Bolt")
            return sid, issues

    sid, issues = seeded_server.run_on_server(prepare())
    page = authed_page
    page.goto(f"{seeded_server}/utilities/enrich-metadata/character-matches?series_id={sid}")
    panel = page.locator("#character-match-review")
    expect(panel.get_by_text("LOCG #17478", exact=True)).to_have_count(1)
    expect(panel.get_by_role("link", name="Suggested (1)", exact=True)).to_be_visible()
    cv = "Bolt: Comic Vine #1395"
    gcd = "Bolt: GCD #91, universe #91"

    def button(label):
        return panel.get_by_role("button", name=label, exact=True)

    cv_row = (
        panel.get_by_role("list", name="Provider matches for Bolt")
        .get_by_role("listitem")
        .filter(has_text="Comic Vine #1395")
    )
    expect(cv_row.get_by_text("Group test:", exact=True)).to_have_count(1)
    expect(cv_row.get_by_text("Show 3 more")).to_have_count(0)
    for number, iid in enumerate(issues[:8], start=1):
        link = cv_row.get_by_role("link", name=f"Group test #{number}", exact=True)
        expect(link).to_be_visible()
        expect(link).to_have_text(f"#{number}")
        expect(link).to_have_attribute("href", f"/issues/{iid}")

    button("Confirm match for " + cv).click()
    expect(button("Undo decision for " + cv)).to_be_visible()
    expect(button("Confirm match for " + gcd)).to_be_visible()
    assert_no_axe_violations(page, name="grouped-review", include=["#profile-enrichment"])
    dialog = page.get_by_role("dialog", name="Character appearances", exact=True)
    locg = button("View issues for Bolt, LOCG #17478")
    locg.click()
    expect(dialog.get_by_role("link", name="Group test #9", exact=True)).to_be_visible()
    expect(dialog.get_by_role("link")).to_have_count(9)
    assert_no_axe_violations(page, name="character-issue-list", include=["#character-issues"])
    page.keyboard.press("Escape")
    expect(locg).to_be_focused()
    page.set_viewport_size({"width": 390, "height": 844})
    button("View issues for Bolt, Comic Vine #1395").click()
    expect(dialog.get_by_role("link")).to_have_count(9)
    expect(dialog).to_be_visible()
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(button("View issues for Bolt, Comic Vine #1395")).to_be_focused()
    expect(cv_row.get_by_role("link", name="Group test #8", exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    button("Confirm match for " + gcd).click()
    expect(panel).to_contain_text("No suggested matches")
    panel.get_by_role("link", name="Confirmed (1)", exact=True).click()
    button("Undo decision for " + gcd).click()
    expect(button("Undo decision for " + cv)).to_be_visible()
    button("Reject " + gcd).click()
    expect(panel.get_by_text("Rejected", exact=True)).to_be_visible()
    button("Undo decision for " + cv).click()
    expect(panel).to_contain_text("No confirmed matches")
    panel.get_by_role("link", name="Rejected (1)", exact=True).click()
    expect(button("Confirm match for " + cv)).to_be_visible()
    expect(button("Undo decision for " + gcd)).to_be_visible()

    page.goto(f"{seeded_server}/issues/{issues[-1]}")
    open_provider_character(page, "Bolt")
    dialog.get_by_role("link", name="Group test #1", exact=True).click()
    expect(page).to_have_url(f"{seeded_server}/issues/{issues[0]}")


def test_character_profile_on_mobile(authed_page, seeded_server, monkeypatch):
    from pullbox.models import LibraryCharacter
    from pullbox.services import character_artwork
    from tests.e2e.conftest import _TEST_COVER_PNG
    from tests.integration.metadata_identity.test_character_matches import roster

    monkeypatch.setattr(character_artwork, "locg_enabled", lambda: True)

    async def prepare():
        async with get_session_factory().begin() as db:
            _, issues, cid, _ = await roster(
                db,
                title="Profile test",
                name="Ray",
                cv_name="Ray",
                alternate="Raymond",
                cv_id="1397",
                locg_id="17480",
            )
            hero = await db.get(LibraryCharacter, cid)
            hero.aliases = ["A" * 80]
            hero.description = "A long biography. " * 30
            hero.image_url = (
                "https://s3.amazonaws.com/comicgeeks/characters/avatars/medium-17480.jpg"
            )
            return cid, issues[0]

    cid, iid = seeded_server.run_on_server(prepare())
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    portrait = f"{seeded_server}/api/v1/characters/{cid}/portrait"
    page.route(portrait, lambda r: r.fulfill(content_type="image/png", body=_TEST_COVER_PNG))
    page.goto(f"{seeded_server}/issues/{iid}")
    dialog = open_provider_character(page, "Ray")
    photo = dialog.locator("img")
    expect(photo).to_have_js_property("naturalWidth", 8)
    expect(photo).to_be_visible()
    expect(dialog).to_contain_text("Invincible Universe")
    expect(dialog.get_by_text("Main", exact=True)).to_have_count(2)
    bio = dialog.get_by_text("A long biography.", exact=False)
    expect(bio).to_be_hidden()
    dialog.get_by_text("Description", exact=True).click()
    expect(bio).to_be_visible()
    assert dialog.locator("#character-issue-list").evaluate(
        "el => el.scrollWidth <= el.clientWidth"
    )
    assert_no_axe_violations(page, name="character-profile", include=["#character-issues"])
    dialog.get_by_role("button", name="Close", exact=True).click()
    # A second dialog in the same document can reuse the already decoded portrait.
    page.route(portrait, lambda r: r.fulfill(status=503))
    page.reload()
    with page.expect_response(portrait) as unavailable:
        open_provider_character(page, "Ray")
    assert unavailable.value.status == 503
    expect(photo).to_be_hidden()
    expect(dialog.get_by_role("link")).to_have_count(3)


def test_character_dialog_pages_by_issue(authed_page, seeded_server):
    from tests.integration.metadata_identity.test_character_matches import roster

    async def prepare():
        async with get_session_factory().begin() as db:
            _, issues, *_ = await roster(
                db,
                title="Long run",
                count=50,
                name="Star",
                cv_name="Star",
                cv_id="1396",
                locg_id="17479",
            )
            return issues[-1]

    iid = seeded_server.run_on_server(prepare())
    page = authed_page
    page.goto(f"{seeded_server}/issues/{iid}")
    # The dialog reveals each page at afterRequest. Its new buttons must work immediately.
    page.evaluate("""() => {
        window.characterPagesReady = [];
        document.addEventListener('htmx:afterRequest', ({detail: {target}}) => {
            if (target?.id === 'character-issue-list') {
                window.characterPagesReady.push(!target.classList.contains('htmx-settling'));
            }
        });
    }""")
    dialog = open_provider_character(page, "Star")
    expect(dialog.get_by_role("link")).to_have_count(50)
    dialog.get_by_role("button", name="Next", exact=True).click()
    expect(dialog.get_by_role("link", name="Long run #51", exact=True)).to_be_visible()
    expect(dialog.get_by_role("link")).to_have_count(1)
    dialog.get_by_role("button", name="Previous", exact=True).click()
    expect(dialog.get_by_role("link", name="Long run #1", exact=True)).to_be_visible()
    assert page.evaluate("window.characterPagesReady") == [True, True, True]
    expect(page).to_have_url(f"{seeded_server}/issues/{iid}")


def _linked_issue(seeded_server, name, *, with_character):
    from pullbox.core.encryption import encrypt_secret
    from pullbox.models import CharacterOccurrence, LibraryCharacter
    from pullbox.models.metadata_source import MetadataSourceConfig

    _, sid, iid = seeded_server.run_on_server(_seed(name))
    key = str(95000 + iid)
    source = MetadataSource.METRON_API

    async def populate():
        async with get_session_factory().begin() as db:
            config = await db.scalar(
                select(MetadataSourceConfig).where(MetadataSourceConfig.source == source.value)
            )
            if not config:
                config = MetadataSourceConfig(source=source.value, priority=5, revision=1)
                db.add(config)
            config.enabled = True
            config.credential_secret = encrypt_secret("test-only")
            attrs = dict(
                identity_namespace=source.identity_namespace,
                verification_state=IdentityVerificationState.VERIFIED,
                evidence_kind=IdentityEvidenceKind.PROVIDER_RESULT,
            )
            parent = SeriesExternalIdentity(series_id=sid, external_id=key, **attrs)
            issue = IssueExternalIdentity(issue_id=iid, external_id=key, **attrs)
            db.add_all([parent, issue])
            if not with_character:
                return
            hero = LibraryCharacter(
                name="Example Hero", source=source.value, external_id=key, universe_id=""
            )
            db.add(hero)
            await db.flush()
            db.add(
                CharacterOccurrence(
                    character_id=hero.id,
                    parent_id=parent.id,
                    identity_id=issue.id,
                    occurrence_key=key,
                )
            )

    seeded_server.run_on_server(populate())
    return key


def test_character_appearance_selection_and_confirmed_run(
    authed_page, seeded_server, browser_name, monkeypatch
):
    from pullbox.providers.metadata.metron import MetronSource
    from pullbox.providers.metadata.metron_normalization import issue_detail

    name = f"Discovery {browser_name}"
    key = _linked_issue(seeded_server, name, with_character=False)
    calls = []

    async def load(self, identifier, *, validator=None):
        calls.append(identifier)
        data = issue_detail(
            dict(
                id=int(key),
                series={"id": int(key)},
                number="1",
                characters=[{"id": 100, "name": "Jor-El"}],
            )
        )
        return MetadataFetch(status=SourceStatus.OK, data=data)

    monkeypatch.setattr(MetronSource, "issue", load)
    page = authed_page
    page.goto(f"{seeded_server}/utilities/enrich-metadata")
    page.get_by_role("link", name="Character appearances", exact=True).click()
    page.get_by_label("Series title", exact=True).fill(name)
    page.get_by_role("button", name="Search", exact=True).click()
    page.get_by_role("link", name="Preview appearances", exact=True).click()
    expect(page.get_by_text("Estimated online lookups: 0")).to_be_visible()
    page.get_by_role("link", name="Metron", exact=True).click()
    expect(page.get_by_text("Estimated online lookups: 1")).to_be_visible()
    selection_url = page.url
    assert_no_axe_violations(page, name="appearance-preview", include=["#profile-enrichment"])
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert not calls
    page.get_by_role("button", name="Discover appearances (1 online)").click()
    expect(page.locator("#enrichment-job")).to_contain_text("1 character credit added")
    assert_no_axe_violations(page, name="appearance-results", include=["#enrichment-job"])
    run_url = page.url
    page.get_by_role("link", name="Preview character profiles", exact=True).click()
    expect(page.get_by_text("Jor-El", exact=True)).to_be_visible()
    page.get_by_role("link", name="Character appearances", exact=True).click()
    expect(page.get_by_role("heading", name=f"Example & Friends {name}")).to_be_visible()
    expect(page.get_by_text("Estimated online lookups: 0")).to_be_visible()
    page.goto(run_url)
    page.get_by_role("link", name="Preview again", exact=True).click()
    expect(page).to_have_url(selection_url)
    expect(page.get_by_text("No missing credits available", exact=False)).to_be_visible()
    assert calls == [key]


def test_creator_coverage_and_refresh(authed_page, seeded_server, browser_name, monkeypatch):
    from datetime import UTC, datetime

    from pullbox.models import CreatorProfile, Issue
    from pullbox.providers.metadata.metron import MetronSource
    from pullbox.schemas.creator import CreatorDetails, billing
    from pullbox.services.creator_registry import index_credits

    key = _linked_issue(seeded_server, f"Creator {browser_name}", with_character=False)

    async def prepare():
        async with get_session_factory().begin() as db:
            iid = await db.scalar(
                select(IssueExternalIdentity.issue_id).where(
                    IssueExternalIdentity.identity_namespace == "metron",
                    IssueExternalIdentity.external_id == key,
                )
            )
            await index_credits(db, iid, "metron_api", key, key, billing(key, "Sam One", "Writer"))
            profile = await db.scalar(
                select(CreatorProfile).where(
                    CreatorProfile.namespace == "metron", CreatorProfile.external_id == key
                )
            )
            profile.checked_at = datetime.now(UTC)
            return (await db.get(Issue, iid)).series_id

    sid = seeded_server.run_on_server(prepare())
    calls = []

    async def load(self, identifier):
        calls.append(identifier)
        return MetadataFetch(
            status=SourceStatus.OK, data=CreatorDetails(external_id=identifier, name="Sam One")
        )

    monkeypatch.setattr(MetronSource, "creator", load)
    page = authed_page
    url = f"{seeded_server}/utilities/enrich-metadata"
    page.goto(f"{url}/creator-credits?series_id={sid}")
    page.get_by_role("link", name="Missing coverage", exact=True).click()
    page.get_by_role("navigation", name="Credit source").get_by_role("link", name="Metron").click()
    expect(page.get_by_text("Issue links to check: 0", exact=True)).to_be_visible()
    assert "coverage=missing" in page.url
    assert_no_axe_violations(page, name="creator-coverage", include=["#profile-enrichment"])
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{url}/creators?series_id={sid}")
    page.get_by_role("link", name="Refresh saved", exact=True).click()
    page.get_by_role("link", name="Metron", exact=True).click()
    expect(page.get_by_role("list", name="Saved creator profiles")).to_contain_text("Sam One")
    assert_no_axe_violations(page, name="creator-refresh", include=["#profile-enrichment"])
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert not calls
    page.get_by_role("button", name="Refresh 1 profile", exact=True).click()
    expect(page.locator("#enrichment-job")).to_contain_text("Refreshed 1 creator profile")
    page.get_by_role("link", name="Preview again", exact=True).click()
    expect(page.get_by_role("button", name="Refresh 1 profile", exact=True)).to_be_visible()
    assert calls == [key]


def test_character_profile_selection_and_confirmed_run(
    authed_page, seeded_server, browser_name, monkeypatch
):
    from pullbox.providers.metadata.metron import MetronSource
    from pullbox.providers.metadata.metron_normalization import character

    name = f"Profiles {browser_name}"
    key = _linked_issue(seeded_server, name, with_character=True)
    calls = []

    async def load(self, identifier):
        calls.append(identifier)
        return MetadataFetch(
            status=SourceStatus.OK, data=character({"id": int(identifier), "name": "Example Hero"})
        )

    monkeypatch.setattr(MetronSource, "character", load)
    page = authed_page
    page.goto(f"{seeded_server}/utilities/enrich-metadata")
    page.get_by_role("link", name="Character profiles", exact=True).click()
    page.get_by_label("Series title", exact=True).fill(name)
    page.get_by_role("button", name="Search", exact=True).click()
    page.get_by_role("link", name="Preview profiles", exact=True).click()
    expect(page.get_by_text("Example Hero", exact=True)).to_be_visible()
    assert_no_axe_violations(page, name="character-preview", include=["#profile-enrichment"])
    page.get_by_role("button", name="View issues for Example Hero", exact=False).click()
    dialog = page.get_by_role("dialog", name="Character appearances", exact=True)
    expect(dialog.get_by_role("link")).to_have_count(1)
    dialog.get_by_role("button", name="Close character appearances", exact=True).click()
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert not calls
    page.get_by_role("button", name="Fetch 1 profile", exact=True).click()
    expect(page.locator("#enrichment-job")).to_contain_text("Profile saved")
    assert_no_axe_violations(page, name="profile-results", include=["#enrichment-job"])
    page.get_by_role("link", name="Preview again", exact=True).click()
    expect(page.get_by_text("All profiles are cached", exact=False)).to_be_visible()
    page.get_by_role("link", name="Refresh saved", exact=True).click()
    expect(page.get_by_text("Estimated Metron lookups: 1")).to_be_visible()
    assert_no_axe_violations(page, name="character-refresh", include=["#profile-enrichment"])
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert calls == [key]
    page.get_by_role("button", name="Refresh 1 profile", exact=True).click()
    expect(page.locator("#enrichment-job")).to_contain_text("Profile refreshed")
    page.get_by_role("link", name="Preview again", exact=True).click()
    expect(page.get_by_role("button", name="Refresh 1 profile", exact=True)).to_be_visible()
    page.get_by_role("link", name="Entire library", exact=True).click()
    expect(page.get_by_role("heading", name="Entire library", exact=True)).to_be_visible()
    assert calls == [key, key]
