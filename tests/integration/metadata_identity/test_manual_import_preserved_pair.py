"""Issue-page Import File must not introduce conflicting XML on a managed copy."""

from pathlib import Path
from zipfile import ZipFile

import pytest
from defusedxml import ElementTree
from sqlalchemy import delete, select

from pullbox.config import get_settings
from pullbox.core.file_safety import FileSafetyError, classify_resource_safety_exception
from pullbox.models import LibraryFile
from pullbox.models.config import SystemConfig
from pullbox.models.download import DownloadHistory
from pullbox.models.issue import Issue, IssueStatus
from pullbox.services.issue_import_service import (
    ManualIssueImportError,
    execute_manual_issue_import,
    prepare_manual_issue_import,
)
from tests.integration.metadata_identity.test_download_paired_metadata import (
    completed_download,
    write_tagged_download,
)


async def tagged_manual_source(factory, root, count, method):
    download, issue, source = await completed_download(factory, root, method=method)
    async with factory.begin() as db:
        await db.execute(delete(DownloadHistory).where(DownloadHistory.id == download))
        (await db.get(Issue, issue)).status = IssueStatus.WANTED
    members = write_tagged_download(source, count)
    return issue, source, members


@pytest.fixture
def unpaired_import(monkeypatch):
    monkeypatch.setenv("PULLBOX_METADATA_PAIRED_IMPORT_WRITER_ENABLED", "false")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("unpaired_import")
@pytest.mark.parametrize("method,preserve", [("copy", False), ("move", True)])
@pytest.mark.parametrize("count", [2, 12])
async def test_manual_copy_checks_proposed_comicinfo(
    identity_probe_db, tmp_path, count, method, preserve
):
    _, factory, _ = identity_probe_db
    issue, source, members = await tagged_manual_source(factory, tmp_path, count, method)
    before = source.read_bytes()
    async with factory.begin() as db:
        prepared = await prepare_manual_issue_import(
            db, issue_id=issue, file_path=str(source), move_to_library=True
        )
        result = await execute_manual_issue_import(db, prepared, preserve_source=preserve)
        target = Path(result.library_file.file_path)
        snapshot = result.library_file.naming_snapshot
        assert result.ingest_policy.post_processing_method == "copy"
    assert source.read_bytes() == before and not source.samefile(target)
    with ZipFile(target) as comic:
        assert comic.read("MetronInfo.xml") == members["MetronInfo.xml"]
        for name in ("page-1.jpg", "page-2.jpg"):
            assert comic.read(name) == members[name]
        xml = ElementTree.fromstring(comic.read("ComicInfo.xml"))
        assert xml.findtext("PageCount") == str(count)
        if count == 2:
            assert xml.findtext("Series") == "Canonical series"
            assert "download_metadata_preserved" not in snapshot
        else:
            assert target.read_bytes() == before
            assert snapshot["download_metadata_preserved"]["page_counts"] == {
                "proposed_comicinfo": 2,
                "existing_metroninfo": 12,
            }


@pytest.mark.usefixtures("unpaired_import")
@pytest.mark.parametrize("count", [2, 12], ids=["compatible", "conflicting"])
async def test_ordinary_move_stops_before_xml_disagreement(identity_probe_db, tmp_path, count):
    _, factory, _ = identity_probe_db
    issue, source, members = await tagged_manual_source(factory, tmp_path, count, "move")
    original, modified = source.read_bytes(), source.stat().st_mtime_ns

    async def import_file(*, copy=False):
        async with factory.begin() as db:
            req = await prepare_manual_issue_import(
                db, issue_id=issue, file_path=str(source), move_to_library=True
            )
            assert req.ingest_policy.post_processing_method == "move"
            return (await execute_manual_issue_import(db, req, preserve_source=copy)).library_file

    if count == 2:
        owned = await import_file()
        assert not source.exists()
        with ZipFile(owned.file_path) as archive:
            assert (
                ElementTree.fromstring(archive.read("ComicInfo.xml")).findtext("PageCount") == "2"
            )
            for name in ("MetronInfo.xml", "page-1.jpg", "page-2.jpg"):
                assert archive.read(name) == members[name]
        return

    with pytest.raises(ManualIssueImportError, match="Copy instead") as refused:
        await import_file()
    assert refused.value.status_code == 409
    assert refused.value.headers == {"X-Pullbox-Import-Recovery": "copy-instead"}
    assert (source.read_bytes(), source.stat().st_mtime_ns) == (original, modified)
    assert not list((tmp_path / "comics").rglob("*.cbz"))
    async with factory() as db:
        assert await db.scalar(select(LibraryFile.id)) is None
        assert (await db.get(Issue, issue)).status == IssueStatus.WANTED
    owned = await import_file(copy=True)
    assert Path(owned.file_path).read_bytes() == original
    assert not source.samefile(owned.file_path)
    assert (source.read_bytes(), source.stat().st_mtime_ns) == (original, modified)
    assert owned.naming_snapshot["download_metadata_preserved"]["page_counts"] == {
        "proposed_comicinfo": 2,
        "existing_metroninfo": 12,
    }


