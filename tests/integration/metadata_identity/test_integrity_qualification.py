"""Qualify Integrity Check at the queue boundary, including mixed libraries."""

import json
from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import select
from sqlalchemy.orm import undefer

from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.story_arc import StoryArcPlacement, StoryArcPlacementState
from pullbox.services import file_variants
from pullbox.utilities.base_executor import ExecutionMode
from pullbox.utilities.executors.integrity_checker import IntegrityCheckerExecutor
from pullbox.utilities.integrity_receipts import recoverable_integrity
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from tests.integration.metadata_identity.test_clean_library_qualification import (
    _choose_cover,
    _reference,
)
from tests.integration.metadata_identity.test_deletion_qualification import _book, _register
from tests.integration.metadata_identity.test_file_reacquisition import _arc
from tests.integration.metadata_identity.test_integrity_quarantine import BROKEN
from tests.integration.metadata_identity.test_integrity_restart import _interrupt, _queue
from tests.integration.metadata_identity.test_library_disposal import library as library
from tests.integration.metadata_identity.test_utility_rollback_protection import _undo
from tests.unit.test_library_delete_service import _seed_root, _seed_series_issue_file


async def _create(factory, **config):
    async with factory.begin() as db:
        return await _queue(factory).create_job(db, JobType.INTEGRITY_CHECK, "Check", config)


@pytest.mark.parametrize("scope", ["library", "folder", "manual"])
@pytest.mark.parametrize("depth", ["quick", "deep"])
async def test_archive_scope_and_report_rollback(
    identity_probe_db, tmp_path, monkeypatch, scope, depth
):
    _, factory, _ = identity_probe_db
    home = tmp_path.resolve() / "library"
    folder = home / "Test"
    folder.mkdir(parents=True)
    trash = folder / "Trash"
    trash.mkdir()
    # Stored RAR4 needs no external tool. Keep this fixture's override in-process.
    monkeypatch.setattr(IntegrityCheckerExecutor, "execution_mode", ExecutionMode.SERIAL)
    monkeypatch.setattr("pullbox.core.rar_backend.configure_rarfile_backend", lambda: None)
    monkeypatch.setattr("pullbox.core.archive.configure_rarfile_backend", lambda: None)
    async with factory.begin() as db:
        root = await _seed_root(db, home)
        series = Series(title="Test", sort_title="test", path=str(folder), library_root=root)
        issues = [
            Issue(series=series, issue_number=n, status=IssueStatus.WANTED, page_count=44)
            for n in (1, 2)
        ]
        db.add_all(issues)
    files = []
    for issue, suffix in zip(issues, ["cbz", "cbr"], strict=True):
        source = tmp_path / f"Test {issue.id}.{suffix}"
        file = await _register(factory, root, issue, source, _book(source, "Example"))
        files.append(file)
    async with factory.begin() as db:
        chosen = await _choose_cover(db, await db.get(LibraryFile, files[0].id))
        for issue in issues:
            row = await db.get(Issue, issue.id)
            row.integrity_checked_at = "2026-01-01T00:00:00+00:00"
            row.integrity_status = "warning"
            row.integrity_details = '{"reason":"prior"}'
    first = files[0]
    paths = [Path(file.file_path) for file in files]
    _, _, pid, artifact = await _arc(
        (factory, root, series, issues[0], first, paths[0], trash), "copy"
    )
    untracked = folder / "Unregistered.cbz"
    _book(untracked, "Other")
    excluded = trash / "Damaged.cbz"
    excluded.write_bytes(BROKEN)
    before = {
        p: (p.read_bytes(), p.stat().st_ctime_ns) for p in [*paths, artifact, untracked, excluded]
    }
    job = await _create(
        factory,
        scope=scope,
        scan_depth=depth,
        trash_folder=str(trash),
        scan_folder=str(folder),
        file_paths=[str(p) for p in [*paths, untracked, paths[0]]],
    )
    await _queue(factory).dispatch_next()
    async with factory() as db:
        current = await db.get(UtilityJob, job.id)
        items = (
            await db.scalars(select(UtilityJobItem).where(UtilityJobItem.job_id == job.id))
        ).all()
        expected = set(paths) if scope == "library" else {*paths, untracked}
        assert {Path(i.file_path) for i in items} == expected
        assert current.total_items == current.completed_items == len(expected)
        assert current.failed_items == current.warning_count == 0
        assert await recoverable_integrity(db, [job.id]) == {job.id}
        for item in items:
            after = json.loads(item.after_state)
            assert after["action"] == "report" and after["page_count"] == 2
            assert after["status"] == "healthy"
            if Path(item.file_path) in paths:
                assert after["checksum_status"] == "matched"
        for issue in issues:
            row = await db.get(Issue, issue.id)
            assert row.integrity_status == "healthy" and row.page_count == 44

    undone, item = await _undo(factory, job)
    assert undone.state == JobState.COMPLETED, item.error_message
    assert undone.total_items == undone.completed_items == 2
    async with factory() as db:
        assert not await recoverable_integrity(db, [job.id])
        assert (await db.get(UtilityJob, job.id)).state == JobState.ROLLED_BACK
        for file in files:
            saved = await db.get(
                LibraryFile, file.id, options=[undefer(LibraryFile.original_metadata)]
            )
            assert _reference(saved) == _reference(file)
            row = await db.get(Issue, file.issue_id)
            assert row.status == IssueStatus.OWNED and row.page_count == 44
            assert (
                row.integrity_status == "warning" and row.integrity_details == '{"reason":"prior"}'
            )
            assert row.integrity_checked_at == "2026-01-01T00:00:00+00:00"
        assert (await file_variants.review(db, first.issue_id, first.id)).variant_id == chosen
        assert (await db.get(StoryArcPlacement, pid)).state == StoryArcPlacementState.CURRENT
    assert before == {p: (p.read_bytes(), p.stat().st_ctime_ns) for p in before}


