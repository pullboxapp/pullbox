"""Library permission changes must be reversible only on the reviewed object."""

from __future__ import annotations

import os
import stat
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from sqlalchemy import select

from pullbox.models.library import FileFormat, LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.utilities.executors.library_permissions import LibraryPermissionsExecutor
from pullbox.utilities.executors.rollback_executor import RollbackExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.job_queue_items import build_generated_job_items
from pullbox.utilities.models import JobState, JobType, UtilityJob, UtilityJobItem
from pullbox.utilities.permission_plan import approved_changes
from pullbox.utilities.preview_builders import build_library_permissions_preview
from pullbox.utilities.schemas import LibraryPermissionsPreviewRequest

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.asyncio


class PowerLoss(BaseException):
    """Simulate an abrupt stop without running normal error handlers."""


def manager(factory: async_sessionmaker[AsyncSession]) -> JobQueueManager:
    queue = JobQueueManager(factory)
    queue.register_executor(JobType.LIBRARY_PERMISSIONS, LibraryPermissionsExecutor)
    queue.register_executor(JobType.ROLLBACK, RollbackExecutor)
    return queue


def mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


async def submit(
    factory: async_sessionmaker[AsyncSession],
    *paths: Path,
    dry: bool = False,
    folders: bool = False,
    original_mode: int = 0o600,
) -> str:
    async with factory.begin() as db:
        root = LibraryRoot(
            name="Library", path=str(paths[0].parent.parent if folders else paths[0].parent)
        )
        db.add(root)
        await db.flush()
        for p in paths:
            p.write_bytes(b"published comic")
            p.chmod(original_mode)
            db.add(
                LibraryFile(
                    file_path=str(p),
                    file_name=p.name,
                    library_root_id=root.id,
                    file_size=p.stat().st_size,
                    file_format=FileFormat.CBZ,
                    file_modified_at=datetime.now(UTC),
                )
            )
        await db.flush()
        preview = await build_library_permissions_preview(
            LibraryPermissionsPreviewRequest(include_folders=folders), session=db
        )
        config = dict(
            scope="library",
            run_mode="dry_run" if dry else "apply",
            include_folders=folders,
            confirm_apply=not dry,
            preview_token=preview.preview_token,
        )
        job = await manager(factory).create_job(
            db, JobType.LIBRARY_PERMISSIONS, "Permissions", config
        )
        if not dry:
            items = await approved_changes(db, config)
            db.add_all(build_generated_job_items(job_id=job.id, items_data=items))
            job.total_items = len(items)
        return job.id


async def undo(factory: async_sessionmaker[AsyncSession], key: str) -> str:
    async with factory.begin() as db:
        return (await manager(factory).queue_rollback_job(db, key)).id


async def state(factory: async_sessionmaker[AsyncSession], key: str) -> str:
    async with factory() as db:
        job = await db.get(UtilityJob, key)
        assert job
        return job.state


@pytest.mark.parametrize(
    "change",
    ["replace", "edit", "mode", "link", "missing", "reference", "disable", "symlink", "legacy"],
)
async def test_rollback_never_touches_changed_objects(
    tmp_path: Path, session_factory: async_sessionmaker[AsyncSession], change: str
) -> None:
    p = tmp_path / "owned.cbz"
    safe = tmp_path / "safe.cbz"
    key = await submit(session_factory, p, safe)
    q = manager(session_factory)
    await q.dispatch_next()
    assert mode(p) == mode(safe) == 0o644
    child = await undo(session_factory, key)
    if change == "replace":
        new = tmp_path / "replacement"
        new.write_bytes(b"replacement")
        new.chmod(0o644)
        new.replace(p)
    elif change == "edit":
        p.write_bytes(b"edited")
    elif change == "mode":
        p.chmod(0o640)
    elif change == "link":
        os.link(p, tmp_path / "new-link")
    elif change == "missing":
        p.unlink()
    elif change == "symlink":
        p.rename(tmp_path / "other")
        p.symlink_to(tmp_path / "other")
    else:
        async with session_factory.begin() as db:
            file = await db.scalar(select(LibraryFile).where(LibraryFile.file_path == str(p)))
            assert file
            if change == "reference":
                file.storage_mode = LibraryFileStorageMode.REFERENCED
            elif change == "disable":
                root = await db.get(LibraryRoot, file.library_root_id)
                assert root
                root.allow_managed_writes = False
            else:
                row = await db.scalar(
                    select(UtilityJobItem).where(
                        UtilityJobItem.job_id == key, UtilityJobItem.file_path == str(p)
                    )
                )
                assert row
                row.after_state = '{"resulting_mode":"644"}'
    await q.dispatch_next()
    assert await state(session_factory, child) == JobState.FAILED
    assert await state(session_factory, key) == JobState.COMPLETED
    if change != "missing":
        assert stat.S_IMODE(p.stat().st_mode) == (0o640 if change == "mode" else 0o644)
    if change not in {"disable", "legacy"}:
        assert mode(safe) == 0o600


