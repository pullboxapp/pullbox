"""Manual import reviews descriptive differences without changing its source."""

from datetime import date
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest
from fastapi import Response
from sqlalchemy import delete, select

from pullbox.models import Issue, LibraryFile
from pullbox.models.creator import Creator, IssueCreator
from pullbox.models.download import DownloadHistory
from pullbox.schemas.issue_file_metadata import FileMetadataApproval
from pullbox.services.issue_import_service import (
    ManualIssueImportError,
    execute_manual_issue_import,
    prepare_manual_issue_import,
)
from pullbox.services.manual_import_metadata_review import preview_manual_import_metadata
from pullbox.services.manual_paired_metadata import read_manual_metadata_plan
from tests.integration.metadata_identity.test_download_paired_metadata import completed_download
from tests.integration.metadata_identity.test_manual_paired_metadata import (
    paired_manual_writer,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("paired_manual_writer")


async def gargoyle_case(factory, tmp_path, *, embedded_title="Canonical series"):
    download_id, issue_id, source = await completed_download(factory, tmp_path)
    async with factory.begin() as session:
        await session.execute(delete(DownloadHistory).where(DownloadHistory.id == download_id))
        issue = await session.get(Issue, issue_id)
        issue.page_count = 48
        issue.release_date = date(2025, 2, 1)
        issue.store_date = date(2024, 12, 26)
        creator = Creator(name="Catalog Writer")
        session.add(creator)
        await session.flush()
        session.add(IssueCreator(issue_id=issue_id, creator_id=creator.id, role="writer"))
    with ZipFile(source, "w") as archive:
        for page in range(54):
            archive.writestr(f"page-{page:03}.jpg", f"page {page}".encode())
        archive.writestr(
            "ComicInfo.xml",
            f"<ComicInfo><Series>{embedded_title}</Series><Issue>50-X</Issue>"
            "<writer>Local Writer</writer><PageCount>54</PageCount>"
            "<Notes>Original note [CVDB123]</Notes>"
            "<Year>2024</Year><Month>12</Month></ComicInfo>",
        )
    return issue_id, source


async def test_worker_refuses_changed_issue_identity_before_replacing_an_owned_copy(
    identity_probe_db, tmp_path, monkeypatch
):
    from pathlib import Path
    from unittest.mock import AsyncMock

    from pullbox.api.v1.issues import preview_import_file_metadata
    from pullbox.config import get_settings
    from pullbox.models.config import SystemConfig
    from pullbox.schemas.issue import ManualFileImportPreviewRequest
    from pullbox.tasks import issue_import_task
    from tests.integration.test_metron_folder_import import _archive

    _, factory, _ = identity_probe_db
    issue_id, source = await gargoyle_case(factory, tmp_path)
    monkeypatch.setenv("PULLBOX_METADATA_PAIRED_IMPORT_WRITER_ENABLED", "false")
    get_settings.cache_clear()
    monkeypatch.setattr(issue_import_task, "get_session_factory", lambda: factory)
    monkeypatch.setattr(issue_import_task, "_issue_import_states", {})
    monkeypatch.setattr(issue_import_task, "_queue_issue_import_progress", AsyncMock())
    try:
        async with factory.begin() as session:
            (
                await session.get(SystemConfig, "update_embedded_comicinfo_from_match_on_import")
            ).value = "false"
        async with factory.begin() as session:
            prepared = await prepare_manual_issue_import(
                session, issue_id=issue_id, file_path=str(source), move_to_library=True
            )
            owned = await execute_manual_issue_import(session, prepared, preserve_source=True)
            registered = owned.library_file.id
            target = Path(owned.library_file.file_path)
        before = target.read_bytes()
        async with factory() as session:
            assert (
                await preview_import_file_metadata(
                    issue_id,
                    ManualFileImportPreviewRequest(file_path=str(source)),
                    None,
                    session,
                    Response(),
                )
                is None
            )
        changed = _archive(source, issue_id="43", series_id="12")
        await issue_import_task._run_issue_import(issue_id, {"file_path": str(source)})
        state = issue_import_task.get_issue_import_progress_state(issue_id)
        assert state.state == "failed" and "Metron issue ID 43" in state.error_message
        assert target.read_bytes() == before and source.read_bytes() == changed
        async with factory() as session:
            assert (await session.scalars(select(LibraryFile.id))).all() == [registered]
    finally:
        get_settings.cache_clear()


async def test_issue_shortcut_checks_current_ownership_and_comicvine_compatibility(
    identity_probe_db, tmp_path
):
    from pullbox.core.metadata_identity import (
        ExternalIdentityRef,
        IdentityNamespace,
        MetadataEntityKind,
    )
    from pullbox.models.metadata_identity import IssueExternalIdentity
    from pullbox.services.manual_import_metadata_review import other_verified_issue_id

    _, factory, _ = identity_probe_db
    selected, _ = await gargoyle_case(factory, tmp_path)
    ref = ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.ISSUE, "124")
    async with factory.begin() as session:
        target = Issue(
            series_id=(await session.get(Issue, selected)).series_id,
            comicvine_id=125,
            issue_number=51,
        )
        session.add(target)
        await session.flush()
        target_id = target.id
        claim = IssueExternalIdentity(
            issue_id=target_id,
            identity_namespace=ref.namespace,
            external_id=ref.external_id,
            verification_state="verified",
            evidence_kind="provider_result",
        )
        session.add(claim)
        await session.flush()
        assert await other_verified_issue_id(session, ref, selected) is None
        target.comicvine_id = 124
        await session.flush()
        assert await other_verified_issue_id(session, ref, selected) == target_id
        assert await other_verified_issue_id(session, ref, target_id) is None
        await session.delete(claim)
    async with factory() as session:
        # The legacy ID alone must not stand in for the removed verified link.
        assert await other_verified_issue_id(session, ref, selected) is None


