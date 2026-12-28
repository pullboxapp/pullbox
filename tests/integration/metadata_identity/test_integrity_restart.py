"""Recovery is tied to the committed Integrity Check and the original copy."""

import hashlib
import json
import os
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile
from pullbox.utilities.executors.integrity_checker import IntegrityCheckerExecutor
from pullbox.utilities.executors.rollback_executor import RollbackExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from tests.integration.metadata_identity.test_integrity_quarantine import BROKEN, _damage
from tests.integration.metadata_identity.test_library_disposal import library as library
from tests.integration.metadata_identity.test_utility_checksum_continuity import _book, _run
from tests.integration.metadata_identity.test_utility_rollback_protection import _undo
from tests.unit.test_library_delete_service import _seed_series_issue_file


def _queue(factory):
    queue = JobQueueManager(factory)
    queue.register_executor(JobType.INTEGRITY_CHECK, IntegrityCheckerExecutor)
    queue.register_executor(JobType.ROLLBACK, RollbackExecutor)
    return queue


class _Stop(BaseException):
    pass


async def _interrupt(factory, monkeypatch, *, undo=False, committed=False):
    executor = RollbackExecutor if undo else IntegrityCheckerExecutor
    hook = "after_item_commit" if committed else "apply_item_result"
    original = getattr(executor, hook)

    async def interrupt(*args, **kwargs):
        await original(*args, **kwargs)
        raise _Stop

    with monkeypatch.context() as patch:
        patch.setattr(executor, hook, interrupt)
        with pytest.raises(_Stop):
            await _queue(factory).dispatch_next()


async def _restart(factory, job_id):
    queue = _queue(factory)
    async with factory.begin() as db:
        assert await queue.recover_interrupted_jobs(db) == 1
        assert await queue.recover_interrupted_jobs(db) == 0
        assert (await db.get(UtilityJob, job_id)).state == JobState.PAUSED
        await queue.resume_job(db, job_id)
    await queue.dispatch_next()
    async with factory() as db:
        return await db.get(UtilityJob, job_id)


async def _scan(factory, path, trash, **options):
    async with factory.begin() as db:
        return await _queue(factory).create_job(
            db,
            JobType.INTEGRITY_CHECK,
            "check",
            dict(scope="manual", file_paths=[str(path)], trash_folder=str(trash), **options),
        )


async def _report(library):
    factory, _, _, _, file, path, trash = library
    _book(path, ["white"])
    async with factory.begin() as db:
        original = await db.get(LibraryFile, file.id)
        original.file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    return await _run(factory, "check", path, trash)


@pytest.mark.parametrize("changed", ["bytes", "details", "status"])
async def test_report_undo_rejects_replaced_file_or_revised_report(library, changed):
    factory, _, _, issue, _, path, _ = library
    parent, item = await _report(library)
    assert parent.completed_items == 1, item.error_message
    async with factory.begin() as db:
        row = await db.get(Issue, issue.id)
        if changed == "bytes":
            stat = path.stat()
            path.write_bytes(b"x" * stat.st_size)
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        elif changed == "details":
            row.integrity_details = '{"reviewed":true}'
        else:
            row.integrity_status = "warning"
        report = (row.integrity_status, row.integrity_details, row.integrity_checked_at)
    child, _ = await _undo(factory, parent)
    assert child.state == JobState.FAILED
    async with factory() as db:
        row = await db.get(Issue, issue.id)
        assert (row.integrity_status, row.integrity_details, row.integrity_checked_at) == report
        assert (await db.get(UtilityJobItem, item.id)).state == ItemState.COMPLETED


