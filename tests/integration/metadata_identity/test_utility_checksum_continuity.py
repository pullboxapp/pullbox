"""Integrity reports observe bytes. Only a verified conversion can advance the checksum."""

import hashlib
import io
import json
import os
from pathlib import Path
from zipfile import ZipFile

import pytest
from PIL import Image
from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.models import Issue, LibraryFile
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryFileStorageMode
from pullbox.services.library_convert_service import convert_library_file
from pullbox.services.rescan_checksums import current_digest
from pullbox.utilities.base_executor import JobRunSummary
from pullbox.utilities.executors.file_converter import FileConverterExecutor
from pullbox.utilities.executors.integrity_checker import IntegrityCheckerExecutor
from pullbox.utilities.executors.mass_convert_pipeline import MassConvertPipelineExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType, UtilityJob, UtilityJobItem
from tests.integration.metadata_identity.test_library_paired_conversion import (
    paired_conversion_setting,  # noqa: F401
    registered_cb7,
)
from tests.integration.metadata_identity.test_rescan_checksums import _import
from tests.utilities.test_mass_convert_pipeline import _create_tracked_library_file


async def _run(factory, kind, source, trash, **options):
    job_type, executor = {
        "check": (JobType.INTEGRITY_CHECK, IntegrityCheckerExecutor),
        "convert": (JobType.FILE_CONVERT, FileConverterExecutor),
        "mass": (JobType.MASS_CONVERT_PIPELINE, MassConvertPipelineExecutor),
        "paired": (JobType.MASS_CONVERT_PIPELINE, MassConvertPipelineExecutor),
    }[kind]
    manager = JobQueueManager(factory)
    manager.register_executor(job_type, executor)
    config = dict(scope="manual", file_paths=[str(source)], trash_folder=str(trash), **options)
    if kind == "convert":
        config["target_format"] = "cbz"
    if kind in {"mass", "paired"}:
        config["steps"] = [1, 2, 4] if kind == "paired" else [1, 4]
    async with factory.begin() as session:
        job = await manager.create_job(session, job_type, kind, config)
    await manager.dispatch_next()
    async with factory() as session:
        saved = await session.get(UtilityJob, job.id)
        item = await session.scalar(select(UtilityJobItem).where(UtilityJobItem.job_id == job.id))
        assert item is not None, saved.error_message
        return saved, item


def _book(path, order):
    with ZipFile(path, "w") as archive:
        for n, color in enumerate(order):
            page = io.BytesIO()
            Image.new("RGB", (10, 10), color).save(page, "PNG")
            archive.writestr(f"{n}.png", page.getvalue())


@pytest.mark.parametrize("depth", ["quick", "deep"])
@pytest.mark.parametrize("proof", ["saved", "import", "referenced", "missing"])
async def test_integrity_report_does_not_adopt_reordered_pages(
    identity_probe_db, tmp_path, proof, depth
):
    _, factory, _ = identity_probe_db
    path = tmp_path / "Batman 001.cbz"
    _book(path, ["black", "white"])
    stat = path.stat()
    signature = build_managed_placement_signature(path)
    async with factory.begin() as session:
        file = await _create_tracked_library_file(session, path, library_root_path=tmp_path)
        if proof == "import":
            file.source_signature = signature
        elif proof != "missing":
            file.file_hash = signature["content_digest"]
        if proof == "referenced":
            file.storage_mode = LibraryFileStorageMode.REFERENCED
    _book(path, ["white", "black"])
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert path.stat().st_size == stat.st_size
    changed = path.read_bytes()
    job, item = await _run(factory, "check", path, tmp_path / "trash", scan_depth=depth)
    assert job.completed_items == 1, item.error_message
    async with factory() as session:
        saved = await session.get(LibraryFile, file.id)
        issue = await session.get(Issue, file.issue_id)
        assert saved.file_hash == file.file_hash and saved.source_signature == file.source_signature
        assert saved.storage_mode == file.storage_mode
        assert issue.integrity_status == ("healthy" if proof == "missing" else "warning")
        details = json.loads(issue.integrity_details)
        assert details["checksum_status"] == ("unverified" if proof == "missing" else "mismatch")
    if proof != "missing":
        assert job.warning_count == 1 and "checksum" in item.warning_message.lower()
        assert "review" in item.warning_message.lower()
    else:
        assert job.warning_count == 1 and "no verified checksum" in item.warning_message.lower()
    assert path.read_bytes() == changed