async def test_manual_review_requires_choices_then_imports_paired_copy(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    issue_id, source = await gargoyle_case(factory, tmp_path)
    original = source.read_bytes()
    async with factory() as session:
        plan = await read_manual_metadata_plan(session, issue_id)
    review = await preview_manual_import_metadata(plan, source, {})
    assert not review.preview.ready
    conflicts = {item.key: item for item in review.preview.conflicts}
    assert {"issue.page_count", "issue.cover_date", "issue.credits"} <= conflicts.keys()
    assert [(o.value, o.selectable) for o in conflicts["issue.cover_date"].options] == [
        ("2025-02-01", True),
        ("2024-12-?", False),
    ]
    assert "archive" in conflicts["issue.page_count"].note.lower()
    choices = {item.key: "library" for item in review.preview.conflicts}
    choices["issue.page_count"] = "ComicInfo.xml"
    choices["issue.credits"] = "ComicInfo.xml"
    approved = await preview_manual_import_metadata(plan, source, choices)
    assert approved.preview.ready
    assert source.read_bytes() == original
    async with factory() as session:
        prepared = await prepare_manual_issue_import(
            session, issue_id=issue_id, file_path=str(source), move_to_library=True
        )
        result = await execute_manual_issue_import(
            session,
            prepared,
            metadata_approval=FileMetadataApproval(
                review_key=approved.preview.review_key, choices=choices
            ),
        )
        await session.commit()
        with ZipFile(result.library_file.file_path) as archive:
            ci = ET.fromstring(archive.read("ComicInfo.xml"))
            mi = ET.fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("PageCount") == mi.findtext("PageCount") == "54"
            assert ci.findtext("Year") == "2025" and ci.findtext("Month") == "2"
            assert mi.findtext("CoverDate") == "2025-02-01"
            assert mi.findtext("StoreDate") == "2024-12-26"
            assert ci.findtext("Writer") == mi.findtext("Credits/Credit/Creator") == "Local Writer"
            assert ci.find("Issue") is None and ci.find("writer") is None
            assert archive.read("page-053.jpg") == b"page 53"
        assert (await session.get(Issue, issue_id)).page_count == 48
    assert source.read_bytes() == original


@pytest.mark.parametrize("change", ["file", "file_identity", "metadata", "choices", "unresolved"])
async def test_manual_review_rejects_stale_or_incomplete_approval(
    identity_probe_db, tmp_path, change
):
    _, factory, _ = identity_probe_db
    issue_id, source = await gargoyle_case(factory, tmp_path)
    async with factory() as session:
        plan = await read_manual_metadata_plan(session, issue_id)
    preview = await preview_manual_import_metadata(plan, source, {})
    choices = {item.key: "library" for item in preview.preview.conflicts}
    review = await preview_manual_import_metadata(plan, source, choices)
    if change == "file":
        with ZipFile(source, "a") as archive:
            archive.writestr("new-page.jpg", b"new")
    elif change == "file_identity":
        with ZipFile(source, "w") as archive:
            archive.writestr("001.jpg", b"first page")
            archive.writestr("002.jpg", b"second page")
            archive.writestr(
                "ComicInfo.xml",
                "<ComicInfo><Number>50-X</Number><Notes>[CVDB124]</Notes></ComicInfo>",
            )
    elif change == "metadata":
        async with factory.begin() as session:
            (await session.get(Issue, issue_id)).page_count = 49
    elif change == "choices":
        choices["issue.page_count"] = "ComicInfo.xml"
    else:
        review, choices = preview, {}
    before = source.read_bytes()
    async with factory() as session:
        prepared = await prepare_manual_issue_import(
            session, issue_id=issue_id, file_path=str(source), move_to_library=True
        )
        with pytest.raises(ManualIssueImportError, match=r"review|preview"):
            await execute_manual_issue_import(
                session,
                prepared,
                metadata_approval=FileMetadataApproval(
                    review_key=review.preview.review_key, choices=choices
                ),
            )
        await session.rollback()
    assert source.read_bytes() == before

    async with factory() as session:
        assert await session.scalar(select(LibraryFile.id)) is None
    assert not list((tmp_path / "comics").rglob("*.cbz"))


@pytest.mark.parametrize("case", ["confirm", "no-confirm", "changed-target", "source-is-target"])
async def test_editor_replacement_needs_separate_current_file_confirmation(
    identity_probe_db, tmp_path, case
):
    from pathlib import Path

    from pullbox.api.v1.issues import preview_import_file_metadata
    from pullbox.schemas.issue import ManualFileImportPreviewRequest, ManualMetadataApproval

    _, factory, _ = identity_probe_db
    issue_id, source = await gargoyle_case(factory, tmp_path)
    original = source.read_bytes()
    async with factory() as session:
        plan = await read_manual_metadata_plan(session, issue_id)
        choices = {
            row.key: "library"
            for row in (await preview_manual_import_metadata(plan, source, {})).preview.conflicts
        }
        reviewed = (await preview_manual_import_metadata(plan, source, choices)).preview
        args = dict(issue_id=issue_id, file_path=str(source), move_to_library=True)
        initial = await execute_manual_issue_import(
            session,
            await prepare_manual_issue_import(session, **args),
            metadata_approval=FileMetadataApproval(review_key=reviewed.review_key, choices=choices),
        )
        file_id = initial.library_file.id
        target = Path(initial.library_file.file_path)
        await session.commit()
    body = ManualFileImportPreviewRequest.model_validate(
        {
            "file_path": str(source),
            "editor": {
                "edits": {
                    "title": {"source": "custom", "value": "Reviewed replacement"},
                    "credits": {"source": "library"},
                    "cover_date": {"source": "library"},
                    "page_count": {"source": "library"},
                }
            },
        }
    )
    async with factory() as session:
        if case == "source-is-target":
            from fastapi import HTTPException

            before = target.read_bytes()
            with pytest.raises(HTTPException, match="separate source") as rejected:
                await preview_import_file_metadata(
                    issue_id,
                    body.model_copy(update={"file_path": str(target)}),
                    None,
                    session,
                    Response(),
                )
            assert rejected.value.status_code == 409 and target.read_bytes() == before
            return
        preview = await preview_import_file_metadata(issue_id, body, None, session, Response())
        assert preview.ready and preview.existing_file_id == file_id
    if case == "changed-target":
        import os

        stat = target.stat()
        with target.open("r+b") as file:
            file.write(b"external edit")
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    target_before = target.read_bytes()
    approval = ManualMetadataApproval(
        review_key=preview.review_key,
        editor=body.editor,
        replace_file_id=None if case == "no-confirm" else file_id,
    )
    async with factory() as session:
        prepared = await prepare_manual_issue_import(session, **args)
        if case != "confirm":
            with pytest.raises(ManualIssueImportError, match=r"review|confirm"):
                await execute_manual_issue_import(session, prepared, metadata_approval=approval)
            await session.rollback()
            assert target.read_bytes() == target_before
            assert (await session.get(Issue, issue_id)).title != "Reviewed replacement"
        else:
            result = await execute_manual_issue_import(
                session, prepared, metadata_approval=approval
            )
            await session.commit()
            assert (await session.get(Issue, issue_id)).title == "Reviewed replacement"
            with ZipFile(result.library_file.file_path) as archive:
                assert (
                    ET.fromstring(archive.read("ComicInfo.xml")).findtext("Title")
                    == "Reviewed replacement"
                )
    assert source.read_bytes() == original


@pytest.mark.parametrize("changed", [False, True])
async def test_manual_editor_previews_and_applies_only_approved_edits(
    identity_probe_db, tmp_path, changed
):
    from pullbox.api.v1.issues import preview_import_file_metadata
    from pullbox.schemas.issue import ManualFileImportPreviewRequest, ManualFileImportRequest

    _, factory, _ = identity_probe_db
    issue_id, source = await gargoyle_case(factory, tmp_path, embedded_title="File edition")
    original = source.read_bytes()
    review = {
        "choices": {"series.title": "ComicInfo.xml"},
        "file_path": str(source),
        "editor": {
            "edits": {
                "page_count": {"source": "custom", "value": "52"},
                "credits": {"source": "library"},
                "cover_date": {"source": "library"},
                "tags": {"source": "custom", "value": "Noir"},
                "notes": {"source": "custom", "value": "Reviewed scan"},
                "review": {"source": "custom", "value": "Reader review"},
                "black_and_white": {"source": "custom", "value": "No"},
                "series_groups": {"source": "custom", "value": "Elseworlds\nGotham"},
                "alternate_number": {"source": "custom", "value": "007-A"},
                "alternative_number": {"source": "custom", "value": "105"},
                "collection_title": {"source": "custom", "value": "Gotham Collection"},
                "reprints": {"source": "custom", "value": "A, Vol. 1 #2\nGotham #3"},
                "universes": {"source": "custom", "value": [{"name": "Gotham"}]},
                "story_titles": {"source": "custom", "value": "Opening\nSecond feature"},
                "prices": {"source": "custom", "value": [{"country": "GB", "amount": "2.990"}]},
                "isbn": {"source": "custom", "value": "0-8044-2957-X"},
                "gtin": {"source": "isbn"},
                "web_links": {
                    "source": "custom",
                    "value": [{"url": "https://publisher.example/book", "primary": True}],
                },
            }
        },
    }
    async with factory() as session:
        from fastapi import HTTPException

        with pytest.raises(HTTPException, match="series editor"):
            await preview_import_file_metadata(
                issue_id,
                ManualFileImportPreviewRequest.model_validate(review),
                None,
                session,
                Response(),
            )
        review["choices"]["series.title"] = "library"
        preview = await preview_import_file_metadata(
            issue_id,
            ManualFileImportPreviewRequest.model_validate(review),
            None,
            session,
            Response(),
        )
        conflict = next(c for c in preview.conflicts if c.key == "series.title")
        assert [option.source for option in conflict.options if option.selectable] == ["library"]
        assert preview.ready and preview.editor_available and preview.editor_fields
        assert any(change.after == "52" for change in preview.changes)
        assert (await session.get(Issue, issue_id)).page_count == 48
        assert await session.scalar(select(LibraryFile)) is None
    if changed:
        review["editor"]["edits"]["page_count"]["value"] = "51"
    request = ManualFileImportRequest.model_validate(
        {
            "file_path": str(source),
            "metadata_approval": {
                "review_key": preview.review_key,
                "choices": review["choices"],
                "editor": review["editor"],
            },
        }
    )
    async with factory() as session:
        prepared = await prepare_manual_issue_import(
            session, issue_id=issue_id, file_path=str(source), move_to_library=True
        )
        if changed:
            with pytest.raises(ManualIssueImportError, match="review"):
                await execute_manual_issue_import(
                    session, prepared, metadata_approval=request.metadata_approval
                )
            await session.rollback()
            assert await session.scalar(select(LibraryFile)) is None
            assert (await session.get(Issue, issue_id)).page_count == 48
        else:
            result = await execute_manual_issue_import(
                session, prepared, metadata_approval=request.metadata_approval
            )
            await session.commit()
            from pullbox.models import Series

            assert await session.scalar(select(Series.title)) == "Canonical series"
            assert (await session.get(Issue, issue_id)).page_count == 52
            with ZipFile(result.library_file.file_path) as archive:
                ci = ET.fromstring(archive.read("ComicInfo.xml"))
                mi = ET.fromstring(archive.read("MetronInfo.xml"))
                assert ci.findtext("PageCount") == mi.findtext("PageCount") == "52"
                assert ci.findtext("GTIN") == "9780804429573"
                assert (
                    ci.findtext("Web")
                    == mi.findtext("URLs/URL")
                    == "https://publisher.example/book"
                )
                assert mi.find("URLs/URL").get("primary") == "true"
                assert mi.findtext("GTIN/ISBN") == "0-8044-2957-X" and mi.find("GTIN/UPC") is None
                assert ci.findtext("Series") == "Canonical series"
                assert ci.findtext("Tags") == mi.findtext("Tags/Tag") == "Noir"
                assert ci.findtext("Notes").startswith("Reviewed scan [CVDB123]")
                assert mi.findtext("Notes") == "Reviewed scan"
                assert ci.findtext("Review") == "Reader review" and mi.find("Review") is None
                assert ci.findtext("BlackAndWhite") == "No" and ci.find("Manga") is None
                assert ci.findtext("SeriesGroup") == "Elseworlds, Gotham"
                assert (
                    ci.findtext("AlternateNumber") == "007-A"
                    and mi.findtext("AlternativeNumber") == "105"
                )
                assert mi.findtext("CollectionTitle") == "Gotham Collection"
                assert mi.findtext("Universes/Universe/Name") == "Gotham"
                assert [s.text for s in mi.findall("Stories/Story")] == [
                    "Opening",
                    "Second feature",
                ]
                assert ci.findtext("Title") not in {"Opening", "Second feature"}
                price = mi.find("Prices/Price")
                assert (price.get("country"), price.text) == ("GB", "2.990")
                assert ci.find("Prices") is None
                assert mi.find("Universes/Universe/Designation") is ci.find("Universes") is None
                assert [(r.text, r.get("id")) for r in mi.findall("Reprints/Reprint")] == [
                    ("A, Vol. 1 #2", None),
                    ("Gotham #3", None),
                ]
                assert ci.find("CollectionTitle") is None
                assert archive.read("page-053.jpg") == b"page 53"
    assert source.read_bytes() == original


@pytest.mark.parametrize(
    "xml",
    [
        "<Issue>99</Issue>",
        "<Issue>50-X</Issue><Number>99</Number>",
        "<Issue>50-X</Issue><Web>https://comicvine.gamespot.com/issue/4000-999999/</Web>",
    ],
)
@pytest.mark.parametrize("edit", [False, True], ids=["classic", "editor"])
async def test_manual_review_cannot_override_issue_identity(identity_probe_db, tmp_path, xml, edit):
    from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview

    _, factory, _ = identity_probe_db
    issue_id, source = await gargoyle_case(factory, tmp_path)
    with ZipFile(source, "w") as archive:
        archive.writestr("page.jpg", b"page")
        archive.writestr("ComicInfo.xml", f"<ComicInfo>{xml}</ComicInfo>")
    before = source.read_bytes()
    async with factory() as session:
        plan = await read_manual_metadata_plan(session, issue_id)
    with pytest.raises(ValueError):
        await preview_manual_import_metadata(
            plan, source, {}, editor=IssueMetadataEditorReview() if edit else None
        )
    assert source.read_bytes() == before
