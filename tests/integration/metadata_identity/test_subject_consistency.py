"""Only saved issue relationships participate in navigation and library exports."""

from datetime import UTC, datetime

from sqlalchemy import select, update

from pullbox.models import Issue, IssueContent
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.schemas.metadata_issue_universes import universe_choices
from pullbox.services import editor_observations
from pullbox.services import subject_relationships as subjects
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.utilities.export_relationships import issue_lists
from tests.integration.metadata_identity.test_issue_subject_editor import edited, review, setup
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import seed
from tests.integration.metadata_identity.test_subject_registry import picked


async def test_confirmed_alias_not_story_or_lost_link(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    iid, view = await setup(factory, tmp_path)
    (team,) = view.subject_options["teams"].profiles
    alias = "Watch, Inc"
    fields = {"teams", "team_profiles", "universe_profiles"}
    async with factory.begin() as db:
        before, _ = await issue_lists(db, [iid], fields)
        (original,) = before[iid]["team_profiles"]
        assert original["name"] == "Watch"
        (world,) = before[iid]["universe_profiles"]
        await save_issue_library(
            db,
            iid,
            review(
                view,
                universes=dict(source="clear", protect=True),
                teams=edited(view, "teams", "Local\n" + alias, dict(name=alias, profile=team.key)),
            ),
        )
        exported, _ = await issue_lists(db, [iid], fields)
        assert exported[iid]["teams"] == ("Local", alias)
        local, linked = exported[iid]["team_profiles"]
        assert local == {"name": "Local"}
        assert linked["name"] == alias
        assert not exported[iid].get("universe_profiles")

        sid = linked["profile_id"]
        assert sid == original["profile_id"]
        assert await subjects.list_issues(db, world["profile_id"], limit=10, offset=0) is None
        result = await subjects.list_issues(db, sid, limit=10, offset=0)
        assert result.total == 1 and result.items[0].saved_names == [alias]
        await db.execute(update(IssueContent).values(content_kind="supplement"))
        assert await subjects.list_issues(db, sid, limit=10, offset=0) is None
        row = (await subjects.read(db, [iid]))[iid][-1]
        assert row.name == alias and row.stale and row.profile_id is None
        exported, _ = await issue_lists(db, [iid], fields)
        assert exported[iid]["team_profiles"] == [local, {"name": alias}]


async def test_library_subjects_typed_paged_and_reverified(identity_probe_db):

    _, factory, _ = identity_probe_db
    sid, _, data = await seed(factory, count=2)
    async with factory.begin() as db:
        ids = list(await db.scalars(select(Issue.id).order_by(Issue.id)))
        for iid, profile in zip(ids, data.issues, strict=True):
            profile.list_choices = {"teams": ("Capes, Inc",), "locations": ("Denver, Colorado",)}
            profile.resource_ids = {k: ("70",) for k in ("teams", "locations", "universes")}
            profile.universe_choices = universe_choices([{"name": "Earth", "designation": "1"}])
            edits = {k: picked(profile, iid, k) for k in profile.resource_ids}
            view = await read_issue_library(db, iid)
            await save_issue_library(db, iid, review(view, **edits))
        rows = await subjects.read(db, ids)
        assert len({r.profile_id for r in rows[ids[0]] if r.profile_id}) == 3
        for row in rows[ids[0]]:
            result = await subjects.list_issues(db, row.profile_id, limit=1, offset=1)
            assert result.total == 2 and not result.has_more
            assert result.items[0].id == ids[1] and result.items[0].saved_names == [row.label]
        await db.execute(
            update(SeriesExternalIdentity)
            .where(SeriesExternalIdentity.series_id == sid)
            .values(verification_state="stale")
        )
        lost = await subjects.read(db, ids)
        reopened = await read_issue_library(db, ids[0])
        for field in ("teams", "locations", "universes"):
            (row,) = reopened.subject_options[field].members
            assert row.native and row.identity_label == "Review lost link"
        assert all(r.profile_id is None and r.stale for i in ids for r in lost[i])
        assert [r.label for r in lost[ids[0]]] == ["Capes, Inc", "Denver, Colorado", "Earth (1)"]


async def test_confirmation_needs_current_comparison_and_keeps_local_designation(identity_probe_db):
    _, factory, _ = identity_probe_db
    sid, iid, data = await seed(factory)
    profile = data.issues[0]
    profile.universe_choices = universe_choices([{"name": "World", "designation": "01"}])
    profile.resource_ids = {"universes": ("41",)}
    async with factory.begin() as db:
        links = await editor_observations.issue_bindings(db, iid, sid)
        await editor_observations.remember(db, links, profile, datetime.now(UTC))
        view = await read_issue_library(db, iid)
        (world,) = view.subject_options["universes"].profiles
        pair = dict(name="Earth", designation="02")
        values = [dict(name="Earth", designation="01"), pair]
        edit = edited(view, "universes", values, dict(**pair, profile=world.key))
        await save_issue_library(db, iid, review(view, universes=edit))
        local, linked = (await subjects.read(db, [iid]))[iid]
        assert linked.label == "Earth (02)" and linked.profile_id
        assert not local.profile_id and local.label == "Earth (01)"
        fields = {"universe_profiles"}
        entries, _ = await issue_lists(db, [iid], fields)
        assert entries[iid]["universe_profiles"] == [
            values[0],
            dict(**pair, profile_id=linked.profile_id),
        ]
        await db.execute(
            update(SeriesExternalIdentity).values(revision=SeriesExternalIdentity.revision + 1)
        )
        kept, lost = (await subjects.read(db, [iid]))[iid]
        assert kept == local and lost.stale and lost.label == linked.label and not lost.profile_id
        assert await subjects.list_issues(db, linked.profile_id, limit=10, offset=0) is None