@pytest.mark.parametrize("committed", [False, True])
async def test_quarantine_and_restore_restart_once(library, monkeypatch, committed):
    factory, _, _, issue, file, path, trash = library
    await _damage(library)
    calls = []
    monkeypatch.setattr(
        "pullbox.utilities.executors.integrity_checker._schedule_replacement_search",
        lambda **kwargs: calls.append(kwargs["issue_id"]),
    )
    parent = await _scan(factory, path, trash, corrupt_action="quarantine", requeue_search=True)
    await _interrupt(factory, monkeypatch, committed=committed)
    assert path.exists() != committed
    assert (await _restart(factory, parent.id)).completed_items == 1
    assert calls == [issue.id]
    async with factory.begin() as db:
        item = await db.scalar(select(UtilityJobItem).where(UtilityJobItem.job_id == parent.id))
        backup = Path(json.loads(item.after_state)["trash_path"])
        undo = await _queue(factory).queue_rollback_job(db, parent.id)
    assert backup.read_bytes() == BROKEN and not path.exists()
    await _interrupt(factory, monkeypatch, undo=True, committed=committed)
    assert path.exists() == committed and backup.exists() != committed
    done = await _restart(factory, undo.id)
    assert done.state == JobState.COMPLETED and done.completed_items == 1, done.error_message
    assert calls == [issue.id] and path.read_bytes() == BROKEN and not backup.exists()
    async with factory() as db:
        assert (await db.get(UtilityJobItem, item.id)).state == ItemState.ROLLED_BACK
        assert (await db.get(UtilityJob, parent.id)).state == JobState.ROLLED_BACK
        assert (await db.get(LibraryFile, file.id)).issue_id == issue.id


async def test_resumed_scan_cannot_overwrite_newer_check(library, monkeypatch):
    factory, _, _, issue, _, path, trash = library
    await _damage(library)
    parent = await _scan(factory, path, trash, corrupt_action="quarantine")
    await _interrupt(factory, monkeypatch)
    async with factory.begin() as db:
        (await db.get(Issue, issue.id)).integrity_checked_at = "later"
    job = await _restart(factory, parent.id)
    assert job.state == JobState.FAILED and path.read_bytes() == BROKEN
    async with factory() as db:
        assert (await db.get(Issue, issue.id)).integrity_checked_at == "later"


@pytest.mark.parametrize("damage", ["child", "receipt", "parent"])
async def test_restart_checks_committed_undo_proof(library, monkeypatch, damage):
    factory, _, _, _, _, path, _ = library
    parent, item = await _report(library)
    data = path.read_bytes()
    async with factory.begin() as db:
        child = await _queue(factory).queue_rollback_job(db, parent.id)
    await _interrupt(factory, monkeypatch, undo=True, committed=True)
    async with factory.begin() as db:
        row = await db.get(UtilityJobItem, item.id)
        if damage == "child":
            saved = await db.scalar(select(UtilityJobItem).where(UtilityJobItem.job_id == child.id))
            saved.before_state = "{}"
        elif damage == "receipt":
            row.after_state = "{}"
        else:
            row.state = ItemState.COMPLETED
    job = await _restart(factory, child.id)
    assert job.state == JobState.FAILED and path.read_bytes() == data
    async with factory() as db:
        assert (await db.get(UtilityJob, parent.id)).state == JobState.COMPLETED


async def test_untracked_scan_offers_no_rollback(library):
    factory, _, _, _, _, path, trash = library
    other = path.with_name("Untracked.cbz")
    _book(other, ["white"])
    job, _ = await _run(factory, "check", other, trash)
    assert job.completed_items == 1
    async with factory.begin() as db:
        with pytest.raises(ValueError, match="Integrity Check"):
            await _queue(factory).queue_rollback_job(db, job.id)


async def test_partial_undo_retries_only_outstanding_quarantines(library):
    factory, root, _, _, _, path, trash = library
    await _damage(library)
    other = path.with_name("Other.cbz")
    other.write_bytes(BROKEN)
    async with factory.begin() as db:
        await _seed_series_issue_file(db, root, other)
        parent = await _queue(factory).create_job(
            db,
            JobType.INTEGRITY_CHECK,
            "check",
            dict(scope="library", trash_folder=str(trash), corrupt_action="quarantine"),
        )
    await _queue(factory).dispatch_next()
    assert not other.exists() and not path.exists()
    path.write_bytes(b"reacquired")
    first, _ = await _undo(factory, parent)
    assert first.state == JobState.FAILED and first.completed_items == 1
    assert path.read_bytes() == b"reacquired" and other.read_bytes() == BROKEN
    path.unlink()
    second, item = await _undo(factory, parent)
    assert second.state == JobState.COMPLETED, item.error_message
    assert second.total_items == 1 and path.read_bytes() == other.read_bytes() == BROKEN
    async with factory() as db:
        assert (await db.get(UtilityJob, parent.id)).state == JobState.ROLLED_BACK


