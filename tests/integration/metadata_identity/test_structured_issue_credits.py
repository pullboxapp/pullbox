"""Issue-local billing must not rename a profile or redirect a different credit."""

from uuid import uuid4
from zipfile import ZipFile

import pytest
from sqlalchemy import select, update

from pullbox.models import (
    Creator,
    CreatorCredit,
    IssueCreator,
    IssueCreatorDecision,
    IssueExternalIdentity,
)
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview, ManagedIssueReview
from pullbox.services import creator_presentation
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.ui.test_creator_matches import credits


async def test_file_save_preserves_local_credit_decision(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        async with factory() as db:
            view = await read_issue_library(db, iid)
            change = edit(view, "Manual Byline | writer", {"Manual Byline": None})
            review = ManagedIssueReview.model_validate(change.model_dump())
            report = (await prepare_file_metadata(db, iid, editor=review)).preview
            assert report.ready
        result = await write_file_metadata(
            factory,
            iid,
            report.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=review,
        )
        assert result == "written"
        with ZipFile(path) as archive:
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                assert b"Manual Byline" in archive.read(name)
        async with factory() as db:
            current = await read_issue_library(db, iid)
            assert current.creator_options.assigned == {"Manual Byline": None}


def edit(view, value, assignments):
    return IssueMetadataEditorReview.model_validate(
        {
            "library_revision": view.revision,
            "edits": {
                "credits": {
                    "source": "custom",
                    "protect": True,
                    "value": value,
                    "billing": {"revision": view.creator_options.revision, "profiles": assignments},
                }
            },
        }
    )


async def test_edit_byline_and_multiple_targets(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, people = await credits(db, 2, ("comicvine",), names=("Xermanico",), roles=("artist",))
        profile = people["comicvine"]
        original = await read_issue_library(db, 1)
        assert [p.id for p in original.creator_options.profiles] == [profile.id]
        other = await read_issue_library(db, 2)
        saved = await save_issue_library(
            db,
            1,
            edit(
                original,
                "Xer, A. | penciler, inker\nLocal | cover artist",
                {"Xer, A.": profile.id, "Local": None},
            ),
        )
        assert saved.values["credits"] == "Local | cover artist\nXer, A. | inker, penciller"
        assert saved.creator_options.assigned == {"Xer, A.": profile.id, "Local": None}
        assert "credits" in saved.protected_fields
        assert profile.name == "Xermanico"
        assert (await read_issue_library(db, 2)).values == other.values
    async with factory.begin() as db:
        cards = await creator_presentation.issue_cards(db, 1)
        assert {(c.name, c.role, c.profile_id) for c in cards if not c.additional} == {
            ("Xer, A.", "inker, penciller", profile.id),
            ("Local", "cover artist", None),
        }
        current = await read_issue_library(db, 1)
        await save_issue_library(
            db,
            1,
            edit(
                current,
                "Xer, A. | inker, penciller",
                {},
            ),
        )
        assert (await db.scalars(select(IssueCreatorDecision))).one().profile_id == profile.id
    async with factory.begin() as db:
        await db.execute(update(CreatorCredit).values(scope="supplement"))
        cards = await creator_presentation.issue_cards(db, 1)
        assert cards[0].profile_id is None
        assert cards[0].name == "Xer, A."
        view = await read_issue_library(db, 1)
        assert view.creator_options.stale == ("Xer, A.",)
        assert "Xer, A." not in view.creator_options.assigned


@pytest.mark.parametrize(
    ("value", "use_profile"),
    [
        ("New | writer", True),
        ("New | invented", False),
        ("New | ", False),
        ("Other | cover artist", True),
    ],
)
async def test_editor_rejects_wrong_scope_unknown_role_and_missing_byline(
    identity_probe_db, value, use_profile
):
    _, factory, _ = identity_probe_db
    with pytest.raises(ValueError):
        async with factory.begin() as db:
            _, people = await credits(db, 1, ("comicvine",), roles=("artist",), scope="cover")
            view = await read_issue_library(db, 1)
            assert view.creator_options.profiles[0].targets == ("cover",)
            await save_issue_library(
                db, 1, edit(view, value, {"New": people["comicvine"].id if use_profile else None})
            )


async def test_changing_evidence_invalidates_open_creator_editor(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, people = await credits(db, 1, ("comicvine",))
        view = await read_issue_library(db, 1)
        change = edit(view, "K. Busiek | writer", {"K. Busiek": people["comicvine"].id})
        await db.execute(update(CreatorCredit).values(credited_as="Another credit"))
    with pytest.raises(ValueError, match=r"[Rr]eopen"):
        async with factory.begin() as db:
            await save_issue_library(db, 1, change)


async def test_existing_foreign_creator_cannot_be_redirected_in_preview(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        async with factory.begin() as db:
            author = Creator(name="Original", comicvine_id=821)
            db.add(author)
            await db.flush()
            db.add(IssueCreator(issue_id=iid, creator_id=author.id, role="writer"))
        before = path.read_bytes()
        async with factory() as db:
            view = await read_issue_library(db, iid)
            review = edit(view, "Original | inker", {"Original": None})
            with pytest.raises(ValueError, match="distinct byline"):
                await prepare_file_metadata(db, iid, editor=review)
        assert path.read_bytes() == before


async def test_profile_only_change_and_return_to_automatic(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, people = await credits(db, 1, ("comicvine",))
        view = await read_issue_library(db, 1)
        value = "Credited Alias | writer"
        saved = await save_issue_library(db, 1, edit(view, value, {"Credited Alias": None}))
        assigned = await save_issue_library(
            db, 1, edit(saved, value, {"Credited Alias": people["comicvine"].id})
        )
        assert assigned.creator_options.assigned == {"Credited Alias": people["comicvine"].id}
        auto = await save_issue_library(db, 1, edit(assigned, value, {"Credited Alias": "auto"}))
        assert auto.creator_options.assigned == {}
        assert auto.values["credits"] == value


async def test_unlisted_manual_role_cannot_bypass_the_picker(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await credits(db, 1, ("comicvine",))
        view = await read_issue_library(db, 1)
        with pytest.raises(ValueError, match="supported role"):
            await save_issue_library(db, 1, edit(view, "Extra | invented", {}))


@pytest.mark.parametrize("scope", ["story", "cover"])
async def test_assist_suggestion_requires_same_issue_evidence_and_never_links(
    identity_probe_db, scope
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await credits(db, 2, ("gcd",), names=("Inês Amaro",), roles=("color assists",), scope=scope)
        creator = Creator(name="Ines Amaro")
        db.add(creator)
        await db.flush()
        for iid in (1, 2):
            db.add(IssueCreator(issue_id=iid, creator_id=creator.id, role="assistant, colorist"))
        await db.flush()
        await db.execute(
            update(CreatorCredit)
            .where(
                CreatorCredit.identity_id.in_(
                    select(IssueExternalIdentity.id).where(IssueExternalIdentity.issue_id == 2)
                )
            )
            .values(role="colorist")
        )
        view = await read_issue_library(db, 1)
        assert view.creator_options.assigned == {}
        assert view.values["credits"] == "Ines Amaro | assistant, colorist"
        hints = view.creator_options.role_suggestions
        if scope == "story":
            assert hints["Ines Amaro"].role == "color assists"
            assert "GCD" in hints["Ines Amaro"].source
        else:
            assert not hints
        assert not (await read_issue_library(db, 2)).creator_options.role_suggestions
        saved = await save_issue_library(
            db, 1, edit(view, "Ines Amaro | assistant, colorist, writer", {"Ines Amaro": "auto"})
        )
        assert saved.values["credits"] == "Ines Amaro | assistant, colorist, writer"
        assert not saved.creator_options.assigned
