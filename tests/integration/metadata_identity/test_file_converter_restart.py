"""Interrupted File Converter jobs must never replay published work or lose a backup."""

import json
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.utilities.executors.file_converter import FileConverterExecutor
from pullbox.utilities.executors.rollback_executor import RollbackExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from tests.integration.metadata_identity.test_file_converter_preflight import _registered
from tests.integration.metadata_identity.test_utility_checksum_continuity import _run
from tests.integration.metadata_identity.test_utility_rollback_protection import (
    _check_copy,
    _legacy,
    _undo,
)


class StopWorker(BaseException):
    pass


def queue(factory):
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.FILE_CONVERT, FileConverterExecutor)
    manager.register_executor(JobType.ROLLBACK, RollbackExecutor)
    return manager


async def _start(factory, trash, paths, **options):
    async with factory.begin() as db:
        return await queue(factory).create_job(
            db,
            JobType.FILE_CONVERT,
            "Convert",
            dict(
                scope="manual",
                file_paths=list(map(str, paths)),
                target_format="cbz",
                trash_folder=str(trash),
                **options,
            ),
        )


async def _item(db, job):
    return await db.scalar(select(UtilityJobItem).where(UtilityJobItem.job_id == job.id))


async def _resume(factory, job):
    manager = queue(factory)
    await manager.recover_and_dispatch()
    await manager.recover_and_dispatch()
    async with factory.begin() as db:
        saved = await db.get(UtilityJob, job.id)
        if saved.state == JobState.PAUSED:
            await manager.resume_job(db, job.id)
    await manager.dispatch_next()
    async with factory() as db:
        return await db.get(UtilityJob, job.id)


@pytest.mark.parametrize("scenario", ["plain", "sync", "cancel", "changed"])
async def test_startup_recovers_published_conversion_once(
    identity_probe_db, tmp_path, monkeypatch, scenario
):
    _, factory, _ = identity_probe_db
    source, fid, iid, choice = await _legacy(factory, tmp_path)
    original = source.read_bytes()
    job = await _start(factory, tmp_path / "trash", [source], sync_metadata=scenario == "sync")

    async def interrupt(*args, **kwargs):
        raise StopWorker

    with monkeypatch.context() as patch:
        patch.setattr(FileConverterExecutor, "apply_item_result", interrupt)
        with pytest.raises(StopWorker):
            await queue(factory).dispatch_next()
    out = source.with_suffix(".cbz")
    assert out.exists() and not source.exists()
    if scenario == "cancel":
        async with factory.begin() as db:
            await queue(factory).cancel_job(db, job.id)
    elif scenario == "changed":
        out.write_bytes(b"changed CBZ")
    monkeypatch.setattr(FileConverterExecutor, "process_item_async", interrupt)
    await queue(factory).recover_and_dispatch()
    await queue(factory).recover_and_dispatch()
    async with factory() as db:
        result = await db.get(UtilityJob, job.id)
        item = await _item(db, job)
        if scenario == "changed":
            assert result.state == JobState.FAILED and result.failed_items == 1
            assert "review" in item.error_message.lower() and out.read_bytes() == b"changed CBZ"
            return
        assert result.state == (JobState.CANCELLED if scenario == "cancel" else JobState.COMPLETED)
        assert result.completed_items == 1 and item.state == ItemState.COMPLETED
        saved = json.loads(item.after_state)
        assert saved["recovered"] and saved["metadata_embedded"] == (scenario == "sync")
    undo, step = await _undo(factory, job)
    assert undo.state == JobState.COMPLETED, step.error_message
    assert source.read_bytes() == original
    await _check_copy(factory, fid, iid, source, choice)


@pytest.mark.parametrize("change", ["none", "owner", "original", "held", "trash"])
async def test_commit_before_cleanup_removes_only_unchanged_artifacts(
    identity_probe_db, tmp_path, monkeypatch, change
):
    from pullbox.models import LibraryFile
    from pullbox.utilities.executors import rollback_files

    _, factory, _ = identity_probe_db
    path, fid, _ = await _registered(factory, tmp_path)
    parent, item = await _run(factory, "convert", path, tmp_path / "trash")
    backup = Path(json.loads(item.after_state)["original_path"])
    async with factory.begin() as db:
        undo = await queue(factory).queue_rollback_job(db, parent.id)

    async def interrupt(*args, **kwargs):
        raise StopWorker

    with monkeypatch.context() as patch:
        patch.setattr(rollback_files, "_remove_unchanged", lambda _: None)
        patch.setattr(RollbackExecutor, "after_item_commit", interrupt)
        with pytest.raises(StopWorker):
            await queue(factory).dispatch_next()
    (held,) = path.parent.glob(".pullbox-rollback-*")
    if change == "owner":
        async with factory.begin() as db:
            (await db.get(LibraryFile, fid)).issue_id = None
    elif change != "none":
        {"held": held, "trash": backup, "original": path}[change].write_bytes(b"later")
    files = [path, backup, held]
    saved = [p.read_bytes() for p in files]
    result = await _resume(factory, undo)
    assert result.state == JobState.COMPLETED
    if change == "none":
        assert not held.exists() and not backup.exists() and path.read_bytes() == saved[0]
    else:
        assert [p.read_bytes() for p in files] == saved and result.warning_count == 1


async def test_missing_file_conversion_journal_cannot_offer_rollback(identity_probe_db, tmp_path):
    from sqlalchemy import delete

    from pullbox.models.library_conversion import LibraryConversion
    from pullbox.utilities.file_convert_receipts import recoverable

    _, factory, _ = identity_probe_db
    path, _, _ = await _registered(factory, tmp_path)
    parent, _ = await _run(factory, "convert", path, tmp_path / "trash")
    async with factory.begin() as db:
        assert await recoverable(db, [parent.id]) == {parent.id}
        await db.execute(delete(LibraryConversion))
        assert not await recoverable(db, [parent.id])
        with pytest.raises(ValueError, match="File Converter"):
            await queue(factory).queue_rollback_job(db, parent.id)