@pytest.mark.parametrize("change", ["none", "identical_copy", "edited", "different_owner"])
async def test_restart_after_publication_before_database_commit(library, monkeypatch, change):
    from pullbox.utilities.executors import integrity_recovery
    from pullbox.utilities.executors.rollback_files import _moved

    factory, _, _, issue, file, path, trash = library
    await _damage(library)
    parent, item = await _run(factory, "check", path, trash, corrupt_action="quarantine")
    backup = Path(json.loads(item.after_state)["trash_path"])
    async with factory.begin() as db:
        child = await _queue(factory).queue_rollback_job(db, parent.id)

    def interrupted(restore, staged, session):
        # A dead worker cannot run the transaction's normal file compensation callback.
        _moved(staged, restore.original)
        raise _Stop

    with monkeypatch.context() as patch:
        patch.setattr(integrity_recovery, "publish_restore", interrupted)
        with pytest.raises(_Stop):
            await _queue(factory).dispatch_next()
    assert path.read_bytes() == BROKEN
    async with factory.begin() as db:
        assert await db.get(LibraryFile, file.id) is None
        if change == "different_owner":
            (await db.get(Issue, issue.id)).manual_skip = True
    if change == "identical_copy":
        replacement = path.with_name("new.cbz")
        replacement.write_bytes(BROKEN)
        replacement.replace(path)
    elif change == "edited":
        path.write_bytes(b"replacement")
    done = await _restart(factory, child.id)
    assert path.read_bytes() == (b"replacement" if change == "edited" else BROKEN)
    async with factory() as db:
        if change == "none":
            assert done.state == JobState.COMPLETED, done.error_message
            assert (await db.get(LibraryFile, file.id)).issue_id == issue.id
            assert not backup.exists()
        else:
            assert done.state == JobState.FAILED
            assert await db.get(LibraryFile, file.id) is None
            assert backup.read_bytes() == BROKEN
            assert (await db.get(UtilityJob, parent.id)).state == JobState.COMPLETED


@pytest.mark.parametrize("replaced", [False, True])
async def test_restart_before_publication_only_uses_verified_stage(library, monkeypatch, replaced):
    from pullbox.utilities.executors import integrity_recovery

    factory, _, _, _, file, path, trash = library
    await _damage(library)
    parent, item = await _run(factory, "check", path, trash, corrupt_action="quarantine")
    backup = Path(json.loads(item.after_state)["trash_path"])
    async with factory.begin() as db:
        child = await _queue(factory).queue_rollback_job(db, parent.id)

    def interrupt(*args):
        raise _Stop

    with monkeypatch.context() as patch:
        patch.setattr(integrity_recovery, "publish_restore", interrupt)
        patch.setattr(integrity_recovery, "_remove_unchanged", lambda _: None)
        with pytest.raises(_Stop):
            await _queue(factory).dispatch_next()
    (stage,) = path.parent.glob(".pullbox-restore-*")
    assert stage.read_bytes() == backup.read_bytes() == BROKEN and not path.exists()
    inode = stage.stat().st_ino
    if replaced:
        stage.write_bytes(b"unrelated")
    done = await _restart(factory, child.id)
    async with factory() as db:
        if replaced:
            assert done.state == JobState.FAILED and stage.read_bytes() == b"unrelated"
            assert not path.exists() and backup.read_bytes() == BROKEN
            assert not await db.get(LibraryFile, file.id)
        else:
            assert done.state == JobState.COMPLETED and not stage.exists()
            assert path.stat().st_ino == inode and path.read_bytes() == BROKEN
            assert not backup.exists() and await db.get(LibraryFile, file.id)
