"""Keep a proven import's ComicInfo projection without inventing a library role."""

import os
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.models import LibraryFile, Series
from pullbox.models.config import SystemConfig
from pullbox.models.creator import Creator, IssueCreator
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
from tests.api.test_automatic_metadata_sync import refresh_issue as refresh_issue
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_legacy_catalog_count_sync import legacy_copy
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress

pytest_plugins = ["conftest_security"]

XML = "<Writer>Theo Prasidis</Writer><Penciller>Jodie Muir</Penciller>"
CREDITS = parse_credits(
    [
        MetadataCredit(name="Theo Prasidis", role="writer"),
        MetadataCredit(name="Jodie Muir", role="artist"),
    ]
)

INKED_XML = (
    "<Writer>Deniz Camp</Writer><Penciller>Stipan Morian</Penciller>"
    "<Inker>Stipan Morian</Inker><CoverArtist>Chris Bachalo, Stipan Morian</CoverArtist>"
)
INKED_CREDITS = parse_credits(
    [
        MetadataCredit(name="Chris Bachalo", role="cover"),
        MetadataCredit(name="Deniz Camp", role="writer"),
        MetadataCredit(name="Stipan Morian", role="artist, cover"),
    ]
)
RICH_CREDITS = parse_credits(
    [
        *INKED_CREDITS,
        MetadataCredit(name="Ariana Osborne", role="production"),
        MetadataCredit(name="David Marks", role="other"),
        MetadataCredit(name="Mark Seifert", role="other"),
    ]
)


async def _record_original_comicinfo(session, count=1):
    imported = await session.scalar(select(ImportedFile))
    imported.has_comicinfo = True
    imported.diagnostics = {
        **imported.diagnostics,
        "source_metadata": {
            "archive_metadata_loaded": True,
            "has_comicinfo": True,
            "comicinfo_entry_count": count,
        },
    }


@pytest.mark.parametrize(
    "credits", [INKED_CREDITS, RICH_CREDITS], ids=["basic", "production-other"]
)
async def test_imported_inker_preserves_billing_without_inventing_library_roles(
    sec_db, tmp_path, refresh, credits
):
    async with legacy_copy(sec_db, tmp_path, provisional=False, count=2, credits=INKED_XML) as (
        path,
        sid,
        iid,
    ):
        async with sec_db.begin() as session:
            await _record_original_comicinfo(session)
            await write_issue_credits(session, {iid: credits})
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert not opened.preview.conflicts
            assert not pair_review_reason(opened)
        assert path.read_bytes() == before
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Inker") == ci.findtext("Penciller") == "Stipan Morian"
            assert ci.findtext("CoverArtist") == "Chris Bachalo, Stipan Morian"
            assert ci.findtext("Writer") == "Deniz Camp"
            for credit in credits:
                if credit.role in {"production", "other"}:
                    assert credit.name not in "".join(ci.itertext())
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert {
                c.findtext("Creator"): ", ".join(r.text.lower() for r in c.findall("Roles/Role"))
                for c in mi.findall("Credits/Credit")
            } == {c.name: c.role for c in credits}
        async with sec_db() as session:
            assert (await read_issue_credits(session, [iid]))[iid] == credits
            reopened = await inspect_issue_sync(session, iid)
            assert not reopened.preview.conflicts
            assert reopened.preview.unchanged
        saved = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert saved == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize(
    "case",
    [
        "different_inker",
        "extra_inker",
        "writer",
        "ambiguous",
        "no_evidence",
        "changed",
        "paired",
        "protected",
        "provisional",
        "missing_editor",
        "mixed_role",
        "rich_changed",
        "rich_no_evidence",
        "missing_pencils",
        "duplicate_inker",
        "artist_only",
    ],
)
async def test_imported_inker_requires_exact_credit_and_file_proof(sec_db, tmp_path, case):
    xml = INKED_XML
    if case == "different_inker":
        xml = xml.replace("<Inker>Stipan Morian", "<Inker>Chris Bachalo")
    if case == "extra_inker":
        xml = xml.replace("<Inker>Stipan Morian", "<Inker>Stipan Morian, Chris Bachalo")
    if case == "duplicate_inker":
        xml = xml.replace("<Inker>Stipan Morian", "<Inker>Stipan Morian, Stipan Morian")
    if case == "artist_only":
        xml = xml.replace("Chris Bachalo, Stipan Morian", "Chris Bachalo")
    if case == "writer":
        xml = xml.replace("Deniz Camp", "New Writer")
    if case == "missing_pencils":
        xml = xml.replace("<Penciller>Stipan Morian</Penciller>", "")
    async with legacy_copy(
        sec_db,
        tmp_path,
        provisional=case == "provisional",
        count=2,
        credits=xml,
        paired=case == "paired",
    ) as (path, _, iid):
        async with sec_db.begin() as session:
            if case not in {"no_evidence", "rich_no_evidence"}:
                await _record_original_comicinfo(session, 2 if case == "ambiguous" else 1)
            credits = RICH_CREDITS if case.startswith("rich_") else INKED_CREDITS
            if case == "artist_only":
                credits = (*credits[:-1], MetadataCredit(name="Stipan Morian", role="artist"))
            if case in {"missing_editor", "mixed_role"}:
                role = "editor" if case == "missing_editor" else "production, writer"
                credits = (*RICH_CREDITS, MetadataCredit(name="Additional Creator", role=role))
            await write_issue_credits(session, {iid: credits})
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
        if case in {"changed", "rich_changed"}:
            info = path.stat()
            path.write_bytes(path.read_bytes().replace(b"page.jpg", b"scan.jpg"))
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert any(c.key == "issue.credits" for c in opened.preview.conflicts)
        assert before == path.read_bytes()