@pytest.mark.parametrize("depth", ["quick", "deep"])
async def test_mixed_quarantine_restores_saved_reports_without_adopting_bytes(
    library, monkeypatch, depth
):
    factory, root, _, _, file, path, trash = library
    _book(path, "Healthy")
    missing = path.with_name("Missing.cbz")
    damaged = path.with_name("Damaged.cbz")
    mismatch = path.with_name("Mismatch.cbz")
    unreadable = path.with_name("Unreadable.cbz")
    # CRC and checksum are valid. A decoder failure alone cannot authorize removal.
    with ZipFile(unreadable, "w") as archive:
        archive.writestr("page.jpg", b"not an image")
    damaged.write_bytes(BROKEN)
    _book(mismatch, "Original")
    async with factory.begin() as db:
        (await db.get(LibraryFile, file.id)).file_hash = None
        _, _, damaged_file = await _seed_series_issue_file(db, root, damaged)
        _, _, changed_file = await _seed_series_issue_file(db, root, mismatch)
        await _seed_series_issue_file(db, root, missing)
        _, _, unreadable_file = await _seed_series_issue_file(db, root, unreadable)
    mismatch.write_bytes(BROKEN)
    searches = []
    monkeypatch.setattr(
        "pullbox.utilities.executors.integrity_checker._schedule_replacement_search",
        lambda **kwargs: searches.append(kwargs["issue_id"]),
    )
    job = await _create(
        factory,
        scope="library",
        scan_depth=depth,
        corrupt_action="quarantine",
        trash_folder=str(trash),
        requeue_search=True,
    )
    await _queue(factory).dispatch_next()
    async with factory() as db:
        current = await db.get(UtilityJob, job.id)
        rows = await db.scalars(select(UtilityJobItem).where(UtilityJobItem.job_id == job.id))
        reports = {Path(row.file_path): json.loads(row.after_state) for row in rows}
        assert current.state == JobState.COMPLETED
        assert current.completed_items == (2 if depth == "deep" else 3)
        assert current.failed_items == (3 if depth == "deep" else 2)
        assert reports[unreadable]["action"] == "report"
        assert reports[unreadable]["status"] == (
            "unable_to_verify" if depth == "deep" else "healthy"
        )
        assert unreadable.exists() and await db.get(LibraryFile, unreadable_file.id)
        assert reports[missing]["status"] == "missing"
        assert reports[path]["checksum_status"] == "unverified"
        assert reports[mismatch]["quarantine_blocked_reason"] == "checksum_mismatch"
        assert reports[damaged]["action"] == "quarantine"
        backup = Path(reports[damaged]["trash_path"])
        assert not damaged.exists() and backup.read_bytes() == mismatch.read_bytes() == BROKEN
        assert not await db.get(LibraryFile, damaged_file.id)
        assert searches == [damaged_file.issue_id]

    undone, item = await _undo(factory, job)
    assert undone.state == JobState.COMPLETED, item.error_message
    assert undone.completed_items == 5
    async with factory() as db:
        assert (await db.get(LibraryFile, file.id)).file_hash is None
        assert (await db.get(LibraryFile, changed_file.id)).file_hash == changed_file.file_hash
        assert (await db.get(LibraryFile, damaged_file.id)).file_hash == damaged_file.file_hash
        assert (
            await db.get(LibraryFile, unreadable_file.id)
        ).file_hash == unreadable_file.file_hash
        for issue in await db.scalars(select(Issue)):
            assert issue.status == IssueStatus.OWNED and issue.integrity_checked_at is None
            assert issue.integrity_status == "unchecked"
    assert not backup.exists() and not missing.exists()
    assert damaged.read_bytes() == mismatch.read_bytes() == BROKEN
    assert searches == [damaged_file.issue_id]


