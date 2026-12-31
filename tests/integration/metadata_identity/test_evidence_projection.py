"""Verified evidence can supply navigation, never change accepted metadata."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, update

from pullbox.models import (
    Creator,
    CreatorCredit,
    CreatorMatch,
    Issue,
    IssueAppearance,
    IssueContent,
    IssueCoverListing,
    IssueCreator,
    IssueVariantCredit,
)
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent
from pullbox.schemas.creator import billing
from pullbox.schemas.metadata_catalog import LocgContent
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues
from pullbox.schemas.metadata_sources import IndexedAppearance
from pullbox.services import (
    character_issues,
    character_presentation,
    creator_issues,
    creator_links,
    creator_presentation,
    creator_profiles,
    relationship_projection,
    variant_facts,
    variant_registry,
)
from pullbox.services.creator_registry import index_credits
from pullbox.services.metadata_issue_contents import save_index
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_variant_artwork import linked  # noqa: F401
from tests.ui.test_creator_matches import credits


async def _saved(db, iid, name, role):
    person = Creator(name=name)
    db.add(person)
    await db.flush()
    row = IssueCreator(issue_id=iid, creator_id=person.id, role=role)
    db.add(row)
    await db.flush()
    return row


async def _check_profile(db, iid, pid, role):
    people = await creator_profiles.group(db, pid)
    assert people
    page, _ = await creator_issues.profile_page(
        db, people, limit=50, offset=0, role=role, library=True
    )
    assert [i.roles for i in page.items if i.id == iid] == [[role]]


@pytest.mark.parametrize("artist_source", ["locg", "metron", "comicvine"])
async def test_combined_story_art_supports_identity_without_rewriting_roles(
    identity_probe_db, artist_source
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, profiles = await credits(
            db, providers=(artist_source, "gcd"), roles=("artist", "penciller")
        )
        artist, gcd = profiles[artist_source].id, profiles["gcd"].id
        await db.execute(delete(CreatorCredit).where(CreatorCredit.profile_id == gcd))
        await _saved(db, 1, "Kurt Busiek", "artist, inker, penciller")
        for iid in (1, 2):
            assert len(await creator_profiles.group(db, artist)) == 1
            await index_credits(
                db,
                iid,
                "gcd_local",
                str(iid),
                "42",
                billing(
                    72, "Kurt Busiek", "Penciler, Inker", scope="story", content=str(iid + 100)
                ),
            )
            await db.flush()
        for pid in (artist, gcd):
            assert {p.id for p in await creator_profiles.group(db, pid)} == {artist, gcd}
        roster = await creator_links.evidence(db)
        assert {c.role for c in roster.credits[gcd][1]} == {"penciller", "inker"}
        assert {c.role for c in roster.credits[artist][1]} == {"artist"}
        (card,) = await creator_presentation.issue_cards(db, 1)
        assert card.profile_id and card.role == "artist, inker, penciller"
        await db.execute(
            update(Link)
            .where(Link.issue_id == 2, Link.identity_namespace == "gcd")
            .values(verification_state="stale")
        )
        assert len(await creator_profiles.group(db, artist)) == 1


@pytest.mark.parametrize(
    "split", ["story", "feed", "profile", "unscoped", "cover", "supplement", "preview", "one_issue"]
)
async def test_combined_story_art_never_borrows_evidence(identity_probe_db, split):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, profiles = await credits(db, providers=("locg", "gcd"), roles=("artist", "penciller"))
        await db.execute(delete(CreatorCredit).where(CreatorCredit.source == "gcd_local"))
        for iid in (1,) if split == "one_issue" else (1, 2):
            story = None if split == "unscoped" else str(iid + 100)
            scope = split if split in {"cover", "supplement", "preview"} else "story"
            pencils = billing(72, "Kurt Busiek", "Penciller", scope=scope, content=story)
            inks = billing(
                73 if split == "profile" else 72,
                "Kurt Busiek",
                "Inker",
                scope=scope,
                content="999" if split == "story" else story,
            )
            if split == "feed":
                await index_credits(db, iid, "gcd_api_v2", str(iid), "42", inks)
                inks = ()
            if split == "one_issue":
                inks += billing(72, "Kurt Busiek", "Penciller, Inker", scope="story", content="999")
            await index_credits(db, iid, "gcd_local", str(iid), "42", pencils + inks)
        await db.flush()
        assert len(await creator_profiles.group(db, profiles["locg"].id)) == 1


@pytest.mark.parametrize(
    "saved,provider",
    [("editor", "Assistant Editor"), ("penciller", "Artist"), ("inker, penciller", "Artist")],
)
async def test_related_roles_need_two_other_exact_saved_issues(identity_probe_db, saved, provider):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, profiles = await credits(db, count=3, providers=("metron",), roles=(provider,))
        current = await _saved(db, 1, "Kurt Busiek", saved)
        pid = profiles["metron"].id

        async def card():
            await db.flush()
            return next(
                c for c in await creator_presentation.issue_cards(db, 1) if not c.additional
            )

        for iid in (2, 3):
            assert (await card()).profile_id is None
            db.add(IssueCreator(issue_id=iid, creator_id=current.creator_id, role=provider.lower()))
        assert (await card()).profile_id == pid
        assert (await card()).role == current.role == saved
        if saved == "editor":
            await _check_profile(db, 1, pid, saved)
        await db.execute(update(Link).where(Link.issue_id == 3).values(verification_state="stale"))
        assert (await card()).profile_id is None


@pytest.mark.parametrize("explicit", [True, False])
async def test_corroborated_artist_links_cards_and_library_roles_only(identity_probe_db, explicit):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, people = await credits(
            db,
            providers=("metron", "comicvine", "locg"),
            roles=("artist, cover", "artist", "writer"),
        )
        # A namesake on a different issue must not veto the current artist.
        await db.execute(
            delete(CreatorCredit).where(
                CreatorCredit.source == "locg",
                CreatorCredit.identity_id.in_(select(Link.id).where(Link.issue_id == 1)),
            )
        )
        if explicit:
            people["metron"].checked_at = datetime.now(UTC)
            people["metron"].metron_cv_id = people["comicvine"].external_id
            await db.execute(
                update(Link)
                .where(Link.issue_id == 2, Link.identity_namespace == "comicvine")
                .values(verification_state="stale")
            )
        role = "inker, penciller" if explicit else "penciller"
        saved = await _saved(db, 1, "Kurt Busiek", role)
        for setting in ("overridden", "cleared", "unreadable"):
            policy = relationship_projection.Policy(**{setting: True})
            protected, _ = await relationship_projection.creator_memberships(
                db, [1], choices={1: policy}
            )
            assert not protected[1].linked
        cards = await creator_presentation.issue_cards(db, 1)
        assert len(cards) == 1
        card = cards[0]
        assert card.profile_id and not card.review and not card.additional
        assert card.name == "Kurt Busiek" and card.role == saved.role == role
        batch, _ = await relationship_projection.creator_memberships(db, [1, 2])
        assert batch[1].evidence[card.profile_id] == {"artist", "cover"}
        assert batch[1].roles(card.profile_id) == set(role.split(", "))
        for provider in ("comicvine", "metron"):
            group = await creator_profiles.group(db, people[provider].id)
            assert len(group) == 2
            page, _ = await creator_issues.profile_page(
                db, group, limit=50, offset=0, role="penciller", library=True
            )
            assert [(i.id, i.roles) for i in page.items] == [(1, role.split(", "))]
        assert not await db.scalar(select(CreatorMatch.id))
        await db.execute(
            update(Link)
            .where(Link.issue_id == 1, Link.identity_namespace == "comicvine")
            .values(verification_state="stale")
        )
        assert not (await creator_presentation.issue_cards(db, 1))[0].profile_id
        assert saved.role == role


@pytest.mark.parametrize(
    "case",
    [
        "unconfirmed",
        "cover",
        "preview",
        "supplement",
        "production",
        "byline",
        "inker",
        "duplicate",
        "explicit ID",
        "competitor",
        "undone",
        "rejected",
    ],
)
async def test_corroborated_artist_never_borrows_identity_or_scope(identity_probe_db, case):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, people = await credits(
            db, count=1, providers=("metron", "comicvine"), roles=("artist", "artist")
        )
        metron, cv = people["metron"], people["comicvine"]
        if case != "unconfirmed":
            metron.checked_at = datetime.now(UTC)
            metron.metron_cv_id = cv.external_id
        if case in ("undone", "rejected"):
            # New explicit provider evidence must not supersede a prior manual decision.
            db.add(
                CreatorMatch(
                    anchor_id=metron.id, target_id=cv.id, decision=case, scope_key="old", revision=1
                )
            )
        if case in ("cover", "preview", "supplement", "production", "byline"):
            changes = {"credited_as": "Other Artist"} if case == "byline" else {"scope": case}
            await db.execute(
                update(CreatorCredit).where(CreatorCredit.profile_id == cv.id).values(**changes)
            )
        if case == "competitor":
            await index_credits(
                db,
                1,
                "comicvine_api",
                "1",
                "42",
                billing(72, "Kurt Busiek", "artist") + billing(73, "Kurt Busiek", "artist"),
            )
        role = "inker" if case == "inker" else "penciller"
        saved = await _saved(db, 1, "Kurt Busiek", role)
        if case == "duplicate":
            await _saved(db, 1, "Kurt Busiek", role)
        if case == "explicit ID":
            person = await db.get(Creator, saved.creator_id)
            person.comicvine_id = 999
            await db.flush()
        result, _ = await relationship_projection.creator_memberships(db, [1])
        assert not result[1].linked and result[1].local


async def test_corroborated_artist_counts_gcd_feeds_once(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await credits(db, count=1, providers=("gcd",), roles=("artist",))
        await index_credits(db, 1, "gcd_api_v2", "1", "42", billing(71, "Kurt Busiek", "artist"))
        await _saved(db, 1, "Kurt Busiek", "penciller")
        assert len((await db.scalars(select(CreatorCredit))).all()) == 2
        result, _ = await relationship_projection.creator_memberships(db, [1])
        assert not result[1].linked


async def test_roles_do_not_cross_profiles_families_or_cover_scope(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await credits(db, count=3, providers=("metron",), roles=("artist",))
        current = await _saved(db, 1, "Kurt Busiek", "editor")
        for iid in (2, 3):
            db.add(IssueCreator(issue_id=iid, creator_id=current.creator_id, role="artist"))
        for role in ("editor", "cover", "inker", "artist, letterer"):
            current.role = role
            await db.flush()
            result, _ = await relationship_projection.creator_memberships(db, [1])
            if role == "artist, letterer":
                assert result[1].linked  # Existing exact role evidence still wins.
            else:
                assert not result[1].linked
        current.role = "penciller"
        await db.flush()
        await index_credits(
            db,
            1,
            "metron_api",
            "1",
            "42",
            (
                *billing(71, "Kurt Busiek", "artist"),
                *billing(81, "Kurt Busiek", "artist"),
            ),
        )
        await db.flush()
        result, _ = await relationship_projection.creator_memberships(db, [1])
        assert not result[1].linked


def _gcd_story(key="101"):
    return IssueContent(
        issue_id=1,
        source="gcd_local",
        external_id=key,
        series_external_id="42",
        issue_external_id="1",
        content_type="comic story",
        sequence_number=1,
        content_kind="story",
        title_inferred=False,
        page_count_uncertain=False,
    )


async def _unclassified(db):
    await credits(db, count=3, providers=("locg", "gcd"))
    await db.execute(delete(CreatorCredit))
    db.add(_gcd_story())
    await db.flush()
    entry = LocgContent(
        external_id="201",
        sequence_number=1,
        content_type="Unknown",
        content_kind="unclassified",
        title_inferred=False,
        page_count_uncertain=False,
        appearances=(
            IndexedAppearance(
                kind="characters",
                name="Hero",
                external_id="99",
                resource_external_id="99",
                role="Main",
            ),
        ),
    )
    await save_index(db, 1, "locg", "1", "42", (entry,))
    for iid in (1, 2, 3):
        for source, base, content in (("gcd_local", 50, "101"), ("locg", 60, "201")):
            scope = "supplement" if iid == 1 and source == "locg" else "story"
            items = (
                *billing(base, "Alex Writer", "Writer", scope=scope, content=content),
                *billing(base + 1, "Blair Letter", "Letterer", scope=scope, content=content),
            )
            await index_credits(db, iid, source, str(iid), "42", items)
    snapshot = MetadataSnapshot(
        entity_kind="issue",
        identities=(),
        values=MetadataValues(characters=("Hero",)),
        origins=(
            FieldOrigin(
                field="characters",
                domain="core",
                copied_from="locg",
                provider_managed=True,
                observed_at=datetime.now(UTC),
            ),
        ),
    )
    db.add(IssueMetadataBaseline(issue_id=1, revision=1, snapshot_json=snapshot.model_dump_json()))
    db.add(IssueAppearance(issue_id=1, kind="characters", name="Hero", position=0))
    await db.flush()
    return await db.scalar(select(IssueContent).where(IssueContent.source == "locg"))


async def test_story_proof_is_reversible_and_does_not_rewrite_the_index(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        entry = await _unclassified(db)
        (chip,) = await character_presentation.library_cast(db, 1)
        assert chip.id and not chip.additional
        _, page = await character_issues.linked_issues(
            db, chip.id, library=True, role="Main", limit=20, offset=0
        )
        assert [(r.id, r.appearance_count, r.supplemental_count) for r in page.items] == [(1, 1, 0)]
        assert (entry.content_type, entry.content_kind, entry.title) == (
            "Unknown",
            "unclassified",
            None,
        )
        assert not db.dirty and not db.new and not db.deleted
        await db.execute(
            update(Parent)
            .where(Parent.identity_namespace == "gcd")
            .values(verification_state="stale")
        )
        assert (await character_presentation.library_cast(db, 1))[0].id is None


async def test_inferred_story_can_support_an_existing_byline_only(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await _unclassified(db)
        await index_credits(
            db,
            1,
            "locg",
            "1",
            "42",
            (
                *billing(60, "Alex Writer", "Writer", scope="supplement", content="201"),
                *billing(61, "Blair Letter", "Letterer", scope="supplement", content="201"),
                *billing(62, "Casey Art", "Colorist", scope="supplement", content="201"),
                *billing(63, "Other Work", "Artist", scope="supplement", content="202"),
            ),
        )
        await _saved(db, 1, "Casey Art", "colorist")
        await _saved(db, 1, "Other Work", "artist")
        cards = {
            c.name: c for c in await creator_presentation.issue_cards(db, 1) if not c.additional
        }
        assert set(cards) == {"Casey Art", "Other Work"}
        assert cards["Other Work"].profile_id is None
        pid = cards["Casey Art"].profile_id
        assert pid
        await _check_profile(db, 1, pid, "colorist")
        await db.execute(delete(IssueContent).where(IssueContent.source == "gcd_local"))
        result, _ = await relationship_projection.creator_memberships(db, [1])
        assert not result[1].linked


@pytest.mark.parametrize(
    "reason", ["multiple", "preview", "related", "stale", "no_writer", "one_role", "one_shared"]
)
async def test_no_story_inference_without_independent_evidence(identity_probe_db, reason):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        entry = await _unclassified(db)
        if reason == "multiple":
            db.add(_gcd_story("102"))
        elif reason == "preview":
            entry.content_type = "Story Excerpt"
            entry.content_kind = "preview"
        elif reason == "related":
            entry.related_issue_external_id = "88"
        elif reason == "stale":
            await db.execute(
                update(IssueContent)
                .where(IssueContent.source == "gcd_local")
                .values(series_external_id="23")
            )
        elif reason == "one_shared":
            await db.execute(
                update(Link).where(Link.issue_id == 3).values(verification_state="stale")
            )
        else:
            role = "letterer" if reason == "one_role" else "writer"
            await db.execute(
                delete(CreatorCredit).where(
                    CreatorCredit.scope == "supplement", CreatorCredit.role == role
                )
            )
        await db.flush()
        assert (await character_presentation.library_cast(db, 1))[0].id is None


@pytest.mark.parametrize("shared", [True, False])
async def test_variant_identity_is_independent_of_page_size(linked, shared):  # noqa: F811
    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        sid, people = await credits(
            db, providers=("locg", "gcd"), names=("Test Artist", "Test Artist")
        )
        others = list(await db.scalars(select(Issue.id).where(Issue.series_id == sid)))
        await variant_registry.synchronize(db, [iid])
        key = 72 if shared else 93
        await variant_facts.record_gcd(
            db,
            iid,
            "9000",
            {"9001": billing(key, "Test Artist", "Penciller", scope="cover", content="110")},
        )
        await _saved(db, iid, "Test Artist", "cover")
        single, _ = await relationship_projection.creator_memberships(db, [iid])
        batch, _ = await relationship_projection.creator_memberships(db, [iid, *others])
        assert single[iid].linked == batch[iid].linked
        if shared:
            assert set(single[iid].linked) == {people["locg"].id}
            await _check_profile(db, iid, people["locg"].id, "cover")
        else:
            assert not single[iid].linked and single[iid].local[0][1]


@pytest.mark.parametrize("scope", ["cover", "preview"])
async def test_variant_byline_ignores_unrelated_provider_elsewhere(linked, scope):  # noqa: F811
    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        sid, people = await credits(
            db, count=1, providers=("locg",), names=("Test Artist",), roles=("Artist",), scope=scope
        )
        other = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
        await variant_registry.synchronize(db, [iid])
        await variant_facts.record_gcd(
            db,
            iid,
            "9000",
            {"9001": billing(92, "Test Artist", "Penciller, Inker, Colorist", scope="cover")},
        )
        pid = await db.scalar(select(IssueVariantCredit.profile_id))
        saved = await _saved(db, iid, "Test Artist", "cover")
        for ids in ([iid], [other, iid]):
            result, groups = await relationship_projection.creator_memberships(db, ids)
            assert set(result[iid].linked) == {pid}
            assert not result[iid].local and not result[iid].review
            assert [p.id for p in groups[pid]] == [pid]
        (card,) = await creator_presentation.issue_cards(db, iid)
        assert (card.profile_id, card.role, card.review) == (pid, "cover", False)
        await _check_profile(db, iid, pid, "cover")
        rival = await creator_profiles.group(db, people["locg"].id)
        assert [p.id for p in rival] == [people["locg"].id]
        page, _ = await creator_issues.profile_page(
            db, rival, limit=50, offset=0, role="", library=True
        )
        assert not page.items
        assert saved.role == "cover" and not await db.scalar(select(CreatorMatch.id))


@pytest.mark.parametrize("conflict", ["issue", "byline", "variants", "claim", "rejected", "undone"])
async def test_variant_byline_still_checks_real_competitors(linked, conflict):  # noqa: F811
    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        provider = "metron" if conflict == "claim" else "locg"
        if provider == "metron":
            # The unrelated series seeded by credits() uses provider ID 42.
            await db.execute(
                update(Parent).where(Parent.identity_namespace == "metron").values(external_id="43")
            )
        _, people = await credits(db, count=1, providers=(provider,), names=("Test Artist",))
        other = people[provider]
        await variant_registry.synchronize(db, [iid])
        entries = billing(92, "Test Artist", "Penciller", scope="cover")
        if conflict == "variants":
            entries += billing(93, "Test Artist", "Penciller", scope="cover")
        await variant_facts.record_gcd(db, iid, "9000", {"9001": entries})
        pid = await db.scalar(select(IssueVariantCredit.profile_id))
        if conflict in ("issue", "byline"):
            await index_credits(
                db, iid, "locg", "4149670", "155686", billing(71, "Test Artist", "Writer")
            )
            if conflict == "byline":
                other.name = "Another Profile Name"
        elif conflict == "claim":
            other.checked_at = datetime.now(UTC)
            other.metron_gcd_id = "93"
        elif conflict in ("rejected", "undone"):
            db.add(
                CreatorMatch(
                    anchor_id=other.id,
                    target_id=pid,
                    decision=conflict,
                    scope_key="old",
                    revision=1,
                )
            )
        await _saved(db, iid, "Test Artist", "cover")
        result, _ = await relationship_projection.creator_memberships(db, [iid])
        assert not result[iid].linked and result[iid].local[0][1]


@pytest.mark.parametrize(
    "case",
    [
        "unique",
        "accented caption",
        "exact",
        "wrong listing",
        "different role",
        "rival",
        "duplicate",
        "stale",
    ],
)
async def test_accented_variant_is_only_a_fallback_for_one_verified_cover(linked, case):  # noqa: F811
    factory, _, iid, *_ = linked
    saved_name = "Viktor Bogdanovic"
    provider_name = "Viktor Bogdanović"
    caption = {
        "wrong listing": "Cover E - Another Artist",
        "accented caption": "Cover E \u2013 " + provider_name,
    }.get(case, "Cover E - " + saved_name)
    async with factory.begin() as db:
        await db.execute(
            update(IssueCoverListing)
            .where(IssueCoverListing.external_id == "9001")
            .values(name=caption)
        )
        await variant_registry.synchronize(db, [iid])
        entries = billing(92, provider_name, "Penciller, Inker", scope="cover")
        if case == "rival":
            entries += billing(93, provider_name, "Penciller", scope="cover")
        await variant_facts.record_gcd(db, iid, "9000", {"9001": entries})
        pid = await db.scalar(select(IssueVariantCredit.profile_id))
        assert pid
        role = "cover colorist" if case == "different role" else "cover"
        await _saved(db, iid, saved_name, role)
        if case == "duplicate":
            await _saved(db, iid, provider_name, role)
        if case == "stale":
            await db.execute(
                update(Link)
                .where(Link.identity_namespace == "gcd")
                .values(verification_state="stale")
            )
        if case == "exact":
            await index_credits(
                db, iid, "locg", "4149670", "155686", billing(71, saved_name, "cover")
            )
            await db.flush()
        cards = await creator_presentation.issue_cards(db, iid)
        (card,) = [c for c in cards if c.name == saved_name and not c.additional]
        assert card.role == role
        if case in {"unique", "accented caption"}:
            assert card.profile_id == pid and not card.review
            await _check_profile(db, iid, pid, "cover")
            assert (await creator_profiles.group(db, pid))[0].name == provider_name
        elif case == "exact":
            assert card.profile_id == await db.scalar(select(CreatorCredit.profile_id))
            assert card.profile_id != pid
        else:
            assert card.profile_id is None
        assert not await db.scalar(select(CreatorMatch.id))


async def test_verified_variant_only_resolves_a_saved_cover(linked):  # noqa: F811
    factory, _, iid, *_ = linked
    async with factory.begin() as db:
        await variant_registry.synchronize(db, [iid])
        await variant_facts.record_gcd(
            db,
            iid,
            "9000",
            {"9001": billing(92, "Test Artist", "Penciller", scope="cover", content="110")},
        )
        pid = await db.scalar(select(IssueVariantCredit.profile_id))
        assert pid and not await creator_presentation.issue_cards(db, iid)
        saved = await _saved(db, iid, "Test Artist", "penciller")
        assert not (await creator_presentation.issue_cards(db, iid))[0].profile_id
        saved.role = "cover"
        await db.flush()
        for reason in ("cleared", "overridden", "unreadable"):
            choice = relationship_projection.Policy(**{reason: True})
            result, _ = await relationship_projection.creator_memberships(
                db, [iid], choices={iid: choice}
            )
            assert not result[iid].linked
        (card,) = await creator_presentation.issue_cards(db, iid)
        assert (card.profile_id, card.role) == (pid, "cover")
        await _check_profile(db, iid, pid, "cover")
        assert not await db.scalar(select(CreatorCredit.id))
        await db.execute(
            update(Link).where(Link.identity_namespace == "gcd").values(verification_state="stale")
        )
        assert not (await creator_presentation.issue_cards(db, iid))[0].profile_id