@pytest.mark.parametrize(
    ("assistant", "role"),
    [("Austin Hatch", "editor, assistant"), ("Lee, Jr.", "assistant, editor")],
)
async def test_assistant_editor_survives_legacy_artist_refresh(
    sec_db, tmp_path, refresh, assistant, role
):
    xml = f"<Penciller>Roge Antonio</Penciller><Editor>{assistant}, Tom Brevoort</Editor>"
    async with legacy_copy(sec_db, tmp_path, provisional=False, count=2, credits=xml) as (
        path,
        sid,
        iid,
    ):
        async with sec_db.begin() as session:
            for name, stored in (
                (assistant, role),
                ("Tom Brevoort", "editor"),
                ("Roge Antonio", "artist"),
            ):
                creator = Creator(name=name)
                session.add(creator)
                await session.flush()
                session.add(IssueCreator(issue_id=iid, creator_id=creator.id, role=stored))
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert not opened.preview.conflicts
            assert not pair_review_reason(opened)
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Editor") == f"{assistant}, Tom Brevoort"
            assert ci.findtext("Penciller") == "Roge Antonio"
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert {
                c.findtext("Creator"): [r.text for r in c.findall("Roles/Role")]
                for c in mi.findall("Credits/Credit")
            } == {
                assistant: ["Assistant Editor"],
                "Roge Antonio": ["Artist"],
                "Tom Brevoort": ["Editor"],
            }
            assert archive.read("page.jpg") == b"page bytes"
        done = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert done == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize(
    "case",
    ["intact", "explicit", "different_ordinal", "wrong_number", "wrong_id", "no_scan", "changed"],
)
async def test_legacy_anniversary_needs_original_one_shot_evidence(sec_db, tmp_path, refresh, case):
    title = "Example 15th Anniversary Edition"
    web = "https://comicvine.gamespot.com/example/4000-400/"
    async with legacy_copy(
        sec_db, tmp_path, provisional=False, count=2, number="1", credits=XML + f"<Web>{web}</Web>"
    ) as (path, sid, iid):
        async with sec_db.begin() as session:
            await write_issue_credits(session, {iid: CREDITS})
            (await session.get(Series, sid)).title = title
            imported = await session.scalar(select(ImportedFile))
            file = await session.get(LibraryFile, imported.library_file_id)
            file.naming_snapshot = {
                **file.naming_snapshot,
                "series": {**file.naming_snapshot["series"], "title": title},
            }
            imported.file_name = f"{title} (1992) One-Shot.cbz"
            if case == "explicit":
                imported.file_name = f"{title} #15 (1992) One-Shot.cbz"
            elif case == "different_ordinal":
                imported.file_name = "Example 20th Anniversary Edition (1992) One-Shot.cbz"
            imported.issue_number_raw = "15"
            imported.parsed_issue_number = 1
            imported.has_comicinfo = True
            imported.diagnostics = {
                **imported.diagnostics,
                "source_metadata": {
                    "archive_metadata_loaded": case != "no_scan",
                    "has_comicinfo": True,
                    "filename_parse": {
                        "issue_number": 15.0,
                        "issue_number_text": "15TH",
                        "issue_type": "one_shot",
                    },
                    "comicinfo": {
                        "series": title,
                        "number": "2" if case == "wrong_number" else "1",
                        "web": web.replace("400/", "401/") if case == "wrong_id" else web,
                    },
                },
            }
        if case == "changed":
            _rename_page_preserving_stat(path)
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert opened.legacy_artist_projection is (case == "intact")
            assert any(c.key == "issue.credits" for c in opened.preview.conflicts) == (
                case != "intact"
            )
        assert path.read_bytes() == before
        if case == "intact":
            assert (await refresh(sid))["counts"] == {"written": 1}
            async with sec_db() as session:
                assert (await read_issue_credits(session, [iid]))[iid] == CREDITS
                assert (await session.scalar(select(ImportedFile))).issue_number_raw == "15"
                assert (await inspect_issue_sync(session, iid)).preview.unchanged


