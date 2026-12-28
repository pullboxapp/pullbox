"""Rollback must prove both the file and its current library registration."""

import hashlib
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.models import Issue, IssueVariant, LibraryFile, LibraryFileVariant
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryFileStorageMode
from pullbox.services.file_variants import _digest, placement
from pullbox.services.library_convert_service import convert_library_file
from pullbox.utilities.executors.file_converter import FileConverterExecutor
from pullbox.utilities.executors.integrity_checker import IntegrityCheckerExecutor
from pullbox.utilities.executors.mass_convert_pipeline import MassConvertPipelineExecutor
from pullbox.utilities.executors.rollback_executor import RollbackExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType, UtilityJob, UtilityJobItem
from tests.integration.metadata_identity.test_clean_library_qualification import _choose_cover
from tests.integration.metadata_identity.test_library_paired_conversion import (
    paired_conversion_setting,  # noqa: F401
    registered_cb7,
)
from tests.integration.metadata_identity.test_utility_checksum_continuity import _run


async def _undo(factory, parent):
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.INTEGRITY_CHECK, IntegrityCheckerExecutor)
    manager.register_executor(JobType.FILE_CONVERT, FileConverterExecutor)
    manager.register_executor(JobType.MASS_CONVERT_PIPELINE, MassConvertPipelineExecutor)
    manager.register_executor(JobType.ROLLBACK, RollbackExecutor)
    async with factory.begin() as session:
        job = await manager.queue_rollback_job(session, parent.id)
    await manager.dispatch_next()
    async with factory() as session:
        item = await session.scalar(select(UtilityJobItem).where(UtilityJobItem.job_id == job.id))
        return await session.get(UtilityJob, job.id), item


async def _legacy(factory, root, *, stale=False):
    path, fid, iid, _, _ = await registered_cb7(factory, root)
    async with factory.begin() as session:
        file = await session.get(LibraryFile, fid)
        file.source_signature = {}
        file.file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        file.naming_snapshot = {"original": path.name}
        file.original_metadata = {"ComicInfo.xml": "preserved"}
        issue = await session.get(Issue, iid)
        issue.status = IssueStatus.OWNED
        cover = await session.scalar(select(IssueVariant).where(IssueVariant.issue_id == iid))
        decision = LibraryFileVariant(
            library_file_id=fid,
            variant_id=cover.id,
            placement="0" * 64 if stale else placement(file),
            evidence=_digest(cover.variant_key),
            revision="a" * 32,
        )
        session.add(decision)
    return path, fid, iid, decision


async def _check_copy(factory, fid, iid, path, choice):
    async with factory() as session:
        file = await session.get(LibraryFile, fid)
        assert file.file_path == str(path) and file.issue_id == iid
        assert file.file_hash == hashlib.sha256(path.read_bytes()).hexdigest()
        assert not file.source_signature
        current = await session.scalar(
            select(LibraryFileVariant).where(LibraryFileVariant.library_file_id == fid)
        )
        assert current.variant_id == choice.variant_id and current.evidence == choice.evidence
        assert current.placement == placement(file)


@pytest.mark.usefixtures("paired_conversion_setting")
@pytest.mark.parametrize("kind", ["convert", "mass", "paired", "library"])
async def test_legacy_cover_follows_verified_conversion_and_rollback(
    identity_probe_db, tmp_path, kind
):
    _, factory, _ = identity_probe_db
    source, fid, iid, choice = await _legacy(factory, tmp_path)
    before = source.read_bytes()
    trash = tmp_path / "trash"
    if kind == "library":
        async with factory() as session:
            await convert_library_file(
                session, source=source, trash_dir=trash, trash_relative_path=source.name
            )
    else:
        job, item = await _run(factory, kind, source, trash)
        assert job.completed_items == 1, item.error_message
    output = source.with_suffix(".cbz")
    await _check_copy(factory, fid, iid, output, choice)
    if kind != "library":
        undone, item = await _undo(factory, job)
        assert undone.completed_items == 1, item.error_message
        assert source.read_bytes() == before and not output.exists()
        await _check_copy(factory, fid, iid, source, choice)


