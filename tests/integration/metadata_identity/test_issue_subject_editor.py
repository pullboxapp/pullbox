"""An issue decision cannot rename evidence, cross issues or move by list position."""

from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from sqlalchemy import select, update

from pullbox.models import IssueAppearance, IssueContent, LibrarySubject, SubjectMembership
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.schemas.metadata_sources import ProviderIssueRead
from pullbox.services import editor_observations, issue_subject_editor
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import (
    issue_editor_state,
    read_issue_library,
    save_issue_library,
)
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_content_appearances import appearances
from tests.integration.metadata_identity.test_issue_content_rating import review
from tests.integration.metadata_identity.test_issue_contents import refresh
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)


def edited(view, field, value, *choices):
    return dict(
        source="custom",
        protect=False,
        value=value,
        subjects=dict(revision=view.subject_options[field].revision, choices=choices),
    )


async def setup(factory, tmp_path):
    iid, _ = await seed_gcd_link(factory)
    await refresh(factory, iid, appearances(tmp_path / "gcd.db"))
    async with factory() as db:
        return iid, await read_issue_library(db, iid)


async def test_subject_decision_preserves_alias_designation_order_and_undo(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    iid, view = await setup(factory, tmp_path)
    (team,) = view.subject_options["teams"].profiles
    (world,) = view.subject_options["universes"].profiles
    assert team.name == "Watch" and "#80" in team.label
    assert world.designation == "Earth-2"
    name = "Watch, Inc"
    pair = dict(name="Earth", designation="02")
    async with factory.begin() as db:
        saved = await save_issue_library(
            db,
            iid,
            review(
                view,
                teams=edited(view, "teams", name, dict(name=name, profile=team.key)),
                universes=edited(view, "universes", [pair], dict(**pair, profile=world.key)),
            ),
        )
        assert saved.values["teams"] == name
        again = await save_issue_library(
            db,
            iid,
            review(
                saved,
                teams=dict(source="custom", protect=False, value="Other\n" + name),
                universes=dict(
                    source="custom",
                    protect=False,
                    value=[dict(name="Earth", designation="03"), pair],
                ),
            ),
        )
        for field, profile in (("teams", team), ("universes", world)):
            assert [m.profile for m in again.subject_options[field].members] == [None, profile.key]
        assert (
            await db.scalars(
                select(LibrarySubject.name)
                .join(SubjectMembership)
                .join(IssueAppearance, SubjectMembership.appearance_id == IssueAppearance.id)
                .where(IssueAppearance.name == name)
            )
        ).one() == "Watch"
        local = await save_issue_library(
            db,
            iid,
            review(
                again,
                teams=edited(again, "teams", again.values["teams"], dict(name=name, profile=None)),
            ),
        )
        assert local.subject_options["teams"].members[1].profile is None
        assert local.values["teams"] == again.values["teams"]
        assert local.subject_options["universes"].members[1].profile == world.key
        assert local.subject_options["teams"].profiles == (team,)


async def test_stale_foreign_duplicate_and_supplemental_evidence_rejected(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    iid, view = await setup(factory, tmp_path)
    (team,) = view.subject_options["teams"].profiles
    for choices in [
        [dict(name="One", profile=view.subject_options["universes"].profiles[0].key)],
        [dict(name="Wrong", profile=team.key)],
        [dict(name=n, profile=team.key) for n in ("One", "Two")],
    ]:
        with pytest.raises(ValueError):
            async with factory.begin() as db:
                await save_issue_library(
                    db, iid, review(view, teams=edited(view, "teams", "One\nTwo", *choices))
                )
    async with factory.begin() as db:
        await db.execute(
            update(IssueContent)
            .where(IssueContent.issue_id == iid)
            .values(content_kind="supplement")
        )
        changed = await read_issue_library(db, iid)
        assert not changed.subject_options["teams"].profiles
        with pytest.raises(ValueError, match="evidence changed"):
            await save_issue_library(
                db,
                iid,
                review(
                    changed, teams=edited(view, "teams", "One", dict(name="One", profile=team.key))
                ),
            )


async def test_detach_only_matching_source_keeps_saved_metadata(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    iid, view = await setup(factory, tmp_path)
    (team,) = view.subject_options["teams"].profiles
    name = "Watch, Inc"
    async with factory.begin() as db:
        saved = await save_issue_library(
            db,
            iid,
            review(
                view,
                teams={
                    **edited(view, "teams", name, dict(name=name, profile=team.key)),
                    "protect": True,
                },
            ),
        )
        state = await issue_editor_state(db, iid)
        await issue_subject_editor.detach(db, state, {"metron_api"})
        assert (await read_issue_library(db, iid)).subject_options["teams"].members[
            0
        ].profile == team.key
        await issue_subject_editor.detach(db, state, {"gcd_local"})
        reopened = await read_issue_library(db, iid)
        assert reopened.subject_options["teams"].members[0].profile is None
        assert reopened.source_labels["teams"] == saved.source_labels["teams"]
        assert reopened.values["teams"] == name and "teams" in reopened.protected_fields


async def test_typed_provider_choice_is_not_reassignable(identity_probe_db):
    from tests.integration.metadata_identity.test_series_refresh import seed
    from tests.integration.metadata_identity.test_subject_registry import picked

    _, factory, _ = identity_probe_db
    _, iid, data = await seed(factory, count=1)
    profile = data.issues[0]
    profile.list_choices = {"locations": ("Denver, Colorado",)}
    profile.resource_ids = {"locations": ("14",)}
    async with factory.begin() as db:
        view = await read_issue_library(db, iid)
        saved = await save_issue_library(
            db, iid, review(view, locations=picked(profile, iid, "locations"))
        )
        (row,) = saved.subject_options["locations"].members
        assert row.native and "Metron #14" in row.identity_label
        with pytest.raises(ValueError, match="cannot be reassigned"):
            await save_issue_library(
                db,
                iid,
                review(
                    saved,
                    locations=edited(
                        saved, "locations", row.name, dict(name=row.name, profile=None)
                    ),
                ),
            )


async def test_file_save_keeps_commas_and_confirmed_decision(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        name = "Denver, Colorado"
        async with factory.begin() as db:
            bindings = await editor_observations.issue_bindings(
                db, iid, plan.target.binding.metadata.series.local_id
            )
            await editor_observations.remember(
                db,
                bindings,
                ProviderIssueRead.model_validate(
                    dict(
                        source="metron_api",
                        identity_namespace="metron",
                        external_id="42",
                        series_external_id="12",
                        issue_number_text="50-X",
                        list_choices={"locations": ["Denver"]},
                        resource_ids={"locations": ["1457"]},
                    )
                ),
                datetime.now(UTC),
            )
        async with factory() as db:
            view = await read_issue_library(db, iid)
            (place,) = view.subject_options["locations"].profiles
            change = review(
                view, locations=edited(view, "locations", name, dict(name=name, profile=place.key))
            )
            edit = ManagedIssueReview.model_validate(change.model_dump())
            report = (await prepare_file_metadata(db, iid, editor=edit)).preview
            assert report.ready
        assert (
            await write_file_metadata(
                factory,
                iid,
                report.review_key,
                uuid4(),
                limit=1000000,
                check_control=no_control,
                progress=no_progress,
                editor=edit,
            )
            == "written"
        )
        with ZipFile(path) as archive:
            assert b'"Denver, Colorado"' in archive.read("ComicInfo.xml")
            xml = archive.read("MetronInfo.xml")
            assert b"Denver, Colorado" in xml and b"1457" not in xml
        async with factory() as db:
            (row,) = (await read_issue_library(db, iid)).subject_options["locations"].members
            assert row.name == name and row.profile == place.key
            assert row.identity_label == "Metron #1457"
