"""Saved cast choices are issue-local, independent of provider evidence and file roles."""

from uuid import uuid4
from zipfile import ZipFile

import pytest
from sqlalchemy import select, update

from pullbox.models import IssueAppearance, LibraryCharacter
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview, ManagedIssueReview
from pullbox.services import character_issues, character_presentation, issue_character_editor
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.services.metadata_issue_contents import save_index
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_character_reconciliation import entry
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.ui.test_creator_matches import credits


async def seed_cast(db):
    await credits(db, 2, ("locg",))
    for iid in (1, 2):
        await save_index(
            db,
            iid,
            "locg",
            str(iid),
            "42",
            (
                entry(1, "Story", "Hero", "Main"),
                entry(2, "Story Excerpt", "Guest", "Supporting", person="82"),
                entry(3, "Text Story", "Extra", None, person="83"),
            ),
        )
    await db.flush()
    return {p.name: p.id for p in await db.scalars(select(LibraryCharacter))}


def edit(view, names, assignments):
    return IssueMetadataEditorReview.model_validate(
        {
            "library_revision": view.revision,
            "edits": {
                "characters": {
                    "source": "custom",
                    "protect": False,
                    "value": "\n".join(names),
                    "cast": {"revision": view.character_options.revision, "profiles": assignments},
                }
            },
        }
    )