@pytest.mark.usefixtures("unpaired_import")
@pytest.mark.parametrize("method", ["copy", "move"])
async def test_review_is_not_permission_to_import_a_corrupt_page(
    identity_probe_db, tmp_path, method
):
    _, factory, _ = identity_probe_db
    issue, source, members = await tagged_manual_source(factory, tmp_path, 12, method)
    page = members["page-1.jpg"]
    bad = source.read_bytes().replace(page, page[:-1] + bytes([page[-1] ^ 1]), 1)
    source.write_bytes(bad)
    with ZipFile(source) as archive:
        assert archive.testzip() == "page-1.jpg"
    with pytest.raises(ManualIssueImportError, match="could not read every archive member"):
        async with factory.begin() as db:
            req = await prepare_manual_issue_import(
                db, issue_id=issue, file_path=str(source), move_to_library=True
            )
            await execute_manual_issue_import(db, req, allow_resource_safety_exception=True)
    async with factory() as db:
        assert await db.scalar(select(LibraryFile.id)) is None
    assert source.read_bytes() == bad
    assert not list((tmp_path / "comics").rglob("*.cbz"))


@pytest.mark.usefixtures("unpaired_import")
async def test_size_review_remains_required_before_preserving_pair(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    issue, source, _ = await tagged_manual_source(factory, tmp_path, 12, "copy")
    with ZipFile(source, "a") as archive:
        archive.writestr("notes.txt", b"x" * 1048576)
    before = source.read_bytes()
    async with factory.begin() as db:
        await db.merge(SystemConfig(key="archive_size_limit_mb", value="1", value_type="int"))
    with pytest.raises(FileSafetyError) as blocked:
        async with factory.begin() as db:
            req = await prepare_manual_issue_import(
                db, issue_id=issue, file_path=str(source), move_to_library=True
            )
            await execute_manual_issue_import(db, req)
    assert classify_resource_safety_exception(blocked.value).kind == "archive_decompressed_size"
    async with factory.begin() as db:
        assert await db.scalar(select(LibraryFile.id)) is None
        req = await prepare_manual_issue_import(
            db, issue_id=issue, file_path=str(source), move_to_library=True
        )
        result = await execute_manual_issue_import(db, req, allow_resource_safety_exception=True)
        assert Path(result.library_file.file_path).read_bytes() == before
    assert source.read_bytes() == before


@pytest.mark.usefixtures("unpaired_import")
@pytest.mark.parametrize("changed", [False, True], ids=["confirmed", "stale"])
async def test_replacing_from_a_tagged_cb7_preserves_source_and_conflicting_documents(
    identity_probe_db, tmp_path, changed
):
    from pullbox.core.library_import_review import ImportTargetReviewError, import_target_version
    from tests.unit.test_nonzip_metadata_writing import nonzip_archive

    _, factory, _ = identity_probe_db
    issue, source, _ = await tagged_manual_source(factory, tmp_path, 2, "copy")
    async with factory.begin() as db:
        initial = await prepare_manual_issue_import(
            db, issue_id=issue, file_path=str(source), move_to_library=True
        )
        owned = (await execute_manual_issue_import(db, initial)).library_file
        owned_path = Path(owned.file_path)
        reviewed = await import_target_version(owned)
    old_archive = owned_path.read_bytes()
    members = write_tagged_download(source, 12)
    other = nonzip_archive(source.with_suffix(".cb7"), list(members.items()))
    original = other.read_bytes()
    async with factory.begin() as db:
        replacement = await prepare_manual_issue_import(
            db, issue_id=issue, file_path=str(other), move_to_library=True
        )
        if changed:
            newer = owned_path.with_suffix(".new")
            newer.write_bytes(old_archive)
            newer.replace(owned_path)
            with pytest.raises(ImportTargetReviewError, match="changed after preview"):
                await execute_manual_issue_import(db, replacement, reviewed_target=reviewed)
            assert other.read_bytes() == original and owned_path.read_bytes() == old_archive
            assert not list((tmp_path / "trash").rglob("*.cbz"))
            return
        result = await execute_manual_issue_import(db, replacement, reviewed_target=reviewed)
        assert (
            result.library_file.naming_snapshot["download_metadata_preserved"]["page_counts"][
                "existing_metroninfo"
            ]
            == 12
        )
        with ZipFile(result.library_file.file_path) as book:
            assert {n: book.read(n) for n in book.namelist()} == members
    assert other.read_bytes() == original
    assert any(p.read_bytes() == old_archive for p in (tmp_path / "trash").rglob("*.cbz"))
