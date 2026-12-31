"""Accepted library relationships are distinct from provider observations."""

import pytest
from sqlalchemy import select

from pullbox.models import Creator, CreatorCredit, IssueAppearance, IssueCreator, LibraryCharacter
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.services import character_links, creator_links, creator_presentation
from tests.integration.metadata_identity.test_character_matches import roster
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.ui.test_creator_matches import credits


@pytest.mark.parametrize(
    "label,expected",
    [("Superman (Kal El)", True), ("Superman (Earth Alpha)", False), ("Superman (Kal-L)", False)],
)
async def test_qualifier_needs_independent_alias_evidence(identity_probe_db, label, expected):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, _, lid, cid = await roster(db, name="Superman", alternate="Kal-El", cv_name=label)
        _, _, pairs = await character_links.match_evidence(db)
        assert pairs[lid, cid].automatic is expected
        for pid in (lid, cid):
            group = (await character_links.profile_groups(db, {pid}))[pid]
            assert (len(group) == 2) is expected


@pytest.mark.parametrize("kind", ["creator", "character"])
async def test_adjacent_transposition_suggested_only(identity_probe_db, kind):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        if kind == "creator":
            await credits(db, names=("Devmayla Pramanik", "Devmalya Pramanik"))
            (match,) = creator_links.links(await creator_links.evidence(db))
        else:
            _, _, lid, cid = await roster(db, name="Rebecca Marchand", cv_name="Rebecca Macrhand")
            _, _, pairs = await character_links.match_evidence(db)
            match = pairs[lid, cid]
        assert not match.automatic
        assert "spelling" in match.reason.lower()


