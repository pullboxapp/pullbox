"""Qualify saved subject relationships across refresh, unlink and file recovery."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml import ElementTree
from sqlalchemy import delete, select

from pullbox.models import Issue
from pullbox.models.metadata_identity import IssueProviderObservation
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.schemas.metadata_issue_universes import universe_choices
from pullbox.services import editor_observations, issue_file_metadata, subject_relationships
from pullbox.services.issue_library_editor import (
    issue_editor_state,
    read_issue_library,
    save_issue_library,
)
from pullbox.services.issue_unlink_library import apply_unlink, project_unlink
from pullbox.services.metadata_series_refresh import refresh_series_from_sources
from pullbox.utilities.export_catalog import export_records
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_content_appearances import appearances
from tests.integration.metadata_identity.test_issue_content_rating import review
from tests.integration.metadata_identity.test_issue_contents import refresh
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_issue_subject_editor import edited
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import (
    RefreshAdapter,
    refresh_registry,
    seed,
)
from tests.integration.metadata_identity.test_subject_registry import picked
from tests.unit.test_metadata_source_reads import issue_row

FIELDS = {
    "teams": "team_profiles",
    "locations": "location_profiles",
    "universes": "universe_profiles",
}
LOCAL = {
    "teams": "Capes, Inc",
    "locations": "Denver, Colorado",
    "universes": [{"name": "Earth", "designation": "01"}, {"name": "Earth", "designation": "02"}],
}


async def remember(db, iid, sid, profile):
    profile.list_choices = {"teams": ("Capes",), "locations": ("Denver",)}
    profile.universe_choices = universe_choices([{"name": "World", "designation": "2"}])
    # The same digits are independent in all three resource namespaces.
    profile.resource_ids = {k: ("1457",) for k in FIELDS}
    bindings = await editor_observations.issue_bindings(db, iid, sid)
    await editor_observations.remember(db, bindings, profile, datetime.now(UTC))


def confirmed(view):
    edits = {}
    for field, value in LOCAL.items():
        (option,) = view.subject_options[field].profiles
        label = value[-1] if field == "universes" else {"name": value}
        edit = edited(view, field, value, dict(**label, profile=option.key))
        edits[field] = {**edit, "protect": True}
    return review(view, **edits)


async def test_same_gcd_group_in_two_universes_needs_an_explicit_choice(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    path = appearances(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as catalog, catalog:
        catalog.execute("INSERT INTO gcd_universe VALUES(71,'World','Earth-3',0)")
        catalog.execute("INSERT INTO gcd_group_character VALUES(2,101,8,71,'Other',0)")
    await refresh(factory, iid, path)
    async with factory.begin() as db:
        view = await read_issue_library(db, iid)
        options = view.subject_options["teams"].profiles
        assert len(options) == 2 and {p.name for p in options} == {"Watch"}
        assert not any(
            row.profile_id
            for row in (await subject_relationships.read(db, [iid]))[iid]
            if row.kind == "teams"
        )
        profiles = set()
        for option in options:
            alias = "Local Watch"
            change = edited(view, "teams", alias, dict(name=alias, profile=option.key))
            view = await save_issue_library(db, iid, review(view, teams=change))
            rows = (await subject_relationships.read(db, [iid]))[iid]
            (team,) = [r for r in rows if r.kind == "teams"]
            assert team.profile_id and team.profile_id not in profiles and team.name == alias
            for previous in profiles:
                assert (
                    await subject_relationships.list_issues(db, previous, limit=1, offset=0) is None
                )
            profiles.add(team.profile_id)
            page = await subject_relationships.list_issues(db, team.profile_id, limit=1, offset=0)
            assert page.total == 1 and page.items[0].saved_names == [alias]


async def test_subject_unlink_preserves_locked_aliases_and_sibling_links(identity_probe_db):
    _, factory, _ = identity_probe_db
    sid, iid, data = await seed(factory, count=2)
    async with factory.begin() as db:
        ids = list(await db.scalars(select(Issue.id).order_by(Issue.id)))
        for key, profile in zip(ids, data.issues, strict=True):
            await remember(db, key, sid, profile)
            view = await read_issue_library(db, key)
            await save_issue_library(db, key, confirmed(view))
    async with factory.begin() as db:
        saved = await subject_relationships.read(db, ids)
        assert saved[iid] == saved[ids[1]]
        profiles = {r.profile_id for r in saved[iid] if r.profile_id}
        assert len(profiles) == 3
        state = await issue_editor_state(db, iid)
        (link,) = state.issues[0].identities
        intent, after = await project_unlink(db, state, link, 1)
        assert await subject_relationships.read(db, ids) == saved
        await apply_unlink(db, state, intent, after)
    async with factory() as db:
        reopened = await read_issue_library(db, iid)
        assert FIELDS.keys() <= set(reopened.protected_fields)
        result = await subject_relationships.read(db, ids)
        assert result[ids[1]] == saved[ids[1]]
        assert result[iid] == [row.model_copy(update={"profile_id": None}) for row in saved[iid]]
        for pid in profiles:
            page = await subject_relationships.list_issues(db, pid, limit=1, offset=0)
            assert page.total == 1 and page.items[0].id == ids[1]
        first, second = await export_records(db, list(FIELDS.values()), "issues")
        for column in FIELDS.values():
            assert all("profile_id" not in row for row in first[column])
            assert second[column][-1]["profile_id"] in profiles


async def test_protected_subject_clears_survive_refresh_without_reviving_ids(identity_probe_db):
    _, factory, _ = identity_probe_db
    sid, iid, data = await seed(factory)
    profile = data.issues[0]
    async with factory.begin() as db:
        await remember(db, iid, sid, profile)
        view = await read_issue_library(db, iid)
        choices = {k: picked(profile, iid, k) for k in FIELDS}
        saved = await save_issue_library(db, iid, review(view, **choices))
        assert all(saved.subject_options[k].members[0].native for k in FIELDS)
        clears = {k: dict(source="clear", protect=True) for k in FIELDS}
        await save_issue_library(db, iid, review(saved, **clears))
    async with factory() as db:
        await refresh_series_from_sources(db, sid, registry=refresh_registry(RefreshAdapter(data)))
        await db.commit()
    async with factory.begin() as db:
        blank = await read_issue_library(db, iid)
        assert FIELDS.keys() <= set(blank.protected_fields)
        fields = [*FIELDS, *FIELDS.values()]
        assert await export_records(db, fields, "issues") == [{k: [] for k in fields}]
        assert (await subject_relationships.read(db, [iid]))[iid] == []
        retyped = {
            k: dict(source="custom", protect=False, value=choices[k]["value"]) for k in FIELDS
        }
        await save_issue_library(db, iid, review(blank, **retyped))
    async with factory() as db:
        rows = (await subject_relationships.read(db, [iid]))[iid]
        assert len(rows) == 3
        assert not any(r.profile_id or r.stale for r in rows)


async def prepare_edit(factory, plan):
    metadata = plan.target.binding.metadata
    iid = metadata.issues[0].local_id
    async with factory.begin() as db:
        profile = issue_row(external_id="42", series_external_id="12", issue_number_text="50-X")
        await remember(db, iid, metadata.series.local_id, profile)
    async with factory() as db:
        view = await read_issue_library(db, iid)
        edit = ManagedIssueReview.model_validate(confirmed(view).model_dump())
        preview = (await issue_file_metadata.prepare_file_metadata(db, iid, editor=edit)).preview
        assert preview.ready
    return iid, edit, preview.review_key


async def publish(factory, iid, edit, key, operation):
    await issue_file_metadata.write_file_metadata(
        factory,
        iid,
        key,
        operation,
        limit=1000000,
        check_control=no_control,
        progress=no_progress,
        editor=edit,
    )


async def test_subject_evidence_lost_after_preview_blocks_publication(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        before = path.read_bytes()
        iid, edit, key = await prepare_edit(factory, plan)
        async with factory.begin() as db:
            await db.execute(delete(IssueProviderObservation))
        with pytest.raises(ValueError, match="Appearance evidence changed"):
            await publish(factory, iid, edit, key, uuid4())
        assert path.read_bytes() == before
        async with factory() as db:
            assert (await subject_relationships.read(db, [iid]))[iid] == []


async def test_interrupted_subject_publication_recovers_once_without_exporting_ids_to_xml(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        iid, edit, key = await prepare_edit(factory, plan)

        async def interrupt(*args):
            raise OSError("interrupted after publication")

        operation = uuid4()
        with monkeypatch.context() as stop:
            stop.setattr(issue_file_metadata, "finalize_archive_publication", interrupt)
            with pytest.raises(OSError, match="interrupted after publication"):
                await publish(factory, iid, edit, key, operation)
        async with factory() as db:
            assert (await subject_relationships.read(db, [iid]))[iid] == []
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = ElementTree.fromstring(archive.read("ComicInfo.xml"))
            mi = ElementTree.fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Teams") == '"Capes, Inc"'
            assert ci.findtext("Locations") == '"Denver, Colorado"'
            assert ci.find("Universes") is None
            for tag, name in (
                ("Teams/Team", "Capes, Inc"),
                ("Locations/Location", "Denver, Colorado"),
            ):
                assert [(n.text, n.get("id")) for n in mi.findall(tag)] == [(name, None)]
            assert [
                (n.findtext("Name"), n.findtext("Designation"), n.get("id"))
                for n in mi.findall("Universes/Universe")
            ] == [("Earth", "01", None), ("Earth", "02", None)]
        digest = sha256(path.read_bytes()).digest()
        original = None
        for _ in range(2):
            result = await issue_file_metadata.recover_file_metadata(factory, operation)
            assert result == issue_file_metadata.PublicationState.FINALIZED
            assert sha256(path.read_bytes()).digest() == digest
            async with factory() as db:
                saved = await read_issue_library(db, iid)
                assert FIELDS.keys() <= set(saved.protected_fields)
                rows = (await subject_relationships.read(db, [iid]))[iid]
                assert [r.label for r in rows] == [
                    "Capes, Inc",
                    "Denver, Colorado",
                    "Earth (01)",
                    "Earth (02)",
                ]
                assert (
                    not rows[2].profile_id
                    and len({r.profile_id for r in rows if r.profile_id}) == 3
                )
                (export,) = await export_records(db, list(FIELDS.values()), "files")
                for field, column in FIELDS.items():
                    assert export[column] == [
                        r.model_dump(exclude={"kind", "stale"}, exclude_none=True)
                        for r in rows
                        if r.kind == field
                    ]
                assert original is None or original == (saved.revision, rows)
                original = saved.revision, rows
