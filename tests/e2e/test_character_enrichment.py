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
from tests.e2e.test_utilities_enrichment import _seed

pytestmark = pytest.mark.e2e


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