async def test_rival_incarnation_cannot_be_joined_by_alias(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, _, lid, _ = await roster(
            db, name="Superman", alternate="Kal-El", cv_name="Superman (Kal El)", rival=True
        )
        _, _, pairs = await character_links.match_evidence(db)
        assert len(pairs) == 2
        assert not any(c.automatic for c in pairs.values())
        assert len((await character_links.profile_groups(db, {lid}))[lid]) == 1


async def test_roles_apply_to_existing_credits_without_rewriting_evidence(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, people = await credits(db, roles=("Colourist", "colorist"))
        for row in await db.scalars(
            select(CreatorCredit).where(CreatorCredit.profile_id == people["metron"].id)
        ):
            row.role = "colourist"
        await db.flush()
        (match,) = creator_links.links(await creator_links.evidence(db))
        assert match.automatic
        assert "Colourist" in (await db.scalars(select(CreatorCredit.raw_role))).all()
        credit = MetadataCredit(
            name="Pat", role="Cover Penciler, Lettering, Letterer, Colourist, Artist, Inker"
        )
        assert credit.role == "artist, colorist, cover penciller, inker, letterer"


async def test_one_edit_names_never_merge(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, _, lid, cid = await roster(db, name="Rowan Kent", cv_name="Ronan Kent")
        _, _, pairs = await character_links.match_evidence(db)
        assert not pairs[lid, cid].automatic
        assert (await db.get(LibraryCharacter, lid)).name == "Rowan Kent"


async def test_accepted_roles_do_not_expand_when_unlocked(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await credits(db, roles=("writer, editor", "writer, cover"))
        saved = Creator(name="KURT BUSIEK")
        db.add(saved)
        await db.flush()
        db.add(IssueCreator(issue_id=1, creator_id=saved.id, role="writer"))
        await db.flush()
        cards = await creator_presentation.issue_cards(db, 1)
        assert [(c.name, c.role) for c in cards if not c.additional] == [("KURT BUSIEK", "writer")]
        assert cards[0].profile_id is not None
        assert all(c.additional for c in await creator_presentation.issue_cards(db, 2))


async def test_saved_cast_uses_exact_ids_and_keeps_local_names(identity_probe_db):
    from pullbox.services import character_presentation

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, issues, _, cid = await roster(db)
        iid = issues[0]
        for pos, (name, ref) in enumerate(
            [("Custom credit", "1394"), ("Knockout", "999"), ("Local", None)]
        ):
            db.add(
                IssueAppearance(
                    issue_id=iid,
                    kind="characters",
                    position=pos,
                    name=name,
                    source="comicvine_api" if ref else None,
                    resource_id=ref,
                )
            )
        await db.flush()
        cast = await character_presentation.library_cast(db, iid)
        assert [(e.name, e.id) for e in cast if not e.additional] == [
            ("Custom credit", cid),
            ("Knockout", None),
            ("Local", None),
        ]
        assert all(e.additional for e in await character_presentation.library_cast(db, issues[1]))
        assert not db.dirty and not db.new and not db.deleted


async def test_locg_qualified_names_need_the_credited_alias_or_id(identity_probe_db):
    from datetime import UTC, datetime

    from pullbox.models.metadata_baseline import IssueMetadataBaseline
    from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, MetadataValues
    from pullbox.services.relationship_projection import character_memberships

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, issues, lid, _ = await roster(db, rival=True)
        labels = ("Knockout (Sarah)", "Knockout (LOCG #17477)", "Knockout (LOCG #999)")
        snapshot = MetadataSnapshot(
            entity_kind="issue",
            identities=(),
            values=MetadataValues(characters=labels),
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
        db.add(
            IssueMetadataBaseline(
                issue_id=issues[0], revision=1, snapshot_json=snapshot.model_dump_json()
            )
        )
        for pos, name in enumerate(labels):
            db.add(IssueAppearance(issue_id=issues[0], kind="characters", position=pos, name=name))
        await db.flush()
        casts, groups = await character_memberships(db, issues)
        first, second, last = casts[issues[0]].saved
        assert first[1] == lid and groups[second[1]][0].external_id == "17477"
        assert last[1] is None


async def test_gcd_name_detail_is_not_a_profile_id(identity_probe_db, tmp_path):
    from pullbox.services.relationship_projection import character_memberships
    from tests.integration.metadata_identity.test_character_providers import (
        linked_catalog,
        refresh,
        seed_gcd_link,
    )

    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    await refresh(factory, iid, linked_catalog(tmp_path / "gcd.db"))
    async with factory.begin() as db:
        db.add(
            IssueAppearance(
                issue_id=iid,
                kind="characters",
                position=500,
                name="Collision",
                source="gcd_local",
                resource_id="60",
            )
        )
        await db.flush()
        casts, groups = await character_memberships(db, [iid])
        saved = dict(casts[iid].saved)
        assert saved["Alias"] is not None and groups[saved["Alias"]][0].external_id == "60"
        assert saved["Collision"] is None


async def test_spelling_upgrade_is_not_a_truncated_credit_list(identity_probe_db):
    from pullbox.schemas.creator import billing
    from pullbox.services.creator_registry import index_credits, keyed

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await credits(db, count=1, providers=("locg",), roles=("colourist",))
        old = (await db.scalars(select(CreatorCredit))).one()
        (entry,) = billing("71", "Kurt Busiek", "Colourist")
        old.role = "colourist"
        old.credit_key = next(iter(keyed((entry.model_copy(update={"role": old.role}),))))
        await db.flush()
        fresh = (entry, *billing("71", "Kurt Busiek", "Inker"))
        for _ in range(2):
            await index_credits(db, 1, "locg", "1", "42", fresh)
            await db.flush()
        assert sorted(await db.scalars(select(CreatorCredit.raw_role))) == ["Colourist", "Inker"]
        assert await db.get(CreatorCredit, old.id) is old


async def test_compatible_cover_role_must_verify_both_printings(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        codes = ["84428401288102011", "84428401288103011"]
        await credits(
            db, scope="cover", roles=("Cover Colourist", "Colorist"), covers=(codes, codes)
        )
        (match,) = creator_links.links(await creator_links.evidence(db))
        assert match.automatic
        row = (await db.scalars(select(CreatorCredit).order_by(CreatorCredit.id))).first()
        row.cover_upc = None
        await db.flush()
        (review,) = creator_links.links(await creator_links.evidence(db))
        assert not review.automatic