async def test_stale_choice_is_never_adopted(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    source, fid, _, choice = await _legacy(factory, tmp_path, stale=True)
    job, item = await _run(factory, "mass", source, tmp_path / "trash")
    assert job.completed_items == 1, item.error_message
    async with factory() as session:
        decision = await session.get(LibraryFileVariant, choice.id)
        assert decision.placement == choice.placement
        assert decision.placement != placement(await session.get(LibraryFile, fid))


@pytest.mark.usefixtures("paired_conversion_setting")
@pytest.mark.parametrize("kind", ["convert", "mass", "paired"])
@pytest.mark.parametrize(
    "drift", ["backup", "output", "occupied", "referenced", "owner", "registration"]
)
async def test_rollback_rejects_changed_artifacts_or_ownership(
    identity_probe_db, tmp_path, kind, drift
):
    _, factory, _ = identity_probe_db
    source, fid, iid, _, _ = await registered_cb7(factory, tmp_path)
    if kind == "convert":
        async with factory.begin() as session:
            file = await session.get(LibraryFile, fid)
            file.file_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    job, item = await _run(factory, kind, source, tmp_path / "trash")
    assert job.completed_items == 1, item.error_message
    after = json.loads(item.after_state)
    output, backup = Path(after["path"]), Path(after["original_path"])
    if drift in {"backup", "output", "occupied"}:
        {"backup": backup, "output": output, "occupied": source}[drift].write_bytes(b"external")
    else:
        async with factory.begin() as session:
            file = await session.get(LibraryFile, fid)
            if drift == "referenced":
                file.storage_mode = LibraryFileStorageMode.REFERENCED
            elif drift == "owner":
                file.issue_id = None
            else:
                file.file_hash = "0" * 64

    def contents():
        return [p.read_bytes() if p.exists() else None for p in (source, output, backup)]

    before = contents()
    undone, item = await _undo(factory, job)
    assert undone.failed_items == 1 and item.error_message
    if drift in {"owner", "referenced", "registration"}:
        assert "Rollback blocked" in item.error_message
    assert contents() == before
    async with factory() as session:
        file = await session.get(LibraryFile, fid)
        assert file.file_path == str(output)
        assert file.issue_id == (None if drift == "owner" else iid)


@pytest.mark.parametrize("same_path", [True, False])
async def test_failed_registration_restores_both_copies(
    identity_probe_db, tmp_path, monkeypatch, same_path
):
    from pullbox.utilities.executors import rollback_registration

    _, factory, _ = identity_probe_db
    source, fid, _, _ = await _legacy(factory, tmp_path)
    job, item = await _run(factory, "mass", source, tmp_path / "trash")
    if same_path:
        source = source.with_suffix(".cbz")
        job, item = await _run(factory, "mass", source, tmp_path / "other-trash", repack_cbz=True)
    assert job.completed_items == 1, item.error_message
    output = Path(json.loads(item.after_state)["path"])
    backup = Path(json.loads(item.after_state)["original_path"])
    files = (output.read_bytes(), backup.read_bytes())

    async def fail(*args, **kwargs):
        assert source.read_bytes() == files[1]
        raise RuntimeError("Injected registration failure")

    monkeypatch.setattr(rollback_registration, "_sync_converted_file_record", fail)
    undone, item = await _undo(factory, job)
    assert undone.failed_items == 1 and "Injected" in item.error_message
    assert (output.read_bytes(), backup.read_bytes()) == files
    assert source.exists() == same_path and not list(output.parent.glob(".pullbox-rollback-*"))
    async with factory() as session:
        assert (await session.get(LibraryFile, fid)).file_path == str(output)


@pytest.mark.parametrize("later", ["renamed", "new_check", "status"])
async def test_report_undo_never_restores_stale_ownership(identity_probe_db, tmp_path, later):
    _, factory, _ = identity_probe_db
    source, fid, iid, _ = await _legacy(factory, tmp_path)
    job, item = await _run(factory, "check", source, tmp_path / "trash")
    assert job.completed_items == 1, item.error_message
    async with factory.begin() as session:
        issue = await session.get(Issue, iid)
        file = await session.get(LibraryFile, fid)
        if later == "renamed":
            source = source.rename(source.with_name("New.cb7"))
            file.file_path = str(source)
        elif later == "new_check":
            issue.integrity_checked_at = "later"
        else:
            issue.status = IssueStatus.SKIPPED
    undone, item = await _undo(factory, job)
    async with factory() as session:
        issue = await session.get(Issue, iid)
        file = await session.get(LibraryFile, fid)
        assert file.file_path == str(source) and file.file_hash
        if later == "status":
            assert issue.status == IssueStatus.SKIPPED and issue.integrity_checked_at is None
        else:
            assert undone.failed_items == 1 and issue.integrity_checked_at


@pytest.mark.parametrize("drift", ["none", "backup", "status", "occupied", "uncatalogued"])
async def test_quarantine_rollback_preserves_metadata_and_checks_ownership(
    identity_probe_db, tmp_path, drift
):
    _, factory, _ = identity_probe_db
    source, fid, iid, choice = await _legacy(factory, tmp_path)
    source.write_bytes(b"")
    async with factory.begin() as session:
        file = await session.get(LibraryFile, fid)
        file.page_count = 17
        file.file_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        decision = await session.get(LibraryFileVariant, choice.id)
        decision.placement = placement(file)
        if drift != "uncatalogued":
            await _choose_cover(session, file)
            choice = await session.get(LibraryFileVariant, choice.id)
    job, item = await _run(
        factory, "check", source, tmp_path / "trash", corrupt_action="quarantine"
    )
    if drift == "uncatalogued":
        assert job.failed_items == 1 and "cover" in item.error_message
        await _check_copy(factory, fid, iid, source, choice)
        return
    assert job.completed_items == 1 and not source.exists(), item.error_message
    backup = Path(json.loads(item.after_state)["trash_path"])
    if drift == "backup":
        backup.write_bytes(b"changed")
    if drift == "status":
        async with factory.begin() as session:
            (await session.get(Issue, iid)).status = IssueStatus.OWNED
    if drift == "occupied":
        source.write_bytes(b"new")
    undone, item = await _undo(factory, job)
    if drift != "none":
        assert undone.failed_items == 1 and backup.exists()
        assert (source.read_bytes() if source.exists() else None) == (
            b"new" if drift == "occupied" else None
        )
        return
    assert undone.completed_items == 1, item.error_message
    assert source.read_bytes() == b"" and not backup.exists()
    await _check_copy(factory, fid, iid, source, choice)
    async with factory() as session:
        file = await session.get(LibraryFile, fid)
        await session.refresh(file, attribute_names=["original_metadata"])
        assert file.naming_snapshot == {"original": source.name}
        assert file.original_metadata == {"ComicInfo.xml": "preserved"}
        assert file.page_count == 17