async def test_editor_keeps_names_and_roles_and_never_promotes_supplements(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        ids = await seed_cast(db)
        pid = ids["Hero"]
        view = await read_issue_library(db, 1)
        (profile,) = view.character_options.profiles
        assert profile.id == pid and profile.roles == ("Main",)
        other = await read_issue_library(db, 2)
        for invalid in (ids["Guest"], ids["Extra"], 987654):
            with pytest.raises(ValueError, match="verified"):
                await save_issue_library(db, 1, edit(view, ["Guest"], {"Guest": invalid}))
        with pytest.raises(ValueError, match="once"):
            await save_issue_library(db, 1, edit(view, ["A", "B"], {"A": pid, "B": pid}))
        saved = await save_issue_library(
            db, 1, edit(view, ["Hero, Jr.", "Local"], {"Hero, Jr.": pid, "Local": None})
        )
        assert saved.character_options.assigned == {"Hero, Jr.": pid, "Local": None}
        assert saved.values["characters"] == "Hero, Jr.\nLocal"
        assert (await read_issue_library(db, 2)).values == other.values
    async with factory.begin() as db:
        rows = await character_presentation.library_cast(db, 1)
        assert [(r.name, r.id) for r in rows] == [("Hero, Jr.", pid), ("Local", None)]
        _, result = await character_issues.linked_issues(db, pid, limit=20, offset=0, library=True)
        assert result.total == 1 and result.items[0].roles == ["Main"]
        assert (await db.get(LibraryCharacter, pid)).name == "Hero"
        view = await read_issue_library(db, 1)
        reorder = await save_issue_library(db, 1, edit(view, ["Local", "Hero, Jr."], {}))
        assert reorder.character_options.assigned == view.character_options.assigned
        removed = await save_issue_library(db, 1, edit(reorder, ["Local"], {}))
        assert removed.character_options.assigned == {"Local": None}
        again = await save_issue_library(db, 1, edit(removed, ["Local", "Hero, Jr."], {}))
        assert again.character_options.assigned == {"Local": None}
        assert len((await db.scalars(select(IssueAppearance))).all()) == 2


async def test_stale_cast_assignment_cannot_redirect(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        ids = await seed_cast(db)
        view = await read_issue_library(db, 1)
        saved = await save_issue_library(db, 1, edit(view, ["Hero"], {"Hero": ids["Hero"]}))
        await db.execute(
            update(LibraryCharacter)
            .where(LibraryCharacter.id == ids["Hero"])
            .values(universe_id="changed")
        )
        with pytest.raises(ValueError, match="evidence changed"):
            await save_issue_library(db, 1, edit(saved, ["Hero"], {"Hero": ids["Hero"]}))
        assert (await read_issue_library(db, 1)).character_options.stale == ("Hero",)
        assert (await character_presentation.library_cast(db, 1))[0].id is None
        await db.execute(
            update(IssueExternalIdentity)
            .where(IssueExternalIdentity.issue_id == 1)
            .values(verification_state="stale")
        )
        assert not (await issue_character_editor.options(db, 1)).profiles
        assert (await character_presentation.library_cast(db, 1))[0].id is None


async def test_changing_one_name_preserves_only_untouched_automatic_links(identity_probe_db):
    from tests.integration.metadata_identity.test_character_reconciliation import baseline

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        ids = await seed_cast(db)
        db.add(baseline(1, ("Hero",)))
        db.add(IssueAppearance(issue_id=1, kind="characters", name="Hero", position=0))
        await db.flush()
        view = await read_issue_library(db, 1)
        assert view.character_options.automatic == {"Hero": ids["Hero"]}
        saved = await save_issue_library(db, 1, edit(view, ["Local", "Hero"], {"Local": None}))
        assert saved.character_options.automatic == {"Hero": ids["Hero"]}
        assert saved.character_options.assigned == {"Local": None}
        renamed = await save_issue_library(
            db, 1, edit(saved, ["Local", "Renamed"], {"Renamed": None})
        )
        assert not renamed.character_options.automatic
        again = await save_issue_library(db, 1, edit(renamed, ["Hero"], {}))
        assert not again.character_options.automatic


async def test_typed_id_stays_with_original_name(identity_probe_db):
    from pullbox.core.metadata_identity import MetadataEntityKind
    from pullbox.schemas.metadata_sources import ComparisonSource, SourceStatus
    from pullbox.services.issue_editor_sources import _apply_choices
    from pullbox.services.metadata_editor_origins import sign_comparison
    from tests.integration.metadata_identity.test_issue_additional_library import (
        appearances,
        read,
        review,
        seed,
    )

    _, factory, _ = identity_probe_db
    _, iid, data = await seed(factory, count=1)
    profile = data.issues[0]
    profile.list_choices = {"characters": ("Alex", "Jo")}
    profile.resource_ids = {"characters": ("21", "8")}
    row = ComparisonSource(source=profile.source, label="Metron", status=SourceStatus.OK)
    _apply_choices(row, profile, iid)
    sign_comparison(
        row, MetadataEntityKind.ISSUE, iid, profile.external_id, profile.series_external_id
    )
    original = await read(factory, iid)
    async with factory.begin() as db:
        saved = await save_issue_library(
            db,
            iid,
            review(
                original,
                characters=dict(
                    source="custom",
                    value=row.values["characters"],
                    protect=False,
                    selection=dict(
                        source=row.source,
                        proof=row.proofs["characters"],
                        resource_ids=row.resource_ids["characters"],
                    ),
                ),
            ),
        )
        with pytest.raises(ValueError, match="already has a provider ID"):
            await save_issue_library(db, iid, edit(saved, ["Alex", "Jo"], {"Jo": None}))
        replaced = await save_issue_library(db, iid, edit(saved, ["Jo", "New"], {"New": None}))
        assert replaced.character_options.identified == ("Jo",)
        assert replaced.source_labels["characters"] == "Custom"
        await save_issue_library(
            db, iid, review(replaced, characters=dict(source="library", protect=True))
        )
    assert await appearances(factory, iid) == [
        ("characters", 0, "Jo", "metron_api", "8"),
        ("characters", 1, "New", None, None),
    ]


async def test_explicit_local_cast_is_not_a_supplemental_repair(identity_probe_db):
    from pullbox.services.character_reconciliation import preview
    from tests.integration.metadata_identity.test_character_reconciliation import supplemental

    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await credits(db, 1, ("locg",))
        await supplemental(db)
        assert (await preview(db)).total == 2
        aid = await db.scalar(select(IssueAppearance.id).where(IssueAppearance.name == "Guest"))
        pending = await issue_character_editor.preview(db, 1, 1, aid)
        assert not pending.options
        await issue_character_editor.decide(db, 1, 1, aid, pending.token, "local")
        assert (await preview(db)).total == 1
        assert (await db.get(IssueAppearance, aid)).name == "Guest"
        kept = await issue_character_editor.preview(db, 1, 1, aid)
        await issue_character_editor.decide(db, 1, 1, aid, kept.token, "undo")
        assert (await preview(db)).total == 2


async def test_file_save_preserves_local_character_decision(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        async with factory() as db:
            view = await read_issue_library(db, iid)
            change = edit(view, ["New Character"], {"New Character": None})
            review = ManagedIssueReview.model_validate(change.model_dump())
            report = (await prepare_file_metadata(db, iid, editor=review)).preview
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
                editor=review,
            )
            == "written"
        )
        with ZipFile(path) as archive:
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                assert b"New Character" in archive.read(name)
        async with factory() as db:
            current = await read_issue_library(db, iid)
            assert current.character_options.assigned == {"New Character": None}
