"""Mass Convert review records, size approvals and crash recovery."""

import hashlib
import json
from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile
from pullbox.models.config import SystemConfig
from pullbox.models.library import FileFormat
from pullbox.services import library_convert_service
from pullbox.services.archive_metadata_binding import (
    inspect_archive_metadata_target,
    read_archive_metadata_binding,
)
from pullbox.services.metadata_sync_exemption import KEY, _receipt, revoke
from pullbox.ui.metadata_job_details import metadata_exceptions
from pullbox.utilities.base_executor import ItemResult
from pullbox.utilities.executors.mass_convert_pipeline import MassConvertPipelineExecutor
from pullbox.utilities.executors.rollback_executor import RollbackExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from tests.integration.metadata_identity.test_mass_paired_conversion import execute, prepare_mass

LIMIT = 1048576


async def oversized(factory, tmp_path, scope):
    prepared = await prepare_mass(factory, tmp_path, FileFormat.CBZ)
    source, fid = prepared[4:6]
    with ZipFile(source, "a") as archive:
        archive.writestr("large.jpg", b"p" * (LIMIT + 1))
    async with factory.begin() as session:
        session.add(SystemConfig(key="archive_size_limit_mb", value="1", value_type="int"))
        file = await session.get(LibraryFile, fid)
        file.file_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        file.file_size = source.stat().st_size
        file.file_modified_at = datetime.fromtimestamp(source.stat().st_mtime, UTC)
        await session.flush()
        if scope:
            target = await inspect_archive_metadata_target(
                await read_archive_metadata_binding(session, fid)
            )
            proof = _receipt(
                target,
                file.file_hash,
                LIMIT if scope != "stale" else LIMIT + 1,
                shared=scope == "shared",
            )
            file.naming_snapshot = {**(file.naming_snapshot or {}), KEY: proof}
    return prepared


def queue(factory):
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.MASS_CONVERT_PIPELINE, MassConvertPipelineExecutor)
    manager.register_executor(JobType.ROLLBACK, RollbackExecutor)
    return manager


@pytest.mark.parametrize("scope", ["sync", "shared", "revoked"])
async def test_mass_size_follows_verified_repack_and_rollback(identity_probe_db, tmp_path, scope):
    _, factory, _ = identity_probe_db
    _, config, _, _, path, fid, old_id, _ = await oversized(factory, tmp_path, scope)
    original = path.read_bytes()
    manager = queue(factory)
    async with factory.begin() as session:
        await session.delete(await session.get(UtilityJob, old_id))
        job = await manager.create_job(session, JobType.MASS_CONVERT_PIPELINE, "Repack", config)
    await manager.dispatch_next()
    async with factory.begin() as session:
        saved = await session.get(UtilityJob, job.id)
        item = await session.scalar(select(UtilityJobItem).where(UtilityJobItem.job_id == job.id))
        assert saved.completed_items == 1, item.error_message or item.warning_message
        assert json.loads(item.after_state)["size_exemption_used"] is True
        assert path.read_bytes() != original
        file = await session.get(LibraryFile, fid)
        target = await inspect_archive_metadata_target(
            await read_archive_metadata_binding(session, fid)
        )
        assert file.naming_snapshot[KEY] == _receipt(
            target, file.file_hash, LIMIT, shared=scope == "shared"
        )
        if scope == "revoked":
            await revoke(session, file.issue_id, fid)
        await manager.queue_rollback_job(session, job.id)
    await manager.dispatch_next()
    assert path.read_bytes() == original
    async with factory() as session:
        file = await session.get(LibraryFile, fid)
        if scope == "revoked":
            assert KEY not in file.naming_snapshot
        else:
            target = await inspect_archive_metadata_target(
                await read_archive_metadata_binding(session, fid)
            )
            assert file.naming_snapshot[KEY] == _receipt(
                target, file.file_hash, LIMIT, shared=scope == "shared"
            )


@pytest.mark.parametrize("scope", [None, "stale"])
async def test_size_review_leaves_unapproved_copy_untouched(identity_probe_db, tmp_path, scope):
    _, factory, _ = identity_probe_db
    executor, config, context, item, source, *_ = await oversized(factory, tmp_path, scope)
    original = source.read_bytes()
    result = await execute(executor, config, context, item)
    assert result.result is ItemResult.SKIPPED, result.error_message
    assert result.after_state["outcome"] == "size_review"
    assert "1 MiB" in result.warning_message
    assert source.read_bytes() == original


