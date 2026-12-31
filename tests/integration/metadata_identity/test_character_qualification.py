"""Cross-session qualification of issue-local cast choices and paired publication."""

import hashlib
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml import ElementTree
from sqlalchemy import select

from pullbox.models import IssueAppearance, IssueCharacterDecision, LibraryCharacter
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.services import character_issues, issue_character_editor, issue_file_metadata
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.services.metadata_issue_collection import save_issue_catalog
from pullbox.services.metadata_issue_contents import save_index
from pullbox.services.metadata_series_refresh import refresh_series_from_sources
from pullbox.utilities.export_catalog import export_records
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_character_registry import story
from tests.integration.metadata_identity.test_issue_character_editor import edit
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import (
    RefreshAdapter,
    refresh_registry,
    seed,
)
from tests.ui.test_creator_matches import credits
from tests.unit.test_metadata_source_reads import issue_row


async def test_same_provider_id_different_worlds_confirm_keep_local_and_undo(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        await credits(db, 2, ("locg",))
        for iid in (1, 2):
            await save_index(
                db,
                iid,
                "locg",
                str(iid),
                "42",
                (
                    story(1, "101", role="Main"),
                    story(2, "102", role="Cameo"),
                    story(3, "103", "preview", role="Supporting"),
                ),
            )
            db.add(IssueAppearance(issue_id=iid, kind="characters", name="Superman", position=0))
        await db.flush()
        worlds = {p.universe_id: p.id for p in await db.scalars(select(LibraryCharacter))}
        aid = await db.scalar(select(IssueAppearance.id).where(IssueAppearance.issue_id == 1))

    async def review():
        async with factory() as db:
            return await issue_character_editor.preview(db, 7, 1, aid)

    async def decide(token, choice):
        async with factory.begin() as db:
            await issue_character_editor.decide(db, 7, 1, aid, token, choice)

    before = await review()
    assert {p.id for p in before.options} == {worlds["101"], worlds["102"]}
    with pytest.raises(ValueError, match="Invalid character choice"):
        await decide(before.token, str(worlds["103"]))
    await decide(before.token, str(worlds["102"]))
    with pytest.raises(ValueError, match="Stale"):
        await decide(before.token, str(worlds["101"]))
    async with factory() as db:
        records = await export_records(db, ["character_profiles"], "issues")
        assert records[0]["character_profiles"] == [
            {"name": "Superman", "profile_id": worlds["102"], "roles": ["Cameo"]}
        ]
        assert records[1]["character_profiles"] == [{"name": "Superman", "roles": []}]
        for world in worlds:
            _, page = await character_issues.linked_issues(
                db, worlds[world], limit=1, offset=0, library=True
            )
            assert page.total == int(world == "102")

    await decide((await review()).token, "local")
    async with factory() as db:
        assert (await read_issue_library(db, 1)).character_options.assigned == {"Superman": None}
    await decide((await review()).token, "undo")
    async with factory() as db:
        assert not (await read_issue_library(db, 1)).character_options.assigned
        rows = await export_records(db, ["character_profiles"], "issues")
        assert rows[0] == rows[1] == {"character_profiles": [{"name": "Superman", "roles": []}]}


async def test_protected_clear_survives_refresh_and_readding_name_does_not_relink(
    identity_probe_db,
):
    _, factory, _ = identity_probe_db
    sid, iid, data = await seed(factory)
    issue = data.issues[0]
    issue.list_choices = {"characters": ("Published",)}
    issue.resource_ids = {"characters": ("71",)}
    async with factory.begin() as db:
        await save_issue_catalog(db, iid, [issue])
        view = await read_issue_library(db, iid)
        (person,) = view.character_options.profiles
        saved = await save_issue_library(db, iid, edit(view, ["Alias"], {"Alias": person.id}))
        clear = ManagedIssueReview.model_validate(
            {
                "library_revision": saved.revision,
                "edits": {"characters": {"source": "clear", "protect": True}},
            }
        )
        await save_issue_library(db, iid, clear)
    async with factory() as db:
        await refresh_series_from_sources(db, sid, registry=refresh_registry(RefreshAdapter(data)))
        await db.commit()
    async with factory.begin() as db:
        blank = await read_issue_library(db, iid)
        assert "characters" in blank.protected_fields and not blank.values["characters"]
        assert not await db.scalar(select(IssueCharacterDecision.id))
        assert await export_records(db, ["characters", "character_profiles"], "issues") == [
            {"characters": [], "character_profiles": []}
        ]
        await save_issue_library(db, iid, edit(blank, ["Alias"], {}))
        assert await export_records(db, ["character_profiles"], "issues") == [
            {"character_profiles": [{"name": "Alias", "roles": []}]}
        ]


async def test_interrupted_character_publication_recovers_exact_choices_once(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        async with factory.begin() as db:
            profile = issue_row(external_id="42", series_external_id="12")
            profile.list_choices = {"characters": ("Published",)}
            profile.resource_ids = {"characters": ("772",)}
            await save_issue_catalog(db, iid, [profile])
            view = await read_issue_library(db, iid)
            (person,) = view.character_options.profiles
            names = ["Local", "Alias, Jr."]
            links = {"Alias, Jr.": person.id, "Local": None}
            review = ManagedIssueReview.model_validate(edit(view, names, links).model_dump())
            preview = (
                await issue_file_metadata.prepare_file_metadata(db, iid, editor=review)
            ).preview
            assert preview.ready

        async def interrupt(*args):
            raise OSError("interrupted after publication")

        operation = uuid4()
        with monkeypatch.context() as stop:
            stop.setattr(issue_file_metadata, "finalize_archive_publication", interrupt)
            with pytest.raises(OSError, match="interrupted after publication"):
                await issue_file_metadata.write_file_metadata(
                    factory,
                    iid,
                    preview.review_key,
                    operation,
                    limit=1000000,
                    check_control=no_control,
                    progress=no_progress,
                    editor=review,
                )
        async with factory() as db:
            assert not await db.scalar(select(IssueCharacterDecision.id))
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = ElementTree.fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Characters") == 'Local, "Alias, Jr."'
            mi = ElementTree.fromstring(archive.read("MetronInfo.xml"))
            assert [(n.text, n.get("id")) for n in mi.findall("Characters/Character")] == [
                (name, None) for name in names
            ]
        digest = hashlib.sha256(path.read_bytes()).digest()
        for _ in range(2):
            result = await issue_file_metadata.recover_file_metadata(factory, operation)
            assert result == issue_file_metadata.PublicationState.FINALIZED
            assert hashlib.sha256(path.read_bytes()).digest() == digest
            async with factory() as db:
                saved = await read_issue_library(db, iid)
                assert saved.character_options.assigned == links
                assert (await db.scalars(select(IssueCharacterDecision.revision))).all() == [1, 1]
                (row,) = await export_records(db, ["characters", "character_profiles"], "files")
                assert row["characters"] == names
                assert row["character_profiles"] == [
                    {"name": "Local", "roles": []},
                    {"name": "Alias, Jr.", "roles": [], "profile_id": person.id},
                ]