def _rename_page_preserving_stat(path):
    stat = path.stat()
    data = path.read_bytes()
    assert b"page.jpg" in data
    path.write_bytes(data.replace(b"page.jpg", b"scan.jpg"))
    assert path.stat().st_size == stat.st_size
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


@pytest.mark.parametrize("case", ["intact", "lost", "changed"])
async def test_artist_projection_uses_post_enrichment_digest(sec_db, tmp_path, refresh, case):
    from tests.integration.metadata_identity.test_import_metadata_enrichment import import_service

    async with legacy_copy(sec_db, tmp_path, provisional=False, count=2) as (path, sid, iid):
        original = build_managed_placement_signature(path)
        async with sec_db.begin() as session:
            await write_issue_credits(session, {iid: CREDITS})
            imported = await session.scalar(select(ImportedFile))
            details = imported.diagnostics["comicinfo_enrichment"]
            imported.diagnostics = {"comicinfo_enrichment": {**details, "status": "pending"}}
        service = import_service()
        service._build_comicinfo_payload_for_issue.return_value = {
            "Number": "50-X",
            "Count": 2,
            "Writer": "Theo Prasidis",
            "Penciller": "Jodie Muir",
        }
        await service.recover_pending_comicinfo_enrichment(sec_db)
        current = build_managed_placement_signature(path)
        assert current["content_digest"] != original["content_digest"]
        async with sec_db.begin() as session:
            imported = await session.scalar(select(ImportedFile))
            file = await session.get(LibraryFile, imported.library_file_id)
            assert file.source_signature == original
            details = dict(imported.diagnostics["comicinfo_enrichment"])
            assert details["status"] == "complete"
            assert details["output_signature"] == current
            assert details["output_count"] == 2
            if case == "lost":
                del details["output_signature"]
                imported.diagnostics = {"comicinfo_enrichment": details}
        if case == "changed":
            _rename_page_preserving_stat(path)
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert opened.legacy_artist_projection is (case == "intact")
        if case == "intact":
            assert (await refresh(sid))["counts"] == {"written": 1}
            async with sec_db() as session:
                assert (await inspect_issue_sync(session, iid)).preview.unchanged
        else:
            assert (await refresh(sid))["counts"] == {"attention": 1}
            assert path.read_bytes() == before