async def test_mass_publish_rechecks_exemption(identity_probe_db, tmp_path, monkeypatch):
    _, factory, _ = identity_probe_db
    executor, config, context, item, source, fid, *_ = await oversized(factory, tmp_path, "sync")
    original = source.read_bytes()
    publish = library_convert_service.publish_conversion
    calls = []

    async def revoked(session, operation_id):
        async with factory.begin() as other:
            file = await other.get(LibraryFile, fid)
            await revoke(other, file.issue_id, fid)
        calls.append(operation_id)
        await publish(session, operation_id)

    monkeypatch.setattr(library_convert_service, "publish_conversion", revoked)
    result = await execute(executor, config, context, item)
    assert calls, result.error_message
    assert result.result is ItemResult.FAILED and "approval" in result.error_message
    assert source.read_bytes() == original


async def test_mass_queue_and_history_route_to_issue_without_log_dependency(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    _, config, _, _, source, fid, old_id, _ = await prepare_mass(factory, tmp_path)
    manager = queue(factory)
    async with factory.begin() as session:
        await session.delete(await session.get(UtilityJob, old_id))
        file = await session.get(LibraryFile, fid)
        issue = await session.get(Issue, file.issue_id)
        issue.description = "Another description"
        job = await manager.create_job(session, JobType.MASS_CONVERT_PIPELINE, "Review", config)
    await manager.dispatch_next()
    async with factory() as session:
        saved = await session.get(UtilityJob, job.id)
        assert saved.skipped_items == 1 and not saved.failed_items
        details = await metadata_exceptions(session, saved)
        assert details and len(details["rows"]) == 1
        row = details["rows"][0]
        assert row["issue_id"] == issue.id and row["fields"] == ["Summary"]
        assert source.name in row["message"] and str(tmp_path) not in row["message"]


async def test_restart_settles_final_receipt_alongside_prior_reviews(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    executor, config, context, item, _, _, jid, _ = await prepare_mass(factory, tmp_path)
    result = await execute(executor, config, context, item)
    assert result.result is ItemResult.COMPLETED
    async with factory.begin() as session:
        job = await session.get(UtilityJob, jid)
        job.total_items = 2
        job.skipped_items = 1
        session.add(
            UtilityJobItem(
                id=uuid4().hex,
                job_id=jid,
                item_index=1,
                operation="pipeline",
                state=ItemState.SKIPPED,
                warning_message="Needs review",
            )
        )
    await queue(factory).recover_and_dispatch()
    async with factory() as session:
        job = await session.get(UtilityJob, jid)
        assert job.state == JobState.COMPLETED
        assert (job.completed_items, job.skipped_items) == (1, 1)
        assert json.loads((await session.get(UtilityJobItem, item["id"])).after_state)["recovered"]


async def test_restart_holds_changed_output_instead_of_replaying(identity_probe_db, tmp_path):
    from pathlib import Path

    _, factory, _ = identity_probe_db
    executor, config, context, item, source, _, jid, _ = await prepare_mass(factory, tmp_path)
    original = source.read_bytes()
    result = await execute(executor, config, context, item)
    assert result.result is ItemResult.COMPLETED
    output = Path(result.after_state["path"])
    backup = Path(result.after_state["original_path"])
    output.write_bytes(b"changed after conversion")
    manager = queue(factory)
    await manager.recover_and_dispatch()
    await manager.recover_and_dispatch()
    async with factory() as session:
        job = await session.get(UtilityJob, jid)
        assert job.state == JobState.FAILED and job.failed_items == 1
        detail = await metadata_exceptions(session, job)
        assert detail and "recovery" in detail["rows"][0]["message"].lower()
        assert detail["rows"][0]["issue_id"]
    assert output.read_bytes() == b"changed after conversion"
    assert backup.read_bytes() == original
    assert not source.exists()


async def test_oversized_cb7_is_review_not_corruption(identity_probe_db, tmp_path):
    from py7zr import SevenZipFile

    _, factory, _ = identity_probe_db
    executor, config, context, item, source, fid, *_ = await prepare_mass(factory, tmp_path)
    with SevenZipFile(source, "a") as archive:
        archive.writestr(b"p" * (LIMIT + 1), "large.jpg")
    original = source.read_bytes()
    async with factory.begin() as session:
        file = await session.get(LibraryFile, fid)
        file.file_size = source.stat().st_size
        file.file_modified_at = datetime.fromtimestamp(source.stat().st_mtime, UTC)
        file.file_hash = hashlib.sha256(original).hexdigest()
        session.add(SystemConfig(key="archive_size_limit_mb", value="1", value_type="int"))
    result = await execute(executor, config, context, item)
    assert result.result is ItemResult.SKIPPED, result.error_message
    assert result.after_state["outcome"] == "size_review"
    assert "1 MiB" in result.warning_message
    assert source.read_bytes() == original and not source.with_suffix(".cbz").exists()
