"""Only verified collected editions share the issue Title with MetronInfo CollectionTitle."""

from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.models import IssueExternalIdentity, LibraryFile, SeriesExternalIdentity
from pullbox.models.config import SystemConfig
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.services.archive_metadata_rendering import ArchiveMetadataRenderError
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import save_issue_library
from pullbox.services.metadata_sync import pair_review_reason, safe_sync_correction
from pullbox.services.publication_classification import _record
from pullbox.services.series_metadata_propagation_rendering import REFRESH_FIELDS
from pullbox.tasks.import_metadata_writing import write_imported_archive_metadata
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_comicinfo_text_editor import documents
from tests.integration.metadata_identity.test_import_archive_publication import owned
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_issue_tag_editor import source

TITLE = "Volume 1: The Enemy"


async def classify(factory, *, series=False, kind="Collected Edition"):
    async with factory.begin() as session:
        link = await session.scalar(
            select(SeriesExternalIdentity if series else IssueExternalIdentity)
        )
        await _record(session, link, "metron_api", publication=kind)


async def test_post_import_writer_uses_book_title_without_touching_source(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with owned(factory, tmp_path) as (path, original, plan, ids, _):
        before = original.read_bytes()
        issue = plan.target.binding.metadata.issues[0].local_id
        await classify(factory)
        saved = await read(factory, issue)
        async with factory.begin() as session:
            await save_issue_library(
                session,
                issue,
                review(saved, title=dict(source="custom", value=TITLE, protect=True)),
            )
        assert await write_imported_archive_metadata(factory, ids[1], {})
        ci, mi = documents(path)
        assert ci.findtext("Title") == mi.findtext("CollectionTitle") == TITLE
        assert mi.find("Stories") is None
        assert original.read_bytes() == before


async def sync(factory, issue, **params):
    async with factory() as session:
        result = await prepare_file_metadata(session, issue, **params)
    assert result.preview.ready, result.preview.conflicts
    if params.get("automatic_pair"):
        assert not pair_review_reason(result), result.preview.changes
    await write_file_metadata(
        factory,
        issue,
        result.preview.review_key,
        uuid4(),
        limit=1000000,
        check_control=no_control,
        progress=no_progress,
        **params,
    )


@pytest.mark.parametrize("series", [True, False])
async def test_verified_title_write_is_not_a_story(identity_probe_db, tmp_path, series):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await classify(factory, series=series)
        story = "<Stories><Story>Individual story</Story></Stories>" if series else ""
        await source(factory, plan, path, "", "", mi_extra=story)
        saved = await read(factory, issue)
        editor = ManagedIssueReview(
            library_revision=saved.revision,
            edits={"title": {"source": "custom", "value": TITLE, "protect": False}},
        )
        await sync(factory, issue, editor=editor)
        ci, mi = documents(path)
        assert ci.findtext("Title") == mi.findtext("CollectionTitle") == TITLE
        assert mi.findtext("Stories/Story") == ("Individual story" if series else None)
        after = await read(factory, issue)
        assert after.values["title"] == TITLE
        assert not after.values["collection_title"]


async def paired_book(factory, staged, path, extra):
    with ZipFile(staged.path) as original, ZipFile(path, "w") as book:
        for name in original.namelist():
            payload = original.read(name)
            if name == "MetronInfo.xml":
                payload = payload.replace(b"</MetronInfo>", extra.encode() + b"</MetronInfo>")
            book.writestr(name, payload)
    async with factory.begin() as session:
        file = await session.scalar(select(LibraryFile))
        file.file_size = path.stat().st_size
        file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        session.add(SystemConfig(key="metadata_sync_comics", value="true"))


async def test_verified_collection_name_fills_missing_title(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, staged, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await classify(factory)
        await paired_book(
            factory,
            staged,
            path,
            f"<CollectionTitle>{TITLE}</CollectionTitle><Stories><Story>Opening</Story></Stories>",
        )
        saved = await read(factory, issue)
        async with factory() as session:
            result = await prepare_file_metadata(
                session, issue, editor=ManagedIssueReview(library_revision=saved.revision)
            )
        row = next(r for r in result.preview.editor_fields if r.key == "issue.title")
        assert any(
            o.source == "MetronInfo.xml" and o.value == TITLE and o.proof for o in row.options
        )
        assert any(
            c.key == "issue.title" and c.fill_source == "MetronInfo.xml"
            for c in result.preview.conflicts
        )
        async with factory() as session:
            with pytest.raises(ArchiveMetadataRenderError, match="propagation_pair_required"):
                await prepare_file_metadata(session, issue, propagation_fields=REFRESH_FIELDS)
        await sync(factory, issue, automatic_pair=True)
        ci, mi = documents(path)
        assert ci.findtext("Title") == mi.findtext("CollectionTitle") == TITLE
        assert mi.findtext("Stories/Story") == "Opening"
        assert (await read(factory, issue)).values["title"] == TITLE


async def test_synchronized_titles_follow_an_explicit_rename(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, staged, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await classify(factory)
        await paired_book(factory, staged, path, "")
        for title in (TITLE, "Volume 1: Renamed"):
            saved = await read(factory, issue)
            editor = ManagedIssueReview(
                library_revision=saved.revision,
                edits={"title": dict(source="custom", value=title, protect=False)},
            )
            async with factory() as session:
                preview = await prepare_file_metadata(session, issue, editor=editor)
            assert preview.preview.editor_direct_save, preview.preview.changes
            await sync(factory, issue, editor=editor)
            ci, mi = documents(path)
            assert ci.findtext("Title") == mi.findtext("CollectionTitle") == title
            assert mi.find("Stories") is None


async def test_only_full_refresh_syncs_a_book_title(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, staged, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await classify(factory)
        await paired_book(factory, staged, path, "<Stories><Story>Contents</Story></Stories>")
        saved = await read(factory, issue)
        async with factory.begin() as session:
            await save_issue_library(
                session,
                issue,
                review(saved, title=dict(source="custom", value=TITLE, protect=False)),
            )
        async with factory() as session:
            manual = await prepare_file_metadata(
                session, issue, propagation_fields=frozenset({"title"})
            )
            assert not manual.preview.changes
            full = await prepare_file_metadata(session, issue, propagation_fields=REFRESH_FIELDS)
            assert {c.field for c in full.preview.changes} == {
                "MetronInfo/CollectionTitle[1]",
                "ComicInfo/Title[1]",
            }
            assert all(safe_sync_correction(full, c) for c in full.preview.changes)
        await sync(factory, issue, propagation_fields=REFRESH_FIELDS)
        ci, mi = documents(path)
        assert ci.findtext("Title") == mi.findtext("CollectionTitle") == TITLE
        assert mi.findtext("Stories/Story") == "Contents"


@pytest.mark.parametrize(
    "case", ["locked", "annotated", "ordinary", "binding", "disagreement", "overlong", "generic"]
)
async def test_legacy_label_cannot_override_a_title_or_act_as_classification(
    identity_probe_db, tmp_path, case
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, staged, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        if case != "ordinary":
            await classify(factory, kind="Hardcover" if case == "binding" else "Collected Edition")
        name = {"overlong": "a" * 501, "generic": "TPB"}.get(case, TITLE)
        annotation = "<!--legacy-->" if case == "annotated" else ""
        await paired_book(
            factory, staged, path, f"<CollectionTitle>{annotation}{name}</CollectionTitle>"
        )
        saved = await read(factory, issue)
        if case in {"locked", "disagreement"}:
            selection = (
                dict(source="clear", protect=True)
                if case == "locked"
                else dict(source="custom", value="Different", protect=False)
            )
            async with factory.begin() as session:
                saved = await save_issue_library(session, issue, review(saved, title=selection))
        async with factory() as session:
            preview = await prepare_file_metadata(
                session, issue, editor=ManagedIssueReview(library_revision=saved.revision)
            )
        row = next(r for r in preview.preview.editor_fields if r.key == "issue.title")
        assert not any(o.source == "MetronInfo.xml" and o.value for o in row.options)
        assert not any(c.key == "issue.title" for c in preview.preview.conflicts)
        assert not any("CollectionTitle" in c.field for c in preview.preview.changes)


async def test_existing_collection_and_library_labels_survive_renaming(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        await classify(factory)
        await source(
            factory, plan, path, "", "", mi_extra="<CollectionTitle>File name</CollectionTitle>"
        )
        saved = await read(factory, issue)
        async with factory.begin() as session:
            saved = await save_issue_library(
                session,
                issue,
                review(
                    saved,
                    collection_title=dict(source="custom", value="Library name", protect=True),
                ),
            )
        editor = ManagedIssueReview(
            library_revision=saved.revision,
            edits={"title": dict(source="custom", value=TITLE, protect=False)},
        )
        await sync(factory, issue, editor=editor)
        ci, mi = documents(path)
        assert ci.findtext("Title") == TITLE
        assert mi.findtext("CollectionTitle") == "File name"
        assert (await read(factory, issue)).values["collection_title"] == "Library name"


@pytest.mark.parametrize("case", ["missing", "stale", "binding", "locked", "generic", "ordinary"])
async def test_volume_names_and_binding_alone_are_not_authority(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        issue = plan.target.binding.metadata.issues[0].local_id
        if case != "missing":
            await classify(
                factory,
                kind={"binding": "Hardcover", "ordinary": "Single Issue"}.get(
                    case, "Collected Edition"
                ),
            )
        if case == "stale":
            async with factory.begin() as session:
                link = await session.scalar(select(IssueExternalIdentity))
                link.revision += 1
        saved = await read(factory, issue)
        if case == "locked":
            async with factory.begin() as session:
                saved = await save_issue_library(
                    session,
                    issue,
                    review(saved, collection_title=dict(source="clear", protect=True)),
                )
        title = "Volume 1" if case == "generic" else TITLE
        editor = ManagedIssueReview(
            library_revision=saved.revision,
            edits={"title": dict(source="custom", value=title, protect=False)},
        )
        await sync(factory, issue, editor=editor)
        ci, mi = documents(path)
        assert ci.findtext("Title") == title
        assert mi.find("CollectionTitle") is None
        if case not in {"generic", "locked"}:
            assert mi.findtext("Stories/Story") == title
