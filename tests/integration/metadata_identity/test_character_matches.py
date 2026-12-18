"""Character matches never replace provider assertions or story credits."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import delete, select, update

from pullbox.models import (
    CharacterMatch,
    CharacterOccurrence,
    ContentAppearance,
    Issue,
    LibraryCharacter,
    Series,
)
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_catalog import LocgContent
from pullbox.schemas.metadata_sources import IndexedAppearance
from pullbox.services import character_issues, character_links, character_presentation
from pullbox.services import character_matches as service
from pullbox.services.metadata_issue_contents import save_index


async def roster(
    db,
    *,
    count=2,
    rival=False,
    kind="story",
    name="Knockout",
    alternate="Sarah",
    title="Capes test",
    cv_id="1394",
    locg_id="17476",
    cv_name="Knockout",
):
    series = Series(title=title, sort_title=title)
    person = LibraryCharacter(
        source="comicvine_api", name=cv_name, universe_id="", external_id=cv_id
    )
    db.add_all([series, person])
    await db.flush()
    parents = {}
    for ns in ("locg", "comicvine"):
        attrs = dict(
            identity_namespace=ns, verification_state="verified", evidence_kind="user_selection"
        )
        parents[ns] = SeriesExternalIdentity(
            series_id=series.id, external_id=str(series.id), **attrs
        )
        db.add(parents[ns])
    ids = []
    for number in range(1, count + 2):
        issue = Issue(series_id=series.id, issue_number=number)
        db.add(issue)
        await db.flush()
        ids.append(issue.id)
        for ns, parent in parents.items():
            if number > count and ns == "locg":
                continue
            link = IssueExternalIdentity(
                issue_id=issue.id,
                external_id=str(issue.id),
                identity_namespace=ns,
                verification_state="verified",
                evidence_kind="user_selection",
            )
            db.add(link)
            await db.flush()
            if ns == "comicvine":
                db.add(
                    CharacterOccurrence(
                        parent_id=parent.id,
                        identity_id=link.id,
                        character_id=person.id,
                        occurrence_key=person.external_id,
                    )
                )
        if number <= count:
            cast = tuple(
                IndexedAppearance(
                    kind="characters",
                    name=name,
                    alternate_name=alt,
                    external_id=key,
                    resource_external_id=key,
                    universe_external_id="110",
                    role="Main",
                )
                for key, alt in (
                    [(locg_id, alternate), ("17477", "Rival")] if rival else [(locg_id, alternate)]
                )
            )
            story = LocgContent(
                external_id=str(issue.id),
                sequence_number=1,
                content_kind=kind,
                content_type=kind,
                title_inferred=False,
                page_count_uncertain=False,
                appearances=(
                    *cast,
                    IndexedAppearance(
                        kind="universes",
                        name="Invincible Universe",
                        external_id="110",
                        resource_external_id="110",
                    ),
                ),
            )
            await save_index(db, issue.id, "locg", str(issue.id), str(series.id), (story,))
    await db.flush()
    locg = await db.scalar(
        select(LibraryCharacter.id).where(
            LibraryCharacter.external_id == locg_id, LibraryCharacter.source == "locg"
        )
    )
    return series.id, ids, locg, person.id


async def add_gcd(db, sid, iid, *, rival=False, name="Knockout"):
    attrs = dict(
        identity_namespace="gcd", verification_state="verified", evidence_kind="user_selection"
    )
    parent = SeriesExternalIdentity(series_id=sid, external_id="2999", **attrs)
    link = IssueExternalIdentity(issue_id=iid, external_id="9000", **attrs)
    db.add_all([parent, link])
    await db.flush()
    people = []
    for key in ["91", "92"] if rival else ["91"]:
        person = LibraryCharacter(source="gcd_local", external_id=key, universe_id=key, name=name)
        db.add(person)
        await db.flush()
        db.add(
            CharacterOccurrence(
                parent_id=parent.id, identity_id=link.id, character_id=person.id, occurrence_key=key
            )
        )
        people.append(person.id)
    await db.flush()
    return people


@pytest.mark.parametrize("reverse", [False, True])
async def test_grouped_provider_decisions_round_trip(identity_probe_db, reverse):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, issues, lid, cid = await roster(db)
        (gid,) = await add_gcd(db, sid, issues[0])
        metron = await add_metron(db, issues)
        metron.name = "Knockout"
        metron.checked_at = datetime.now(UTC)
        mid = metron.id
    order = [cid, gid, mid] if not reverse else [mid, gid, cid]
    members = {lid}
    for index, target in enumerate(order):
        async with factory.begin() as db:
            plan = await service.preview(db, sid, 1)
            assert plan.counts["suggested"] == 1
            assert len(plan.groups) == 1 and len(plan.groups[0].rows) == 3
            item = next(row for row in plan.items if row.target[0].id == target)
            if index == 0:
                stale = next(row.token for row in plan.items if row.target[0].id == gid)
            elif index == 1:
                with pytest.raises(ValueError):
                    await service.decide(db, 1, stale, "confirm")
            await service.decide(db, 1, item.token, "confirm")
        members.add(target)
        async with factory.begin() as db:
            for member in members:
                group = (await character_links.profile_groups(db, {member}))[member]
                assert {p.id for p in group} == members
                assert not await character_links.links_for(db, group)
    async with factory.begin() as db:
        (cast,) = await character_presentation.issue_cast(db, issues[0])
        assert len(cast.credits) == 4
        for key in members:
            result = await character_issues.list_issues(
                db,
                key,
                role=None,
                include_linked=True,
                include_supplemental=False,
                limit=10,
                offset=0,
            )
            assert result.total == 3
        plan = await service.preview(db, sid, 1, view="confirmed")
        assert plan.counts == {"suggested": 0, "confirmed": 1, "rejected": 0}
        assert len(plan.items) == 3
        undo = next(row for row in plan.items if row.target[0].id == gid)
        await service.decide(db, 1, undo.token, "undo")
    async with factory.begin() as db:
        groups = await character_links.profile_groups(db, members)
        for key in members:
            assert {p.id for p in groups[key]} == ({gid} if key == gid else members - {gid})
        (pending,) = (await service.preview(db, sid, 1)).items
        assert pending.target[0].id == gid
        await service.decide(db, 1, pending.token, "reject")
    async with factory.begin() as db:
        assert len((await character_links.profile_groups(db, {cid}))[cid]) == 3
        plan = await service.preview(db, sid, 1, view="rejected")
        assert len(plan.items) == 1 and len(plan.groups[0].rows) == 3
        await service.decide(db, 1, plan.items[0].token, "undo")
    async with factory.begin() as db:
        assert len((await character_links.profile_groups(db, {cid}))[cid]) == 3
        assert len((await service.preview(db, sid, 1)).items) == 1


async def test_manual_choice_is_not_a_metron_claim_across_universes(identity_probe_db):
    from pullbox.api.v1.covers import get_character

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, issues, lid, cid = await roster(db)
        gid, other = await add_gcd(db, sid, issues[0], rival=True)
        (await db.get(LibraryCharacter, other)).external_id = "91"
        metron = await add_metron(db, issues)
        metron.name = "Knockout"
        metron.checked_at = datetime.now(UTC)
        metron.relationships = {"cv_id": "1394", "gcd_id": "91"}
        mid = metron.id
    for target in (mid, gid):
        async with factory.begin() as db:
            plan = await service.preview(db, sid, 1)
            row = next(r for r in plan.items if r.target[0].id == target)
            await service.decide(db, 1, row.token, "confirm")
    async with factory.begin() as db:
        profile = await get_character(lid, object(), db)
        assert {p.id for p in profile["reviewed_locg_match"]} == {lid, mid, cid, gid}
        assert [link.target.id for link in profile["identity_links"]] == [cid]
        plan = await service.preview(db, sid, 1, view="confirmed")
        await service.decide(
            db, 1, next(r.token for r in plan.items if r.target[0].id == mid), "undo"
        )
    async with factory.begin() as db:
        groups = await character_links.profile_groups(db, {cid, gid, other})
        assert {p.id for p in groups[cid]} == {mid, cid}
        assert {p.id for p in groups[gid]} == {lid, gid}
        assert {p.id for p in groups[other]} == {other}


async def test_group_does_not_mix_same_provider_incarnations(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, issues, lid, cid = await roster(db)
        gid, other = await add_gcd(db, sid, issues[0], rival=True)
    async with factory.begin() as db:
        items = (await service.preview(db, sid, 1)).items
        await service.decide(
            db, 1, next(i.token for i in items if i.target[0].id == gid), "confirm"
        )
    async with factory.begin() as db:
        plan = await service.preview(db, sid, 1)
        assert [i.target[0].id for i in plan.items] == [cid]
        assert len((await character_links.profile_groups(db, {other}))[other]) == 1
        assert len((await character_links.profile_groups(db, {lid}))[lid]) == 2


async def test_automatic_match_undo_requires_manual_confirmation(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, issues, lid, cid = await roster(db)
    async with factory.begin() as db:
        (entry,) = await character_presentation.issue_cast(db, issues[0])
        assert {p.id for p in entry.identities} == {lid, cid}
        assert not await character_links.identity_links(db, lid)
        assert (
            await character_issues.list_issues(
                db,
                lid,
                role=None,
                include_linked=True,
                include_supplemental=False,
                limit=10,
                offset=0,
            )
        ).total == 3
        assert not (await service.preview(db, sid, 1)).items
        (auto,) = (await service.preview(db, None, 1, view="confirmed")).items
        assert auto.automatic and len(auto.shared) == 2
        await service.decide(db, 1, auto.token, "undo")
    async with factory.begin() as db:
        assert len(await character_presentation.issue_cast(db, issues[0])) == 2
        plan = await service.preview(db, sid, 1)
        (item,) = plan.items
        assert len(item.shared) == 2
        await service.decide(db, 1, item.token, "confirm")
    async with factory.begin() as db:
        assert not (await service.preview(db, None, 1)).items
        (entry,) = await character_presentation.issue_cast(db, issues[0])
        assert {p.id for p in entry.identities} == {lid, cid}
        assert len(entry.credits) == 2 and entry.roles == ("Main",)
        assert not await character_links.identity_links(db, cid)
        for key in (lid, cid):
            assert (
                await character_issues.list_issues(
                    db,
                    key,
                    role=None,
                    include_linked=True,
                    include_supplemental=False,
                    limit=10,
                    offset=0,
                )
            ).total == 3
        assert (
            await character_issues.list_issues(
                db, lid, role=None, include_supplemental=False, limit=10, offset=0
            )
        ).total == 2
        (saved,) = (await service.preview(db, None, 1, view="confirmed")).items
        assert not saved.automatic
        await service.decide(db, 1, saved.token, "undo")
    async with factory.begin() as db:
        assert len(await character_presentation.issue_cast(db, issues[0])) == 2
        assert (await service.preview(db, sid, 1)).items
        with pytest.raises(ValueError):
            await service.decide(db, 1, item.token, "confirm")


@pytest.mark.parametrize("options", [{"kind": "preview"}, {"name": "Unrelated"}])
async def test_never_suggest_unrelated_or_supplemental_credits(identity_probe_db, options):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await roster(db, **options)
        assert not (await service.preview(db, None, 1)).items
        assert not (await service.preview(db, None, 1, view="confirmed")).items


async def test_automatic_match_tracks_distinct_verified_issues_without_new_provider_reads(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, issues, lid, cid = await roster(db, name="KNOCKOUT!")
        other = await add_metron(db, issues)
        other.name = "Knockout"
        other.checked_at = datetime.now(UTC)
        other.relationships = {"cv_id": "1394"}
        stale = update(IssueExternalIdentity).where(
            IssueExternalIdentity.issue_id == issues[1],
            IssueExternalIdentity.identity_namespace == "locg",
        )
        await db.execute(stale.values(verification_state="stale"))
    async with factory.begin() as db:
        (pending,) = (await service.preview(db, sid, 1)).items
        assert len(pending.shared) == 1 and len(pending.target) == 2
        assert len((await character_links.profile_groups(db, {lid}))[lid]) == 1
        await db.execute(stale.values(verification_state="verified"))
    async with factory.begin() as db:
        with pytest.raises(ValueError):
            await service.decide(db, 1, pending.token, "confirm")
    async with factory.begin() as db:
        (auto,) = (await service.preview(db, sid, 1, view="confirmed")).items
        assert auto.automatic
        assert len((await character_links.profile_groups(db, {cid}))[cid]) == 3
        await db.execute(stale.values(verification_state="stale"))
    async with factory.begin() as db:
        assert (await service.preview(db, sid, 1)).counts["suggested"] == 1
        assert len((await character_links.profile_groups(db, {lid}))[lid]) == 1
        assert len(await character_links.identity_links(db, cid)) == 1


@pytest.mark.parametrize("reason", ["alternate", "universe", "rival", "elsewhere", "alias"])
async def test_two_appearances_never_override_conflicting_or_weak_evidence(
    identity_probe_db, reason
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, issues, lid, cid = await roster(
            db,
            rival=reason == "rival",
            name="Masked hero" if reason == "alias" else "Knockout",
            alternate="Knockout" if reason == "alias" else "Sarah",
        )
        if reason == "alternate":
            (await db.get(LibraryCharacter, cid)).alternate_name = "Jane"
        if reason == "universe":
            (await db.get(LibraryCharacter, cid)).relationships = {
                "universes": [{"name": "Earth Alpha"}]
            }
        if reason == "elsewhere":
            await add_metron(db, [issues[-1]])
    async with factory.begin() as db:
        assert len((await character_links.profile_groups(db, {lid}))[lid]) == 1
        review = await service.preview(db, sid, 1)
        assert review.counts["confirmed"] == 0
        assert len(review.items) == (2 if reason == "rival" else 1)
        assert all(r.reason for r in review.items)


async def add_metron(db, issues):
    other = LibraryCharacter(
        name="Knockout (Earth Alpha)", source="metron_api", external_id="128", universe_id=""
    )
    attrs = dict(
        identity_namespace="metron",
        verification_state="verified",
        evidence_kind="user_selection",
    )
    parent = SeriesExternalIdentity(
        series_id=(await db.get(Issue, issues[0])).series_id, external_id="77", **attrs
    )
    link = IssueExternalIdentity(issue_id=issues[0], external_id="88", **attrs)
    db.add_all([other, parent, link])
    await db.flush()
    db.add(
        CharacterOccurrence(
            character_id=other.id,
            identity_id=link.id,
            parent_id=parent.id,
            occurrence_key="128",
        )
    )
    await db.flush()
    return other


async def test_conflicting_scoped_name_is_not_a_free_match(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, issues, _, _ = await roster(db)
        await add_metron(db, issues)
        review = await service.preview(db, None, 1)
        assert review.counts["confirmed"] == 0
        (pending,) = review.items
        assert pending.target[0].source == "comicvine_api" and pending.reason


async def test_review_uses_the_credited_member_even_when_metron_only_appears_elsewhere(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, issues, lid, cid = await roster(db)
        metron = await add_metron(db, [issues[-1]])
        metron.name = "Knockout"
        metron.checked_at = datetime.now(UTC)
        metron.relationships = {"cv_id": "1394"}
    async with factory.begin() as db:
        (auto,) = (await service.preview(db, sid, 1, view="confirmed")).items
        assert auto.automatic and len(auto.target) == 2
        await service.decide(db, 1, auto.token, "undo")
    async with factory.begin() as db:
        (suggested,) = (await service.preview(db, sid, 1)).items
        await service.decide(db, 1, suggested.token, "confirm")
    async with factory.begin() as db:
        (manual,) = (await service.preview(db, sid, 1, view="confirmed")).items
        assert not manual.automatic and not manual.inactive
        assert len(manual.shared) == len(manual.target) == 2
        await service.decide(db, 1, manual.token, "undo")
    async with factory.begin() as db:
        assert len((await character_links.profile_groups(db, {lid}))[lid]) == 1
        assert len(await character_links.identity_links(db, cid)) == 1
        await db.execute(
            update(IssueExternalIdentity)
            .where(IssueExternalIdentity.identity_namespace == "metron")
            .values(verification_state="stale")
        )
    async with factory.begin() as db:
        assert len((await character_links.profile_groups(db, {lid}))[lid]) == 1
        assert (await service.preview(db, sid, 1)).counts["suggested"] == 1


async def test_rejection_sticks_when_a_second_verified_issue_arrives(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, issues, lid, _ = await roster(db)
        second = update(IssueExternalIdentity).where(
            IssueExternalIdentity.issue_id == issues[1],
            IssueExternalIdentity.identity_namespace == "locg",
        )
        await db.execute(second.values(verification_state="stale"))
    async with factory.begin() as db:
        (item,) = (await service.preview(db, sid, 1)).items
        await service.decide(db, 1, item.token, "reject")
    async with factory.begin() as db:
        await db.execute(second.values(verification_state="verified"))
    async with factory.begin() as db:
        assert len((await character_links.profile_groups(db, {lid}))[lid]) == 1
        (rejected,) = (await service.preview(db, sid, 1, view="rejected")).items
        assert len(rejected.shared) == 2
        await service.decide(db, 1, rejected.token, "undo")
    async with factory.begin() as db:
        assert (await service.preview(db, sid, 1)).counts["suggested"] == 1


async def test_story_only_rival_keeps_both_candidates_manual(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, _, lid, _ = await roster(db, rival=True)
        await db.execute(
            update(LibraryCharacter)
            .where(LibraryCharacter.external_id == "17477")
            .values(name="Rival", alternate_name=None)
        )
        await db.execute(
            update(ContentAppearance)
            .where(ContentAppearance.resource_external_id == "17477")
            .values(name="Rival", alternate_name="Knockout")
        )
    async with factory.begin() as db:
        assert len((await character_links.profile_groups(db, {lid}))[lid]) == 1
        plan = await service.preview(db, sid, 1)
        assert plan.counts == {"suggested": 2, "confirmed": 0, "rejected": 0}
        chosen = next(i for i in plan.items if i.locg.id == lid)
        await service.decide(db, 1, chosen.token, "confirm")
    async with factory.begin() as db:
        assert (await service.preview(db, sid, 1)).counts["suggested"] == 0
        assert len((await character_links.profile_groups(db, {lid}))[lid]) == 2


@pytest.mark.parametrize("action", ["confirm", "reject"])
async def test_review_does_not_silently_change_with_the_provider_group(identity_probe_db, action):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, issues, lid, cid = await roster(db, count=1)
        (item,) = (await service.preview(db, sid, 1)).items
        await service.decide(db, 1, item.token, action)
    async with factory.begin() as db:
        other = await add_metron(db, issues)
        other.name = "Knockout"
        other.checked_at = datetime.now(UTC)
        other.relationships = {"cv_id": "1394"}
        mid = other.id
    async with factory.begin() as db:
        assert not (await service.preview(db, sid, 1)).items
        assert len((await character_links.profile_groups(db, {lid}))[lid]) == 1
        (saved,) = (await service.preview(db, sid, 1, view=action + "ed")).items
        assert saved.inactive == (action == "confirm")
        await service.decide(db, 1, saved.token, "undo")
    async with factory.begin() as db:
        (suggestion,) = (await service.preview(db, sid, 1)).items
        assert {p.id for p in suggestion.target} == {cid, mid}
        await service.decide(db, 1, suggestion.token, "confirm")
    async with factory.begin() as db:
        assert {p.id for p in (await character_links.profile_groups(db, {cid}))[cid]} == {
            lid,
            cid,
            mid,
        }
        assert len(await character_links.identity_links(db, cid)) == 1
        metron = await db.get(LibraryCharacter, mid)
        metron.relationships = {"cv_id": "1394", "universes": [{"id": "3", "name": "Earth Alpha"}]}
    async with factory.begin() as db:
        assert len((await character_links.profile_groups(db, {lid}))[lid]) == 1
        assert len(await character_links.identity_links(db, cid)) == 1


async def test_stale_or_unverified_credits_do_not_link(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        sid, _, lid, cid = await roster(db, name="Masked hero", alternate="Knockout")
        (item,) = (await service.preview(db, sid, 1)).items
        assert item.alias
    async with factory.begin() as db:
        await db.execute(
            update(LibraryCharacter).where(LibraryCharacter.id == cid).values(name="Changed")
        )
        with pytest.raises(ValueError):
            await service.decide(db, 1, item.token, "confirm")
    async with factory.begin() as db:
        await db.execute(
            update(LibraryCharacter).where(LibraryCharacter.id == cid).values(name="Knockout")
        )
        (item,) = (await service.preview(db, sid, 1)).items
        await service.decide(db, 1, item.token, "confirm")
    async with factory.begin() as db:
        await db.execute(
            update(IssueExternalIdentity)
            .where(IssueExternalIdentity.identity_namespace == "locg")
            .values(verification_state="stale")
        )
        assert len((await character_links.profile_groups(db, {cid}))[cid]) == 1
        await db.execute(delete(LibraryCharacter).where(LibraryCharacter.id == lid))
        assert not await db.scalar(select(CharacterMatch.id))
