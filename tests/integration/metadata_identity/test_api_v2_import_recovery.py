"""A completed import may recover exactly one staged file, after a fresh approval."""

import os
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models import Issue, LibraryFile
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportFileHandlingMode,
    ImportJob,
)
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryRoot
from tests.integration.metadata_identity.test_api_v2_import_readiness import snapshot, stage
from tests.integration.metadata_identity.test_api_v2_imports import api as api
from tests.integration.metadata_identity.test_api_v2_imports import sec_db as sec_db
from tests.integration.test_native_orphan_recovery import _follow_up
from tests.unit.test_import_deferred_recovery import add_file

pytest_plugins = ["conftest_security"]

PAIR = (
    b"<MetronInfo><Series><Name>Harbor Lights</Name></Series>"
    b"<Number>13a</Number><PageCount>2</PageCount></MetronInfo>"
)


def url(j, fid):
    return f"/{j}/follow-up/files/{fid}/recover"


def approve(plan):
    return {
        "file_id": plan["file"]["id"],
        "library_issue_id": plan["target_issue"]["id"],
        "confirm": True,
        "confirm_files": True,
        "confirm_xml": plan["xml"],
        "confirm_conversion": plan["conversion"],
        "confirmation": plan["confirmation"],
    }


async def setup(api, factory, path, *, mode="copy", namespace=IdentityNamespace.GCD):
    async with factory() as db:
        service, job, parent, file, _, issue, comic = await _follow_up(db, path, namespace)
        root = await db.get(LibraryRoot, job.target_library_root_id)
        if mode == "in_place":
            root.allow_referenced_registrations = True
            root.path = job.source_path
            job.target_library_root_id = None
            job.file_handling_mode = ImportFileHandlingMode.IN_PLACE
            job.effective_transfer_method = "leave_in_place"
            job.move_to_library = False
        if mode in {"convert", "xml_convert"}:
            job.file_formats = "cbz,zip"
            comic = comic.rename(comic.with_suffix(".zip"))
            if mode == "xml_convert":
                with ZipFile(comic, "a") as archive:
                    archive.writestr("MetronInfo.xml", PAIR)
                file.file_size = comic.stat().st_size
            file.file_name = comic.name
            file.file_path = str(comic)
            file.source_signature = build_file_identity_signature(comic)
        job.convert_to_preferred_format = mode == "convert"
        job.update_embedded_comicinfo_from_match = mode in {"xml", "xml_convert"}
        if mode == "xml":
            issue.comicvine_id = 809
        job.monitored = False
        job.search_on_add = False
        await db.commit()
        j, gid, fid, iid, rid = job.id, parent.id, file.id, issue.id, root.id
    await stage(api, j, fid, iid)
    return j, gid, fid, iid, rid, comic, service


