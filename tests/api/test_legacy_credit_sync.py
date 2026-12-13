"""Keep a proven import's ComicInfo projection without inventing a library role."""

import os
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.models.import_job import ImportedFile, ImportJobAction
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
from pullbox.schemas.metadata_credits import MetadataCredit, parse_credits
from pullbox.services import issue_file_metadata
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.issue_library_editor import (
    issue_editor_state,
    library_read,
    save_issue_library,
)
from pullbox.services.metadata_credits import read_issue_credits, write_issue_credits
from pullbox.services.metadata_sync import inspect_issue_sync, pair_review_reason
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_legacy_catalog_count_sync import legacy_copy
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress

pytest_plugins = ["conftest_security"]

XML = "<Writer>Theo Prasidis</Writer><Penciller>Jodie Muir</Penciller>"
CREDITS = parse_credits(
    [
        MetadataCredit(name="Theo Prasidis", role="writer"),
        MetadataCredit(name="Jodie Muir", role="artist"),
    ]
)


async def test_verified_import_keeps_artist_without_adding_library_penciller(
    sec_db, tmp_path, refresh
):
    async with legacy_copy(sec_db, tmp_path, provisional=False, count=2, credits=XML) as (
        path,
        sid,
        iid,
    ):
        async with sec_db.begin() as session:
            await write_issue_credits(session, {iid: CREDITS})
        original = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert not opened.preview.conflicts
            assert not pair_review_reason(opened)
            assert opened.issue.values.credits == CREDITS
        assert path.read_bytes() == original
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Penciller") == "Jodie Muir"
            assert ci.findtext("Writer") == "Theo Prasidis"
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert [
                (c.findtext("Creator"), c.findtext("Roles/Role"))
                for c in mi.findall("Credits/Credit")
            ] == [
                ("Jodie Muir", "Artist"),
                ("Theo Prasidis", "Writer"),
            ]
        async with sec_db() as session:
            assert (await read_issue_credits(session, [iid]))[iid] == CREDITS
            reopened = await inspect_issue_sync(session, iid)
            assert not reopened.preview.conflicts
            assert reopened.preview.unchanged
        after = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert after == (path.read_bytes(), path.stat().st_mtime_ns)
        # Even a change outside both metadata documents invalidates the saved proof.
        info = path.stat()
        # Rename the member in the ZIP header and directory, keeping the same size.
        path.write_bytes(after[0].replace(b"page.jpg", b"scan.jpg"))
        with ZipFile(path) as archive:
            assert archive.read("scan.jpg") == b"page bytes"
        assert path.stat().st_size == info.st_size
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        async with sec_db() as session:
            changed = await inspect_issue_sync(session, iid)
            assert any(c.key == "issue.credits" for c in changed.preview.conflicts)


@pytest.mark.parametrize(
    "case",
    [
        "extra",
        "missing",
        "unsupported",
        "provisional",
        "number",
        "paired",
        "changed",
        "protected",
        "translator",
    ],
)
async def test_unproven_artist_projection_still_needs_review(sec_db, tmp_path, case):
    xml = XML
    if case == "extra":
        xml += "<Inker>Jodie Muir</Inker>"
    if case == "missing":
        xml = "<Penciller>Jodie Muir</Penciller>"
    if case == "translator":
        # This field is supported now but was never emitted by the importer.
        xml += "<Translator>Kim</Translator>"
    async with legacy_copy(
        sec_db,
        tmp_path,
        provisional=case == "provisional",
        count=2,
        credits=xml,
        paired=case == "paired",
    ) as (path, _, iid):
        async with sec_db.begin() as session:
            credits = CREDITS
            if case == "unsupported":
                credits = (*credits, MetadataCredit(name="Chris", role="assistant"))
            if case == "translator":
                credits = (*credits, MetadataCredit(name="Kim", role="translator"))
            await write_issue_credits(session, {iid: credits})
            if case == "number":
                (await session.scalar(select(ImportedFile))).issue_number_raw = "15"
        if case == "protected":
            async with sec_db.begin() as session:
                revision = library_read(await issue_editor_state(session, iid)).revision
                await save_issue_library(
                    session,
                    iid,
                    IssueMetadataEditorReview.model_validate(
                        {
                            "library_revision": revision,
                            "edits": {"credits": {"source": "library", "protect": True}},
                        }
                    ),
                )
        if case == "changed":
            info = path.stat()
            with ZipFile(path) as archive:
                payload = archive.read("ComicInfo.xml")
            with ZipFile(path, "w") as archive:
                archive.writestr("page.jpg", b"page edits")
                archive.writestr("ComicInfo.xml", payload)
            assert path.stat().st_size == info.st_size
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert any(c.key == "issue.credits" for c in opened.preview.conflicts)


async def test_artist_projection_rechecked_before_replacement(sec_db, tmp_path, monkeypatch):
    async with legacy_copy(sec_db, tmp_path, provisional=False, count=2, credits=XML) as (
        path,
        _,
        iid,
    ):
        async with sec_db.begin() as session:
            await write_issue_credits(session, {iid: CREDITS})
        before = path.read_bytes(), path.stat().st_mtime_ns
        async with sec_db() as session:
            opened = await issue_file_metadata.prepare_file_metadata(
                session, iid, check_catalog_count=True
            )
            assert not pair_review_reason(opened)
        publish = issue_file_metadata.publish_archive_publication
        reached = False

        async def invalidate_after_staging(session, operation):
            nonlocal reached
            async with sec_db.begin() as writer:
                action = await writer.scalar(select(ImportJobAction))
                action.payload = dict(action.payload, embedded_comicinfo_updated=False)
            reached = True
            return await publish(session, operation)

        monkeypatch.setattr(
            issue_file_metadata, "publish_archive_publication", invalidate_after_staging
        )
        with pytest.raises(ArchivePublicationError, match="approval_changed"):
            await issue_file_metadata.write_file_metadata(
                sec_db,
                iid,
                opened.preview.review_key,
                uuid4(),
                limit=1000000,
                automatic_pair=True,
                check_control=no_control,
                progress=no_progress,
            )
        assert reached
        assert before == (path.read_bytes(), path.stat().st_mtime_ns)


async def test_artist_and_colorist_keep_both_roles_after_pairing(sec_db, tmp_path, refresh):
    xml = "<Penciller>Mark Englert</Penciller><Colorist>Mark Englert</Colorist>"
    credits = (MetadataCredit(name="Mark Englert", role="artist, colorist"),)
    async with legacy_copy(sec_db, tmp_path, provisional=False, count=1, credits=xml) as (
        path,
        sid,
        iid,
    ):
        async with sec_db.begin() as session:
            await write_issue_credits(session, {iid: credits})
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Count") == "2"
            assert ci.findtext("Penciller") == ci.findtext("Colorist") == "Mark Englert"
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert [r.text for r in mi.findall("Credits/Credit/Roles/Role")] == [
                "Artist",
                "Colorist",
            ]
        async with sec_db() as session:
            assert (await read_issue_credits(session, [iid]))[iid] == credits
            assert (await inspect_issue_sync(session, iid)).preview.unchanged
