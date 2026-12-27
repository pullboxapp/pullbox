"""Exercise the complete ZIP, startup and review boundary on disposable libraries."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import undefer
from sqlalchemy.pool import NullPool

from pullbox.models import Issue, LibraryFile, Series, SystemConfig
from pullbox.models.issue import IssueStatus
from pullbox.models.story_arc import StoryArcPlacement
from pullbox.services import file_variants, restore_holds, restore_reconciliation
from pullbox.services import restore_recovery_service as review
from pullbox.services.backup_restore import digest, recover_interrupted_restore, verify_snapshot
from pullbox.services.backup_service import BackupService
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobState, JobType, UtilityJob
from tests.backup_fixtures import create_backup_db
from tests.integration.metadata_identity.test_clean_library_qualification import _choose_cover
from tests.integration.metadata_identity.test_deletion_qualification import _book, _register
from tests.integration.metadata_identity.test_file_reacquisition import _arc
from tests.unit.test_library_delete_service import _seed_root
from tests.utilities.test_job_queue import StubExecutor, _make_job


@pytest.fixture
async def library(tmp_path, monkeypatch):
    folder = tmp_path.resolve()
    path = await asyncio.to_thread(create_backup_db, folder / "pullbox.db")
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}", poolclass=NullPool)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("pullbox.database.get_session_factory", lambda: factory)
    try:
        yield folder, path, factory, BackupService(folder / "backups", path)
    finally:
        await engine.dispose()


def _restore(home: Path, database: Path, service: BackupService, name: str) -> None:
    archive = home / "backups" / name
    original = digest(archive)
    with ZipFile(archive) as bundle:
        assert set(bundle.namelist()) == {"backup_info.json", "pullbox.db"}
    assert service.restore_backup(name)
    assert service.restart_required
    # Neither migration nor an application session may open the new database first.
    recover_interrupted_restore(database, home)
    recover_interrupted_restore(database, home)
    assert not service.restart_required and review.has_pending_restore_recovery(data_dir=home)
    assert digest(archive) == original
    assert verify_snapshot(database)


@pytest.mark.parametrize("suffix", [".cbz", ".cbr"])
@pytest.mark.parametrize("outcome", ["verified", "changed", "missing"])
async def test_restore_compares_current_bytes_without_repairing_ownership(
    library, monkeypatch, suffix, outcome
):
    home, database, factory, service = library
    if suffix == ".cbr":
        monkeypatch.setattr("pullbox.core.rar_backend.configure_rarfile_backend", lambda: None)
    directory = home / "library"
    (directory / "Test").mkdir(parents=True)
    async with factory.begin() as db:
        root = await _seed_root(db, directory)
        series = Series(
            title="Test", sort_title="test", path=str(directory / "Test"), library_root=root
        )
        issue = Issue(series=series, issue_number=1, status=IssueStatus.WANTED)
        db.add(issue)
    source = home / f"Test 1{suffix}"
    documents = _book(source, "First")
    file = await _register(factory, root, issue, source, documents)
    path = Path(file.file_path)
    async with factory.begin() as db:
        chosen = await _choose_cover(db, await db.get(LibraryFile, file.id))
    _, _, placement_id, copy = await _arc((factory, root, series, issue, file, path, None), "copy")
    original = path.read_bytes()
    snapshot = await asyncio.to_thread(service.create_backup, "scheduled")
    async with factory.begin() as db:
        db.add(SystemConfig(key="after_snapshot", value="newer"))
    if outcome == "changed":
        _book(path, "Other")
        assert len(original) == path.stat().st_size and path.read_bytes() != original
    elif outcome == "missing":
        path.unlink()
    current = path.read_bytes() if path.exists() else None
    await asyncio.to_thread(_restore, home, database, service, snapshot.filename)
    (safety,) = (home / "backups").glob("pullbox_pre_restore_*.db")
    with closing(sqlite3.connect(safety.as_uri() + "?mode=ro", uri=True)) as connection:
        assert connection.execute(
            "select value from system_config where key='after_snapshot'"
        ).fetchone() == ("newer",)
    assert await review.prepare_restore_recovery(factory, data_dir=home)
    result = await review.run_restore_recovery_if_pending(data_dir=home)
    assert result["status"] == ("completed" if outcome == "verified" else "attention")
    assert result["files"][outcome] == 1
    if outcome != "verified":
        assert result["files"]["examples"] == [
            {"file_id": file.id, "issue_id": issue.id, "name": path.name, "status": outcome}
        ]
    assert result == review.get_restore_recovery_status(data_dir=home)
    async with factory() as db:
        assert await db.get(SystemConfig, "after_snapshot") is None
        saved = await db.scalar(select(LibraryFile).options(undefer(LibraryFile.original_metadata)))
        assert saved.file_hash == file.file_hash and saved.page_count == 2
        assert saved.original_metadata == file.original_metadata
        assert (
            saved.issue_id == issue.id
            and (await db.get(Issue, issue.id)).status == IssueStatus.OWNED
        )
        assert (await file_variants.review(db, issue.id, file.id)).variant_id == chosen
        assert (await db.get(StoryArcPlacement, placement_id)).library_file_id == file.id
    assert copy.read_bytes() == original
    assert (path.read_bytes() if path.exists() else None) == current


async def test_restore_hold_failure_rolls_back_before_dispatch(library, monkeypatch):
    home, database, factory, service = library
    async with factory.begin() as db:
        db.add(_make_job("historical"))
    snapshot = await asyncio.to_thread(service.create_backup)
    await asyncio.to_thread(_restore, home, database, service, snapshot.filename)

    async def interrupt(db):
        assert (await db.get(UtilityJob, "historical")).state == JobState.PAUSED
        raise OSError("interrupted while holding file work")

    with monkeypatch.context() as patch:
        patch.setattr(restore_holds, "_hold_file_work", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            await review.prepare_restore_recovery(factory, data_dir=home)
    assert review.has_pending_restore_recovery(data_dir=home)
    async with factory() as db:
        assert (await db.get(UtilityJob, "historical")).state == JobState.QUEUED
        assert await db.get(SystemConfig, restore_holds.CHECKPOINT) is None
    assert await review.prepare_restore_recovery(factory, data_dir=home)
    async with factory() as db:
        assert (await db.get(UtilityJob, "historical")).state == JobState.PAUSED


async def test_receipt_in_backup_cannot_release_jobs_from_a_later_restore(library):
    home, database, factory, service = library
    await restore_holds.hold_restored_work(factory, "2020-01-01T00:00:00+00:00")
    async with factory.begin() as db:
        db.add(_make_job("queued-before-backup"))
    snapshot = await asyncio.to_thread(service.create_backup)
    await asyncio.to_thread(_restore, home, database, service, snapshot.filename)

    hold = await review.prepare_restore_recovery(factory, data_dir=home)
    assert hold is not None and not hold.already_applied
    assert hold.counts["utilities"] == 1
    async with factory() as db:
        assert (await db.get(UtilityJob, "queued-before-backup")).state == JobState.PAUSED


async def test_cancelled_report_does_not_recapture_new_work_on_restart(library, monkeypatch):
    home, database, factory, service = library
    async with factory.begin() as db:
        db.add(_make_job("historical"))
    snapshot = await asyncio.to_thread(service.create_backup)
    await asyncio.to_thread(_restore, home, database, service, snapshot.filename)
    initial = await review.prepare_restore_recovery(factory, data_dir=home)
    assert initial is not None and not initial.already_applied

    async def interrupted_scan(_factory):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(restore_reconciliation, "check_files", interrupted_scan)
        with pytest.raises(asyncio.CancelledError):
            await review.run_restore_recovery_if_pending(data_dir=home)
    assert review.has_pending_restore_recovery(data_dir=home)
    async with factory.begin() as db:
        db.add(_make_job("fresh", config='{"count":1}'))
    resumed = await review.prepare_restore_recovery(factory, data_dir=home)
    assert resumed is not None and resumed.already_applied
    result = await review.run_restore_recovery_if_pending(data_dir=home)
    assert result["held"]["utilities"] == 1
    assert not await review.prepare_restore_recovery(factory, data_dir=home)
    for _ in range(2):
        queue = JobQueueManager(factory)
        queue.register_executor(JobType.FILE_CONVERT, StubExecutor)
        await queue.recover_and_dispatch()
        async with factory() as db:
            assert (await db.get(UtilityJob, "historical")).state == JobState.PAUSED
            assert (await db.get(UtilityJob, "fresh")).state == JobState.COMPLETED