async def test_dry_run_has_no_rollback(
    tmp_path: Path, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    p = tmp_path / "issue.cbz"
    key = await submit(session_factory, p, dry=True)
    await manager(session_factory).dispatch_next()
    with pytest.raises(ValueError, match="permission"):
        await undo(session_factory, key)
    assert mode(p) == 0o600


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("hook", ["apply_item_result", "after_item_commit"])
async def test_restart_does_not_repeat_or_lose_a_change(
    tmp_path: Path, session_factory: async_sessionmaker[AsyncSession], reverse: bool, hook: str
) -> None:
    p = tmp_path / "issue.cbz"
    key = await submit(session_factory, p)
    q = manager(session_factory)
    if reverse:
        await q.dispatch_next()
        child = await undo(session_factory, key)
    with (
        patch.object(
            RollbackExecutor if reverse else LibraryPermissionsExecutor, hook, side_effect=PowerLoss
        ),
        pytest.raises(PowerLoss),
    ):
        await q.dispatch_next()
    assert mode(p) == (0o600 if reverse else 0o644)
    resumed = manager(session_factory)
    async with session_factory.begin() as db:
        assert await resumed.recover_interrupted_jobs(db) == 1
        await resumed.resume_job(db, child if reverse else key)
    with patch("os.fchmod", side_effect=AssertionError("replayed chmod")):
        await resumed.dispatch_next()
    if not reverse:
        child = await undo(session_factory, key)
        await resumed.dispatch_next()
    assert await state(session_factory, child) == JobState.COMPLETED
    assert await state(session_factory, key) == JobState.ROLLED_BACK
    assert mode(p) == 0o600
    async with session_factory() as db:
        result = await db.get(UtilityJob, child)
        assert result and result.completed_items == 1 and not result.skipped_items


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("stop", ["before", "after", "replaced", "cancel"])
async def test_restart_at_filesystem_boundary(
    tmp_path: Path, session_factory: async_sessionmaker[AsyncSession], reverse: bool, stop: str
) -> None:
    p = tmp_path / "issue.cbz"
    key = await submit(session_factory, p)
    q = manager(session_factory)
    if reverse:
        await q.dispatch_next()
    current = await undo(session_factory, key) if reverse else key
    original = os.fchmod

    def crash(fd: int, mode: int) -> None:
        if stop != "before":
            original(fd, mode)
        raise PowerLoss

    with patch("os.fchmod", side_effect=crash), pytest.raises(PowerLoss):
        await q.dispatch_next()
    if stop == "replaced":
        changed = tmp_path / "changed"
        changed.write_bytes(p.read_bytes())
        changed.chmod(mode(p))
        changed.replace(p)
    if stop == "cancel":
        async with session_factory.begin() as db:
            await q.cancel_job(db, current)
    resumed = manager(session_factory)
    with patch("os.fchmod", side_effect=AssertionError("startup chmod")):
        async with session_factory.begin() as db:
            assert await resumed.recover_interrupted_jobs(db) == 1
            assert await resumed.recover_interrupted_jobs(db) == 0
            if stop != "cancel":
                await resumed.resume_job(db, current)
    if stop == "cancel":
        assert await state(session_factory, current) == JobState.CANCELLED
    else:
        with patch("os.fchmod", wraps=original) as call:
            await resumed.dispatch_next()
            assert call.call_count == int(stop == "before")
    if stop == "replaced":
        assert await state(session_factory, current) == JobState.FAILED
        if reverse:
            assert await state(session_factory, key) == JobState.COMPLETED
        return
    assert mode(p) == (0o600 if reverse else 0o644)
    if not reverse:
        child = await undo(session_factory, key)
        await resumed.dispatch_next()
        assert await state(session_factory, child) == JobState.COMPLETED
        assert mode(p) == 0o600
    if stop != "cancel" or not reverse:
        assert await state(session_factory, key) == JobState.ROLLED_BACK


async def test_partial_restore_retries_only_remaining_change(
    tmp_path: Path, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    p = tmp_path / "a.cbz"
    other = tmp_path / "b.cbz"
    key = await submit(session_factory, p, other)
    q = manager(session_factory)
    await q.dispatch_next()

    async def switch(storage: LibraryFileStorageMode) -> None:
        async with session_factory.begin() as db:
            record = await db.scalar(select(LibraryFile).where(LibraryFile.file_path == str(p)))
            assert record
            record.storage_mode = storage

    first = await undo(session_factory, key)
    await switch(LibraryFileStorageMode.REFERENCED)
    await q.dispatch_next()
    assert await state(session_factory, first) == JobState.FAILED
    assert mode(p) == 0o644 and mode(other) == 0o600
    await switch(LibraryFileStorageMode.MANAGED)
    retry = await undo(session_factory, key)
    with patch("os.fchmod", wraps=os.fchmod) as call:
        await q.dispatch_next()
        assert call.call_count == 1
    assert await state(session_factory, retry) == JobState.COMPLETED
    assert await state(session_factory, key) == JobState.ROLLED_BACK
    assert mode(p) == mode(other) == 0o600


@pytest.mark.parametrize("dry", [True, False])
async def test_history_only_offers_verified_permission_undo(
    tmp_path: Path, session_factory: async_sessionmaker[AsyncSession], dry: bool
) -> None:
    from pullbox.ui.utilities_routes import load_utility_history_context

    key = await submit(session_factory, tmp_path / "a.cbz", dry=dry)
    await manager(session_factory).dispatch_next()
    async with session_factory.begin() as db:
        ctx = await load_utility_history_context(db)
        jobs = ctx["history_jobs"]
        assert isinstance(jobs, list) and jobs[0]["can_rollback"] is not dry
        if not dry:
            item = await db.scalar(select(UtilityJobItem).where(UtilityJobItem.job_id == key))
            assert item
            item.after_state = '{"resulting_mode":"644"}'
            await db.flush()
            jobs = (await load_utility_history_context(db))["history_jobs"]
            assert isinstance(jobs, list) and not jobs[0]["can_rollback"]
    with pytest.raises(ValueError, match="permission"):
        await undo(session_factory, key)


@pytest.mark.parametrize("replace_folder", [False, True])
async def test_undo_folders_and_executable_originals(
    tmp_path: Path, session_factory: async_sessionmaker[AsyncSession], replace_folder: bool
) -> None:
    folder = tmp_path / "series"
    folder.mkdir(mode=0o700)
    p = folder / "book.cbz"
    key = await submit(session_factory, p, folders=True, original_mode=0o750)
    q = manager(session_factory)
    await q.dispatch_next()
    assert mode(p) == 0o644 and mode(folder) == 0o755
    child = await undo(session_factory, key)
    if replace_folder:
        moved = tmp_path / "elsewhere"
        folder.rename(moved)
        folder.symlink_to(moved, target_is_directory=True)
    await q.dispatch_next()
    if replace_folder:
        assert await state(session_factory, child) == JobState.FAILED
        assert mode(moved) == 0o755 and mode(moved / p.name) == 0o644
    else:
        assert await state(session_factory, child) == JobState.COMPLETED
        assert mode(folder) == 0o700 and mode(p) == 0o750


async def test_missing_apply_row_cannot_finalize_partial_undo(
    tmp_path: Path, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    first, second = tmp_path / "a.cbz", tmp_path / "b.cbz"
    key = await submit(session_factory, first, second)
    q = manager(session_factory)
    await q.dispatch_next()
    child = await undo(session_factory, key)
    async with session_factory.begin() as db:
        lost = await db.scalar(
            select(UtilityJobItem).where(
                UtilityJobItem.job_id == key, UtilityJobItem.file_path == str(first)
            )
        )
        assert lost
        await db.delete(lost)
    await q.dispatch_next()
    assert await state(session_factory, child) == JobState.FAILED
    assert await state(session_factory, key) == JobState.COMPLETED
    assert mode(first) == 0o644