async def test_partial_conversion_rollback_retries_only_outstanding_copy(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    src, _, _ = await _registered(factory, tmp_path)
    other = src.with_name("Other.cb7")
    other.write_bytes(src.read_bytes())
    parent = await _start(factory, tmp_path / "trash", [src, other])
    await queue(factory).dispatch_next()
    assert not src.exists() and not other.exists()
    src.write_bytes(b"new occupant")
    failed, _ = await _undo(factory, parent)
    assert failed.completed_items == 1 and failed.state == JobState.FAILED
    assert src.read_bytes() == b"new occupant" and other.exists()
    other.write_bytes(b"later edit")
    src.unlink()
    done, item = await _undo(factory, parent)
    assert done.total_items == 1 and done.state == JobState.COMPLETED, item.error_message
    assert src.exists() and other.read_bytes() == b"later edit"
    async with factory() as db:
        assert (await db.get(UtilityJob, parent.id)).state == JobState.ROLLED_BACK


@pytest.mark.parametrize("damage", ["none", "source", "child"])
async def test_rollback_restart_after_last_commit(identity_probe_db, tmp_path, monkeypatch, damage):
    _, factory, _ = identity_probe_db
    path, _, _ = await _registered(factory, tmp_path)
    parent, item = await _run(factory, "convert", path, tmp_path / "trash")
    async with factory.begin() as db:
        undo = await queue(factory).queue_rollback_job(db, parent.id)

    async def interrupt(*args, **kwargs):
        raise StopWorker

    with monkeypatch.context() as patch:
        patch.setattr(RollbackExecutor, "after_item_commit", interrupt)
        with pytest.raises(StopWorker):
            await queue(factory).dispatch_next()
    assert path.exists()
    async with factory.begin() as db:
        if damage == "source":
            (await db.get(UtilityJobItem, item.id)).after_state = "{}"
        if damage == "child":
            (await _item(db, undo)).before_state = "{}"
    done = await _resume(factory, undo)
    async with factory() as db:
        state = (await db.get(UtilityJob, parent.id)).state
        if damage == "none":
            assert done.state == JobState.COMPLETED and state == JobState.ROLLED_BACK
            assert (await db.get(UtilityJobItem, item.id)).state == ItemState.ROLLED_BACK
        else:
            assert done.state == JobState.FAILED and state == JobState.COMPLETED


@pytest.mark.parametrize(
    "point", ["held", "published", "same_path", "replaced", "backup", "cancel"]
)
async def test_crash_during_file_moves_keeps_verified_copies(
    identity_probe_db, tmp_path, monkeypatch, point
):
    from pullbox.utilities.executors import rollback_registration
    from pullbox.utilities.executors.rollback_files import _moved

    _, factory, _ = identity_probe_db
    src, fid, iid, choice = await _legacy(factory, tmp_path)
    parent, item = await _run(factory, "convert", src, tmp_path / "trash")
    out = src.with_suffix(".cbz")
    if point == "same_path":
        src = out
        parent, item = await _run(factory, "convert", src, tmp_path / "trash2")
    backup = Path(json.loads(item.after_state)["original_path"])
    before, converted = backup.read_bytes(), out.read_bytes()
    async with factory.begin() as db:
        undo = await queue(factory).queue_rollback_job(db, parent.id)

    def interrupt(restore, staged, session, *, held_path=None):
        # Simulate a dead process, without transaction compensation or cleanup hooks.
        _moved(restore.output, held_path or out.with_name(".pullbox-rollback-lost"))
        if point != "held":
            _moved(staged, restore.original)
        raise StopWorker

    with monkeypatch.context() as patch:
        patch.setattr(rollback_registration, "publish_restore", interrupt)
        patch.setattr(rollback_registration, "_remove_unchanged", lambda _: None)
        with pytest.raises(StopWorker):
            await queue(factory).dispatch_next()
    (held,) = out.parent.glob(".pullbox-rollback-*")
    assert held.read_bytes() == converted and backup.read_bytes() == before
    if point == "replaced":
        copy = src.with_name("replacement")
        copy.write_bytes(before)
        copy.replace(src)
    if point == "backup":
        backup.write_bytes(b"later edit")
    if point == "cancel":
        async with factory.begin() as db:
            await queue(factory).cancel_job(db, undo.id)
    await queue(factory).recover_and_dispatch()
    if point in {"replaced", "backup"}:
        assert held.read_bytes() == converted and src.read_bytes() == before
        assert backup.read_bytes() == (b"later edit" if point == "backup" else before)
        async with factory() as db:
            step = await _item(db, undo)
            assert step.state == ItemState.FAILED and "review" in step.error_message.lower()
            assert (await db.get(UtilityJob, parent.id)).state == JobState.COMPLETED
        return
    assert out.read_bytes() == converted and backup.read_bytes() == before
    assert not held.exists() and not list(src.parent.glob(".pullbox-restore-*"))
    await _check_copy(factory, fid, iid, out, choice)
    if point == "cancel":
        async with factory() as db:
            assert (await db.get(UtilityJob, undo.id)).state == JobState.CANCELLED
        return
    finished = await _resume(factory, undo)
    assert finished.state == JobState.COMPLETED, finished.error_message
    assert src.read_bytes() == before and not backup.exists()
    assert not out.exists() or src == out
    await _check_copy(factory, fid, iid, src, choice)