@pytest.mark.parametrize("changed", [False, True])
async def test_quarantine_respects_tracked_checksum(identity_probe_db, tmp_path, changed):
    _, factory, _ = identity_probe_db
    source = tmp_path / "Broken 001.cbz"
    source.write_bytes(b"PK\x03\x04broken")
    async with factory.begin() as session:
        file = await _create_tracked_library_file(session, source, library_root_path=tmp_path)
        file.issue.status = IssueStatus.OWNED
        file.file_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    if changed:
        source.write_bytes(b"PK\x03\x04edited")
    _, item = await _run(factory, "check", source, tmp_path / "trash", corrupt_action="quarantine")
    result = json.loads(item.after_state)
    assert result["status"] == "corrupt"
    assert result["checksum_status"] == ("mismatch" if changed else "matched")
    async with factory() as session:
        saved = await session.get(LibraryFile, file.id)
        if changed:
            assert result["action"] == "report" and source.read_bytes() == b"PK\x03\x04edited"
            assert saved.file_hash == file.file_hash
        else:
            assert saved is None and not source.exists()
            assert Path(result["trash_path"]).read_bytes() == b"PK\x03\x04broken"


async def test_repack_refuses_output_changed_before_registration(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    path = tmp_path / "Batman 001.cbz"
    _book(path, ["black", "white"])
    async with factory.begin() as session:
        file = await _create_tracked_library_file(session, path, library_root_path=tmp_path)
        file.file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    config = {
        "file_paths": [str(path)],
        "target_format": "cbz",
        "trash_folder": str(tmp_path / "trash"),
    }
    executor = FileConverterExecutor()
    async with factory() as session:
        context = await executor.build_job_context(session, config)
    (item,) = await executor.generate_items(config, context)
    result = executor.process_item(item, config, context)
    assert result.after_state.get("path") == str(path), result.error_message
    stat = path.stat()
    data = path.read_bytes().replace(b"0.png", b"2.png")
    assert data != path.read_bytes()
    path.write_bytes(data)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    async with factory() as session:
        with pytest.raises(ValidationError, match="output changed"):
            await executor.apply_item_result(
                session, UtilityJobItem(), item, result, config, context, JobRunSummary()
            )
        assert (await session.get(LibraryFile, file.id)).file_hash == file.file_hash


async def test_integrity_and_repack_use_verified_enrichment_not_import_bytes(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, file, _, source, _ = await _import(session, tmp_path)
        await session.commit()
    for kind in ("check", "mass"):
        options = {"repack_cbz": True} if kind == "mass" else {}
        job, item = await _run(factory, kind, source, tmp_path / "trash", **options)
        assert job.completed_items == 1 and not job.warning_count, item.error_message
        async with factory() as session:
            saved = await session.get(LibraryFile, file.id)
            assert saved.source_signature == file.source_signature
            if kind == "check":
                assert saved.file_hash is None
                assert json.loads(item.after_state)["checksum_status"] == "matched"
            else:
                assert saved.file_hash == hashlib.sha256(source.read_bytes()).hexdigest()


@pytest.mark.usefixtures("paired_conversion_setting")
@pytest.mark.parametrize("kind", ["library", "convert", "mass", "paired"])
@pytest.mark.parametrize("changed", [False, True])
async def test_conversion_uses_verified_input_and_registers_output(
    identity_probe_db, tmp_path, kind, changed
):
    _, factory, _ = identity_probe_db
    source, file_id, issue_id, _, root_id = await registered_cb7(factory, tmp_path)
    signature = build_managed_placement_signature(source)
    async with factory.begin() as session:
        file = await session.get(LibraryFile, file_id)
        file.source_signature = signature
        if kind in {"mass", "library"}:
            file.file_hash = signature["content_digest"]
        (await session.get(Issue, issue_id)).status = IssueStatus.OWNED
    if changed:
        source.write_bytes(source.read_bytes() + b"changed")
    before = source.read_bytes()
    trash = tmp_path / "trash"
    target = source.with_suffix(".cbz")
    if kind == "library":
        async with factory() as session:
            request = convert_library_file(
                session, source=source, trash_dir=trash, trash_relative_path=source.name
            )
            if changed:
                with pytest.raises(ValidationError, match=r"(?i)checksum"):
                    await request
            else:
                backup = Path((await request).original_trash_path)
    else:
        job, item = await _run(factory, kind, source, trash)
        if changed:
            assert job.failed_items == 1 and "checksum" in item.error_message.lower()
        else:
            assert job.completed_items == 1, item.error_message
            backup = Path(json.loads(item.after_state)["original_path"])
    async with factory() as session:
        saved = await session.get(LibraryFile, file_id)
        assert (saved.issue_id, saved.library_root_id) == (issue_id, root_id)
        assert (await session.get(Issue, issue_id)).status == IssueStatus.OWNED
        assert saved.source_signature == signature
        if changed:
            assert saved.file_path == str(source) and saved.file_hash == file.file_hash
            assert source.read_bytes() == before and not target.exists()
            assert not any(p.is_file() for p in trash.rglob("*"))
            return
        assert saved.file_path == str(target) and backup.read_bytes() == before
        assert saved.file_hash == hashlib.sha256(target.read_bytes()).hexdigest()
        assert await current_digest(session, saved) == saved.file_hash
        with ZipFile(target) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            assert "ComicInfo.xml" in archive.namelist()
            assert ("MetronInfo.xml" in archive.namelist()) == (kind in {"library", "paired"})