@pytest.mark.parametrize("mode", ["copy", "in_place", "convert", "xml", "xml_convert"])
async def test_review_register_and_rollback_one_file(api, sec_db, tmp_path, mode, monkeypatch):
    fetch = AsyncMock(side_effect=AssertionError("Recovery must use saved metadata only"))
    monkeypatch.setattr("pullbox.services.metadata_service.MetadataService.fetch_issue", fetch)

    j, gid, fid, iid, rid, comic, service = await setup(api, sec_db, tmp_path, mode=mode)
    base = url(j, fid)
    original = comic.read_bytes()
    before = await snapshot(sec_db, j, gid, fid)
    plan = await api(base + "/preview", {}, key="execution")
    assert plan["job_id"] == j and plan["file"]["id"] == fid
    assert plan["file"]["series_id"] == gid and plan["target_issue"]["id"] == iid
    assert plan["source_preserved"] and plan["file"]["size_bytes"] == len(original)
    assert plan["target_library_root_id"] == rid
    assert plan["handling"] == ("in_place" if mode == "in_place" else "managed_copy")
    assert plan["xml"] == (mode in {"xml", "xml_convert"})
    assert plan["conversion"] == (mode in {"convert", "xml_convert"})
    assert str(tmp_path) not in str(plan)
    assert before == await snapshot(sec_db, j, gid, fid)
    body = approve(plan)
    for key in ("confirm_xml", "confirm_conversion"):
        await api(base + "/confirm", {**body, key: not body[key]}, key="execution", status=422)
    assert before == await snapshot(sec_db, j, gid, fid)
    result = await api(base + "/confirm", body, key="execution")
    assert result["file"]["matched_issue_id"] == iid
    assert result["file"]["status"] == "imported"
    assert result["registration"]["storage_mode"] == (
        "referenced" if mode == "in_place" else "managed"
    )
    assert result == await api(f"/{j}/files/{fid}")
    assert (await api(f"/{j}"))["status"] == "completed"
    await api(base + "/confirm", body, key="execution", status=409)
    async with sec_db() as db:
        saved = (await db.scalars(select(LibraryFile))).one()
        assert saved.issue_id == iid and saved.id == result["file"]["library_file_id"]
        saved_path = Path(saved.file_path)
        assert saved_path.is_file() and saved_path.samefile(comic) == (mode == "in_place")
        if plan["conversion"]:
            assert saved_path.suffix == ".cbz" and result["registration"]["converted"]
        if plan["xml"]:
            assert result["registration"]["embedded_comicinfo_updated"]
            with ZipFile(saved_path) as archive:
                assert b"Harbor Lights" in archive.read("ComicInfo.xml")
                if mode == "xml_convert":
                    assert archive.read("MetronInfo.xml") == PAIR
                else:
                    assert "MetronInfo.xml" not in archive.namelist()
        fetch.assert_not_called()
        assert comic.read_bytes() == original
        assert await service.rollback_import(db, j)
        assert not await db.scalar(select(LibraryFile.id))
        if mode != "in_place":
            assert not saved_path.exists()
    assert comic.read_bytes() == original and not service._metadata_service.mock_calls


async def test_only_remaining_metron_file_can_be_recovered(api, sec_db, tmp_path):
    j, gid, fid, iid, _, comic, _ = await setup(
        api, sec_db, tmp_path, namespace=IdentityNamespace.METRON
    )
    base = url(j, fid)
    async with sec_db.begin() as db:
        sibling = await add_file(
            db,
            await db.get(ImportJob, j),
            await db.get(ImportedSeries, gid),
            file_path=str(comic.with_name("held.cbz")),
            status=ImportedFileStatus.SAFETY_BLOCKED,
        )
        other = sibling.id
    await api(base + "/preview", {}, key="execution", status=409)
    async with sec_db.begin() as db:
        (await db.get(ImportedFile, other)).status = ImportedFileStatus.SKIPPED
    plan = await api(base + "/preview", {}, key="execution")
    result = await api(base + "/confirm", approve(plan), key="execution")
    assert result["file"]["status"] == "imported" and result["file"]["matched_issue_id"] == iid
    async with sec_db() as db:
        skipped = await db.get(ImportedFile, other)
        assert skipped.status == ImportedFileStatus.SKIPPED and skipped.library_file_id is None
        assert (await db.scalars(select(LibraryFile.issue_id))).all() == [iid]


async def test_recovery_rechecks_xml_values(api, sec_db, tmp_path):
    j, _, fid, iid, _, comic, _ = await setup(api, sec_db, tmp_path, mode="xml")
    base = url(j, fid)
    original = comic.read_bytes()
    plan = await api(base + "/preview", {}, key="execution")
    async with sec_db.begin() as db:
        (await db.get(Issue, iid)).description = "New summary after review"
    await api(base + "/confirm", approve(plan), key="execution", status=409)
    assert comic.read_bytes() == original
    assert not list((tmp_path / "library").rglob("*.cbz"))


