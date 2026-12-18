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


def test_character_profile_selection_and_confirmed_run(
    authed_page, seeded_server, browser_name, monkeypatch
):
    from pullbox.core.encryption import encrypt_secret
    from pullbox.models import CharacterOccurrence, LibraryCharacter
    from pullbox.models.metadata_source import MetadataSourceConfig
    from pullbox.providers.metadata.metron import MetronSource
    from pullbox.providers.metadata.metron_normalization import character

    name = f"Profiles {browser_name}"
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
            hero = LibraryCharacter(
                name="Example Hero", source=source.value, external_id=key, universe_id=""
            )
            db.add_all([parent, issue, hero])
            await db.flush()
            db.add(
                CharacterOccurrence(
                    character_id=hero.id,
                    parent_id=parent.id,
                    identity_id=issue.id,
                    occurrence_key=key,
                )
            )

    calls = []

    async def load(self, identifier):
        calls.append(identifier)
        return MetadataFetch(
            status=SourceStatus.OK, data=character({"id": int(identifier), "name": "Example Hero"})
        )

    monkeypatch.setattr(MetronSource, "character", load)
    seeded_server.run_on_server(populate())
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
    page.get_by_role("link", name="Entire library", exact=True).click()
    expect(page.get_by_role("heading", name="Entire library", exact=True)).to_be_visible()
    assert calls == [key]