@pytest.mark.parametrize("cancel", [False, True])
async def test_interrupted_batch_undo_is_limited_to_committed_checks(library, monkeypatch, cancel):
    factory, root, _, _, _, path, trash = library
    _book(path, "First")
    sibling = path.with_name("Other.cbz")
    _book(sibling, "Second")
    async with factory.begin() as db:
        await _seed_series_issue_file(db, root, sibling)
    job = await _create(factory, scope="library", trash_folder=str(trash))
    await _interrupt(factory, monkeypatch, committed=True)
    fresh = _queue(factory)
    async with factory.begin() as db:
        current = await db.get(UtilityJob, job.id)
        assert current.completed_items == 1
        saved = await db.scalar(
            select(UtilityJobItem).where(
                UtilityJobItem.job_id == job.id, UtilityJobItem.state == ItemState.COMPLETED
            )
        )
        prior = saved.before_state, saved.completed_at
        if cancel:
            await fresh.cancel_job(db, job.id, rollback=True)
        assert await fresh.recover_interrupted_jobs(db) == 1
        assert await fresh.recover_interrupted_jobs(db) == 0
        if not cancel:
            assert current.state == JobState.PAUSED
            await fresh.resume_job(db, job.id)
        else:
            assert current.state == JobState.CANCELLED
    await fresh.dispatch_next()
    if not cancel:
        await _undo(factory, job)
    async with factory() as db:
        child = await db.scalar(select(UtilityJob).where(UtilityJob.parent_job_id == job.id))
        assert child.state == JobState.COMPLETED and child.completed_items == (1 if cancel else 2)
        assert (await db.get(UtilityJob, job.id)).state == JobState.ROLLED_BACK
        rows = (
            await db.scalars(select(UtilityJobItem).where(UtilityJobItem.job_id == job.id))
        ).all()
        assert len(rows) == 2
        for row in rows:
            if row.id == saved.id:
                assert (row.before_state, row.completed_at) == prior
                assert row.state == ItemState.ROLLED_BACK
            else:
                assert row.state == (ItemState.PENDING if cancel else ItemState.ROLLED_BACK)
        assert all(issue.integrity_checked_at is None for issue in await db.scalars(select(Issue)))