@pytest.mark.parametrize("mode", ["empty", "saved", "protected", "other_role"])
async def test_duplicate_penciller_preserves_first_billing_and_other_roles(
    sec_db, tmp_path, queue, refresh_issue, refresh, mode
):
    xml = (
        "<ComicInfo><Number>50-X</Number><Penciller>Zed Ray, Ada Lee, Zed Ray</Penciller>"
        "<Inker>Zed Ray</Inker><CoverArtist>Ada Lee</CoverArtist></ComicInfo>"
    )
    credits = parse_credits(
        [
            MetadataCredit(name="Ada Lee", role="cover, penciller"),
            MetadataCredit(name="Zed Ray", role="inker, penciller"),
        ]
    )
    async with prepared(sec_db, tmp_path, comicinfo=xml) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        sid = plan.target.binding.metadata.series.local_id
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            if mode == "other_role":
                await write_issue_credits(
                    session, {iid: (MetadataCredit(name="Zed Ray", role="writer"),)}
                )
            elif mode != "empty":
                await write_issue_credits(session, {iid: credits})
        if mode == "protected":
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
        before = path.read_bytes()
        if mode in {"protected", "other_role"}:
            assert await refresh_issue(iid) == "review"
            assert path.read_bytes() == before
            return
        if mode == "empty":
            assert (await refresh(sid))["counts"] == {"written": 1}
        else:
            assert await refresh_issue(iid) == "queued"
            await queue.dispatch_next()
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Penciller") == "Zed Ray, Ada Lee"
            assert ci.findtext("Inker") == "Zed Ray"
            assert ci.findtext("CoverArtist") == "Ada Lee"
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert [
                (c.findtext("Creator"), [r.text for r in c.findall("Roles/Role")])
                for c in mi.findall("Credits/Credit")
            ] == [("Ada Lee", ["Cover", "Penciller"]), ("Zed Ray", ["Inker", "Penciller"])]
        async with sec_db() as session:
            assert (await read_issue_credits(session, [iid]))[iid] == credits
        settled = path.read_bytes(), path.stat().st_mtime_ns
        assert await refresh_issue(iid) == "current"
        assert settled == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize("names", ["Sam Lee, Jr., Kim Ray, Jr.", "Sam Lee, SAM LEE, Sam Lee"])
async def test_duplicate_penciller_ambiguous_names_need_review(
    sec_db, tmp_path, refresh_issue, names
):
    xml = f"<ComicInfo><Number>50-X</Number><Penciller>{names}</Penciller></ComicInfo>"
    async with prepared(sec_db, tmp_path, comicinfo=xml) as (path, _, plan):
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        before = path.read_bytes()
        assert await refresh_issue(plan.target.binding.metadata.issues[0].local_id) == "review"
        assert path.read_bytes() == before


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
        _rename_page_preserving_stat(path)
        with ZipFile(path) as archive:
            assert archive.read("scan.jpg") == b"page bytes"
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


@pytest.mark.parametrize("retained_inker", [False, True])
async def test_artist_projection_rechecked_before_replacement(
    sec_db, tmp_path, monkeypatch, retained_inker
):
    xml = INKED_XML if retained_inker else XML
    async with legacy_copy(sec_db, tmp_path, provisional=False, count=2, credits=xml) as (
        path,
        _,
        iid,
    ):
        async with sec_db.begin() as session:
            if retained_inker:
                await _record_original_comicinfo(session)
            await write_issue_credits(session, {iid: INKED_CREDITS if retained_inker else CREDITS})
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
                if retained_inker:
                    await _record_original_comicinfo(writer, 2)
                else:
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


