"""Only a bound issue-editor review can consolidate ComicInfo copies or writer lists."""

from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.models import LibraryFile
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_metadata_editor import issue_library_revision
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress

ROOT = "<Series>Example</Series><Number>50-X</Number><Notes>Library note</Notes>"
NESTED = "<Series>Example</Series><LanguageISO>en</LanguageISO><Notes>Scan note</Notes>"


async def copies(
    factory, plan, path, nested=NESTED, root=ROOT, *, nested_path="pages/ComicInfo.xml"
):
    with ZipFile(path, "w") as archive:
        archive.writestr("pages/001.jpg", b"page one")
        if nested is not None:
            archive.writestr(nested_path, f"<ComicInfo>{nested}</ComicInfo>")
        archive.writestr("pages/002.jpg", b"page two")
        archive.writestr("ComicInfo.xml", f"<ComicInfo>{root}</ComicInfo>")
    async with factory.begin() as session:
        row = await session.get(LibraryFile, plan.target.binding.library_file_id)
        row.file_size = path.stat().st_size
        row.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)


async def inspect(factory, plan, **values):
    state = plan.target.binding.metadata
    editor = ManagedIssueReview.model_validate(
        dict(library_revision=issue_library_revision(state), **values)
    )
    async with factory() as session:
        opened = await prepare_file_metadata(
            session, state.issues[0].local_id, editor=editor, interactive_review=True
        )
    return editor, opened.preview