async def test_recovery_scope_target_and_approval_are_explicit(api, sec_db, tmp_path):
    j, gid, fid, iid, _, comic, _ = await setup(
        api, sec_db, tmp_path, namespace=IdentityNamespace.METRON
    )
    base = url(j, fid)
    before = await snapshot(sec_db, j, gid, fid)
    for key in ("read", "write", "both"):
        await api(base + "/preview", {}, key=key, status=403)
    await api(base + "/preview", {"source_path": "/incoming"}, key="execution", status=422)
    await api(url(j, 999999) + "/preview", {}, key="execution", status=404)
    plan = await api(base + "/preview", {}, key="execution")
    body = approve(plan)
    for key in ("read", "write", "both", "acquire"):
        await api(base + "/confirm", body, key=key, status=409 if key == "acquire" else 403)
    for invalid in (
        {"confirm": False},
        {"confirm_files": False},
        {"confirm_files": 1},
        {"confirm_xml": "false"},
        {"override": True},
        {"confirm_acquisition": True},
    ):
        await api(base + "/confirm", {**body, **invalid}, key="execution", status=422)
    for stale in ({"confirmation": "bad"}, {"file_id": fid + 1}, {"library_issue_id": iid + 1}):
        await api(base + "/confirm", {**body, **stale}, key="execution", status=409)
    assert before == await snapshot(sec_db, j, gid, fid)
    assert comic.exists()


@pytest.mark.parametrize(
    "change",
    [
        "content",
        "missing",
        "symlink",
        "root",
        "owner",
        "revision",
        "policy",
        "identity",
        "claim",
        "another",
        "archive",
        "rollback",
        "hold",
        "nested",
        "move",
        "adoption",
        "arc",
        "source_root",
        "formats",
        "in_place_xml",
        "in_place_conversion",
    ],
)
async def test_recovery_never_executes_an_unreviewed_effect(api, sec_db, tmp_path, change):
    j, gid, fid, iid, rid, comic, _ = await setup(
        api, sec_db, tmp_path, mode="in_place" if change.startswith("in_place") else "copy"
    )
    base = url(j, fid)
    body = approve(await api(base + "/preview", {}, key="execution"))
    original = comic.read_bytes()
    async with sec_db.begin() as db:
        job = await db.get(ImportJob, j)
        group = await db.get(ImportedSeries, gid)
        file = await db.get(ImportedFile, fid)
        details = deepcopy(file.diagnostics)
        if change == "content":
            old = comic.stat()
            comic.write_bytes(original.replace(b"first page", b"other page"))
            os.utime(comic, ns=(old.st_atime_ns, old.st_mtime_ns))
        elif change == "missing":
            comic.unlink()
        elif change == "symlink":
            other = comic.rename(tmp_path / "moved.cbz")
            comic.symlink_to(other)
        elif change == "root":
            (await db.get(LibraryRoot, rid)).enabled = False
        elif change == "owner":
            (await db.get(Issue, iid)).status = IssueStatus.OWNED
        elif change == "revision":
            job.progress_revision += 1
        elif change == "policy":
            job.update_embedded_comicinfo_from_match = True
        elif change == "identity":
            (await db.get(Issue, iid)).issue_number = 22
        elif change == "claim":
            file.include_in_import = True
        elif change == "another":
            other_file = await add_file(db, job, group, file_path=str(tmp_path / "other.cbz"))
            other_file.status = ImportedFileStatus.NO_MATCH
        elif change == "archive":
            job.archived_at = datetime.now(UTC)
        elif change == "rollback":
            job.progress_snapshot = {"mode": "rollback"}
        elif change == "hold":
            details["safety_exception"] = {"allowed_once": True}
        elif change == "nested":
            details["nested_repair"] = {"approved": True}
        elif change == "move":
            job.effective_transfer_method = "move"
        elif change == "adoption":
            details["library_adoption"] = {"approved": True}
        elif change == "arc":
            job.story_arc_materialization_requested = True
        elif change == "source_root":
            job.source_path = str(tmp_path / "other")
        elif change == "formats":
            job.file_formats = "cbr"
        elif change == "in_place_xml":
            job.update_embedded_comicinfo_from_match = True
        elif change == "in_place_conversion":
            job.convert_to_preferred_format = True
        file.diagnostics = details
    before = await snapshot(sec_db, j, gid, fid)
    await api(base + "/confirm", body, key="execution", status=409)
    if change not in ("revision", "policy", "content"):
        await api(base + "/preview", {}, key="execution", status=409)
    assert before == await snapshot(sec_db, j, gid, fid)
    assert not list((tmp_path / "library").rglob("*.cbz"))
    if change not in ("missing", "content"):
        assert comic.read_bytes() == original