@pytest.mark.parametrize(
    ("xml", "roles", "pencils"),
    [
        (
            "<Penciller>George P\u00e9rez, Tom Grummett</Penciller>"
            "<CoverArtist>Jim Aparo</CoverArtist>",
            {
                "Jim Aparo": "cover, penciller",
                "George P\u00e9rez": "penciller",
                "Tom Grummett": "penciller",
            },
            "George P\u00e9rez, Jim Aparo, Tom Grummett",
        ),
        (
            "<CoverArtist>John Cassaday</CoverArtist><Inker>John Cassaday</Inker>",
            {"John Cassaday": "cover, inker, penciller", "Justin Kelly": "translator"},
            "John Cassaday",
        ),
        (
            "<CoverArtist>Colin MacNeil</CoverArtist>"
            "<Penciller>Kevin Walker, Lee Townsend</Penciller>",
            {"Colin MacNeil": "artist, cover", "Kevin Walker": "artist", "Lee Townsend": "artist"},
            "Kevin Walker, Lee Townsend",
        ),
        (
            "<CoverArtist>Anthony Fowler, Jr., Mattia de Iulis</CoverArtist>"
            "<Colorist>Mattia de Iulis</Colorist>",
            {"Anthony Fowler, Jr.": "cover", "Mattia de Iulis": "artist, colorist, cover"},
            None,
        ),
    ],
    ids=["batman", "legion", "judge-dredd", "wonder-woman"],
)
async def test_verified_cover_omission_preserves_roles(
    sec_db, tmp_path, refresh, xml, roles, pencils
):
    credits = parse_credits([MetadataCredit(name=name, role=role) for name, role in roles.items()])
    async with legacy_copy(sec_db, tmp_path, provisional=False, count=2, credits=xml) as (
        path,
        sid,
        iid,
    ):
        async with sec_db.begin() as session:
            await write_issue_credits(session, {iid: credits})
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert not opened.preview.conflicts
            assert not pair_review_reason(opened)
            assert opened.issue.values.credits == credits
        assert path.read_bytes() == before
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Penciller") == pencils
            assert ci.findtext("CoverArtist") == fromstring(
                f"<ComicInfo>{xml}</ComicInfo>"
            ).findtext("CoverArtist")
            if "Justin Kelly" in roles:
                assert ci.findtext("Translator") == "Justin Kelly"
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert {
                c.findtext("Creator"): ", ".join(r.text.lower() for r in c.findall("Roles/Role"))
                for c in mi.findall("Credits/Credit")
            } == roles
        async with sec_db() as session:
            assert (await read_issue_credits(session, [iid]))[iid] == credits
            assert (await inspect_issue_sync(session, iid)).preview.unchanged
        saved = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert saved == (path.read_bytes(), path.stat().st_mtime_ns)


async def test_matching_cover_artist_skips_legacy_proof(sec_db, tmp_path, monkeypatch):
    from pullbox.services import legacy_credit_sync

    async def unnecessary_proof(*args, **kwargs):
        pytest.fail("Agreed credits must not trigger a registration lookup or archive hash")

    xml = "<CoverArtist>Alex Lins</CoverArtist>"
    async with legacy_copy(sec_db, tmp_path, provisional=False, count=2, credits=xml) as (
        _,
        _,
        iid,
    ):
        async with sec_db.begin() as session:
            await write_issue_credits(
                session, {iid: (MetadataCredit(name="Alex Lins", role="artist, cover"),)}
            )
        monkeypatch.setattr(legacy_credit_sync, "artist_projection_digest", unnecessary_proof)
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert not opened.legacy_artist_projection
            assert not opened.preview.conflicts


@pytest.mark.parametrize("case", ["incomplete", "extra", "wrong_name", "unverified", "paired"])
async def test_cover_credit_does_not_explain_other_differences(sec_db, tmp_path, case):
    credits = parse_credits(
        [
            MetadataCredit(name="Jim Aparo", role="cover, penciller"),
            MetadataCredit(name="Tom Grummett", role="penciller"),
        ]
    )
    xml = "<CoverArtist>Jim Aparo</CoverArtist>"
    if case != "incomplete":
        xml += "<Penciller>Tom Grummett</Penciller>"
    if case == "extra":
        xml += "<Inker>Jim Aparo</Inker>"
    if case == "wrong_name":
        xml = xml.replace("Jim Aparo", "Someone Else")
    async with legacy_copy(
        sec_db,
        tmp_path,
        provisional=case == "unverified",
        count=2,
        credits=xml,
        paired=case == "paired",
    ) as (_, _, iid):
        async with sec_db.begin() as session:
            await write_issue_credits(session, {iid: credits})
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert any(c.key == "issue.credits" for c in opened.preview.conflicts)