async def test_duplicate_review_preserves_pages_and_only_writes_after_confirmation(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        await copies(factory, plan, path)
        iid = plan.target.binding.metadata.issues[0].local_id
        before = path.read_bytes()
        async with factory() as session:
            with pytest.raises(ValueError):
                await prepare_file_metadata(session, iid, automatic_pair=True)
        _, opened = await inspect(factory, plan)
        assert not opened.ready
        comparison = opened.comicinfo_copies
        assert comparison.nested_path == "pages/ComicInfo.xml"
        assert comparison.additions == ["LanguageISO"]
        assert [r.field for r in comparison.conflicts] == ["Notes"]
        merge = dict(digest=comparison.digest, choices={"Notes": "nested"})
        for invalid in ({}, {"Notes": "root", "Number": "nested"}, {"Notes": "combine"}):
            with pytest.raises(ValueError):
                await inspect(factory, plan, comicinfo_merge=dict(merge, choices=invalid))
        _, draft = await inspect(factory, plan, comicinfo_merge=merge)
        editor, approval = await inspect(
            factory,
            plan,
            comicinfo_merge=merge,
            sync_file=True,
            file_revision=draft.editor_file_revision,
        )
        assert approval.ready and approval.editor_changed and not approval.editor_direct_save
        assert path.read_bytes() == before
        assert (
            await write_file_metadata(
                factory,
                iid,
                approval.review_key,
                uuid4(),
                limit=1000000,
                editor=editor,
                check_control=no_control,
                progress=no_progress,
            )
            == "written"
        )
        with ZipFile(path) as archive:
            assert sorted(archive.namelist()) == [
                "ComicInfo.xml",
                "MetronInfo.xml",
                "pages/001.jpg",
                "pages/002.jpg",
            ]
            assert [archive.read(f"pages/00{i}.jpg") for i in [1, 2]] == [b"page one", b"page two"]
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Notes") == "Scan note"
            assert ci.findtext("LanguageISO") == "en"
            assert ci.findtext("Number") == "50-X"
            assert fromstring(archive.read("MetronInfo.xml")).findtext("Number") == "50-X"


WRITERS = ROOT + "<Writer>Alex, Sam</Writer><writer>Sam, Lee</writer>"


@pytest.mark.parametrize(
    ("choice", "names"),
    [
        ("first", "Alex, Sam"),
        ("second", "Sam, Lee"),
        ("combine", "Alex, Sam, Lee"),
        ("manual", "Alex, Lee"),
    ],
)
async def test_repeated_writer_lists_require_a_choice_and_final_review(
    identity_probe_db, tmp_path, choice, names
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        await copies(factory, plan, path, None, WRITERS)
        before = path.read_bytes()
        iid = plan.target.binding.metadata.issues[0].local_id
        async with factory() as session:
            with pytest.raises(ValueError):
                await prepare_file_metadata(session, iid, automatic_pair=True)
        _, opened = await inspect(factory, plan)
        comparison = opened.comicinfo_copies
        assert not opened.ready and not comparison.nested_path
        (row,) = comparison.conflicts
        assert (row.field, row.first, row.second, row.combine) == (
            "Writer",
            "Alex, Sam",
            "Sam, Lee",
            "Alex, Sam, Lee",
        )
        merge = dict(
            digest=comparison.digest,
            choices={"Writer": "combine" if choice == "manual" else choice},
        )
        _, draft = await inspect(factory, plan, comicinfo_merge=merge)
        field = next(f for f in draft.editor_fields if f.key == "issue.credits")
        option = next(o for o in field.options if o.source == "ComicInfo.xml")
        credits = dict(
            source="custom",
            value=option.value,
            protect=False,
            selection=dict(source=option.source, proof=option.proof),
        )
        if choice == "manual":
            credits = dict(source="custom", value="Alex | Writer\nLee | Writer", protect=False)
        editor, approval = await inspect(
            factory,
            plan,
            comicinfo_merge=merge,
            file_revision=draft.editor_file_revision,
            edits={"credits": credits},
        )
        assert approval.ready and not approval.editor_direct_save
        assert path.read_bytes() == before
        assert (
            await write_file_metadata(
                factory,
                iid,
                approval.review_key,
                uuid4(),
                limit=1000000,
                editor=editor,
                check_control=no_control,
                progress=no_progress,
            )
            == "written"
        )
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert [node.text for node in ci.findall("Writer")] == [names]
            assert not ci.findall("writer")
            assert ci.findtext("Notes") == "Library note"
            assert archive.read("pages/001.jpg") == b"page one"
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert all(name in list(mi.itertext()) for name in names.split(", "))


async def test_repeated_writer_review_rejects_stale_unsafe_or_missing_choices(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        await copies(factory, plan, path, None, WRITERS)
        _, opened = await inspect(factory, plan)
        digest = opened.comicinfo_copies.digest
        for choices in ({}, {"Writer": "root"}, {"Writer": "first", "Notes": "second"}):
            with pytest.raises(ValueError):
                await inspect(factory, plan, comicinfo_merge=dict(digest=digest, choices=choices))
        await copies(factory, plan, path, None, WRITERS.replace("Lee", "Tim"))
        with pytest.raises(ValueError, match="approval_changed"):
            await inspect(
                factory, plan, comicinfo_merge=dict(digest=digest, choices={"Writer": "first"})
            )
        for invalid in (
            WRITERS + "<Writer>Tim</Writer>",
            WRITERS + "<Number>51</Number>",
            WRITERS.replace("Lee", "[cv_issue_id:999]"),
            WRITERS.replace("<writer>", '<writer lang="en">'),
            WRITERS.replace("Lee", "<Name>Lee</Name>"),
        ):
            await copies(factory, plan, path, None, invalid)
            before = path.read_bytes()
            with pytest.raises(ValueError):
                await inspect(factory, plan)
            assert before == path.read_bytes()


@pytest.mark.parametrize("nested", ["../ComicInfo.xml", "COMICINFO.XML"])
async def test_unsafe_archive_layout_is_a_review_error_not_a_server_failure(
    identity_probe_db, tmp_path, nested
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        await copies(factory, plan, path, nested_path=nested)
        before = path.read_bytes()
        with pytest.raises(ValueError, match="unsafe_comicinfo_archive"):
            await inspect(factory, plan)
        assert path.read_bytes() == before


async def test_duplicate_review_binds_even_the_unselected_document(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        await copies(factory, plan, path)
        _, opened = await inspect(factory, plan)
        merge = dict(digest=opened.comicinfo_copies.digest, choices={"Notes": "root"})
        await copies(factory, plan, path, NESTED.replace("Scan note", "Else note"))
        before = path.read_bytes()
        with pytest.raises(ValueError, match="approval_changed"):
            await inspect(factory, plan, comicinfo_merge=merge)
        assert path.read_bytes() == before


@pytest.mark.parametrize(
    "nested",
    [
        "<Number>51</Number>",
        "<Notes>[cv_issue_id:999]</Notes>",
        "<Review>cv_issue_id:</Review><ScanInformation>999</ScanInformation>",
        "<Publisher>One</Publisher><Publisher>Two</Publisher>",
        "<Unknown>data</Unknown>",
        "<Series>invalid",
    ],
)
async def test_unsafe_copies_cannot_be_hidden_by_selection(identity_probe_db, tmp_path, nested):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        await copies(factory, plan, path, nested)
        before = path.read_bytes()
        with pytest.raises(ValueError):
            await inspect(factory, plan)
        assert before == path.read_bytes()
