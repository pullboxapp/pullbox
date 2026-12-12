"""The exact provider label, search classification and paired XML are different facts."""

from uuid import uuid4
from zipfile import ZipFile

import pytest

from pullbox.models import Issue
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import (
    issue_editor_state,
    library_read,
    save_issue_library,
)
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress


async def read(factory, issue_id):
    async with factory() as session:
        return library_read(await issue_editor_state(session, issue_id))


def review(library, **edits):
    return IssueMetadataEditorReview.model_validate(
        {"library_revision": library.revision, "edits": edits}
    )


@pytest.mark.parametrize(
    ("label", "classification"),
    [
        ("Ages 15+", None),
        ("Parental Advisory", None),
        ("Teen", "Teen"),
        ("Everyone", "Everyone"),
    ],
)
async def test_library_exact_label_and_protected_clear(
    identity_probe_db, tmp_path, label, classification
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        before = path.read_bytes(), path.stat().st_mtime_ns
        original = await read(factory, issue_id)
        draft = review(original, content_rating=dict(source="custom", value=label, protect=True))
        async with factory.begin() as session:
            await save_issue_library(session, issue_id, draft)
        stored = await read(factory, issue_id)
        assert stored.values == {**original.values, "content_rating": label}
        assert stored.age_classification == classification
        assert "content_rating" in stored.protected_fields
        async with factory() as session:
            issue = await session.get(Issue, issue_id)
            assert (issue.content_rating, issue.age_classification) == (label, classification)
            with pytest.raises(ValueError, match="changed"):
                await save_issue_library(session, issue_id, draft)
        async with factory.begin() as session:
            await save_issue_library(
                session, issue_id, review(stored, content_rating=dict(source="clear", protect=True))
            )
        blank = await read(factory, issue_id)
        assert not blank.values["content_rating"] and blank.age_classification is None
        assert "content_rating" in blank.protected_fields
        assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize(
    ("classification", "comicinfo", "metroninfo"),
    [
        ("Teen", "Teen", "Teen"),
        ("Everyone", "Everyone", "Everyone"),
        ("Mature", "Mature 17+", "Mature"),
        ("Adults Only", "Adults Only 18+", "Adult"),
    ],
)
async def test_paired_choice_does_not_replace_library_label(
    identity_probe_db, tmp_path, classification, comicinfo, metroninfo
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        original = await read(factory, issue_id)
        correction = dict(
            source="custom", value="Parental Advisory", protect=False, classification=classification
        )
        preserve = review(
            original,
            content_rating={**correction, "classification": "auto"},
            title=dict(source="custom", value="Corrected", protect=False),
        )
        async with factory() as session:
            preview = (await prepare_file_metadata(session, issue_id, editor=preserve)).preview
            assert preview.ready and not any("AgeRating" in c.field for c in preview.changes)
        approved = review(original, content_rating=correction)
        async with factory() as session:
            preview = (await prepare_file_metadata(session, issue_id, editor=approved)).preview
        assert preview.ready
        assert {c.document: c.after for c in preview.changes if "AgeRating" in c.field} == {
            "ComicInfo.xml": comicinfo,
            "MetronInfo.xml": metroninfo,
        }
        if classification == "Adults Only":
            assert not preview.editor_direct_save
            assert preview.rating_confirmation == "Adults Only"
            approved = approved.model_copy(update={"confirmed_rating": "Adults Only"})
        else:
            assert not preview.rating_confirmation
        await write_file_metadata(
            factory,
            issue_id,
            preview.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=approved,
        )
        stored = await read(factory, issue_id)
        assert stored.values["content_rating"] == "Parental Advisory"
        assert stored.age_classification == classification
        assert stored.xml_rating_choice == classification
        with ZipFile(path) as archive:
            for document, label in (("ComicInfo.xml", comicinfo), ("MetronInfo.xml", metroninfo)):
                assert f"<AgeRating>{label}</AgeRating>".encode() in archive.read(document)
        async with factory() as session:
            reopened = (
                await prepare_file_metadata(session, issue_id, editor=review(stored))
            ).preview
            assert reopened.ready and not reopened.conflicts
            assert not next(
                f for f in reopened.editor_fields if f.key == "issue.age_rating"
            ).differs
            assert not any("AgeRating" in change.field for change in reopened.changes)
            plain = (await prepare_file_metadata(session, issue_id)).preview
            assert plain.ready and not plain.conflicts
        async with factory.begin() as session:
            await save_issue_library(
                session,
                issue_id,
                review(
                    stored, content_rating=dict(source="custom", value="Ages 13+", protect=False)
                ),
            )
        changed = await read(factory, issue_id)
        assert changed.age_classification is None and changed.xml_rating_choice is None


@pytest.mark.parametrize("classification", ["Teen Plus", "Explicit"])
async def test_unmapped_classification_does_not_invent_a_comicinfo_label(
    identity_probe_db, tmp_path, classification
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue_id = plan.target.binding.metadata.issues[0].local_id
        before = path.read_bytes()
        original = await read(factory, issue_id)
        correction = dict(
            source="custom", value="Advisory", protect=False, classification=classification
        )
        request = review(original, content_rating=correction)
        async with factory() as session:
            preview = (await prepare_file_metadata(session, issue_id, editor=request)).preview
            assert preview.ready and not any("AgeRating" in c.field for c in preview.changes)
        async with factory.begin() as session:
            await save_issue_library(session, issue_id, request)
        assert (await read(factory, issue_id)).age_classification == classification
        assert path.read_bytes() == before
