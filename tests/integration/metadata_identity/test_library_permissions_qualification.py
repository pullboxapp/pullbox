"""Qualify reviewed permission jobs against disposable, fully registered comics."""

import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import undefer

from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryRoot
from pullbox.models.story_arc import StoryArcPlacement
from pullbox.services import file_variants
from pullbox.utilities import router
from pullbox.utilities.executors.library_permissions import LibraryPermissionsExecutor
from pullbox.utilities.executors.rollback_executor import RollbackExecutor
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from pullbox.utilities.preview_builders import build_library_permissions_preview
from pullbox.utilities.schemas import JobCreateRequest, LibraryPermissionsPreviewRequest
from tests.integration.metadata_identity.test_clean_library_qualification import (
    _choose_cover,
    _reference,
)
from tests.integration.metadata_identity.test_deletion_qualification import _book, _register
from tests.integration.metadata_identity.test_file_reacquisition import _arc
from tests.unit.test_library_delete_service import _seed_root
from tests.utilities.test_library_permission_plan import put, record
from tests.utilities.test_permission_recovery import PowerLoss, manager, mode, state, submit, undo


async def _submit(factory, settings, *, preview=None):
    config = dict(settings, scope="library", run_mode="dry_run")
    if preview:
        config.update(run_mode="apply", confirm_apply=True, preview_token=preview.preview_token)
    request = JobCreateRequest(
        job_type=JobType.LIBRARY_PERMISSIONS, display_name="Permissions", config=config
    )
    # Drive dispatch explicitly so we can interrupt exactly at a transaction boundary.
    with (
        patch.object(router, "_get_manager", return_value=manager(factory)),
        patch.object(router, "_schedule_dispatch"),
    ):
        async with factory.begin() as db:
            return (await router.create_job(request, SimpleNamespace(username="test"), db)).id


async def _interrupt(factory, key, executor, *, cancel=False):
    with (
        patch.object(executor, "apply_item_result", side_effect=PowerLoss),
        pytest.raises(PowerLoss),
    ):
        await manager(factory).dispatch_next()
    queue = manager(factory)
    async with factory.begin() as db:
        if cancel:
            await queue.cancel_job(db, key, rollback=True)
        with patch("os.fchmod", side_effect=AssertionError("startup changed permissions")):
            assert await queue.recover_interrupted_jobs(db) == 1
            assert await queue.recover_interrupted_jobs(db) == 0
        job = await db.get(UtilityJob, key)
        assert job.completed_items == 1
        assert job.state == (JobState.CANCELLED if cancel else JobState.PAUSED)
        if not cancel:
            await queue.resume_job(db, key)
    await queue.dispatch_next()


def _snapshot(paths):
    return {path: (mode(path), path.read_bytes() if path.is_file() else None) for path in paths}


@pytest.mark.parametrize("suffix", [".cbz", ".cbr"])
@pytest.mark.parametrize(
    "include_artwork,include_arc_copies",
    [(False, False), (True, False), (False, True), (True, True)],
)
async def test_managed_permission_round_trip(
    identity_probe_db, tmp_path, monkeypatch, suffix, include_artwork, include_arc_copies
):
    _, factory, _ = identity_probe_db
    if suffix == ".cbr":
        # The shared stored RAR4 fixture needs no external decompressor.
        monkeypatch.setattr("pullbox.core.rar_backend.configure_rarfile_backend", lambda: None)
        monkeypatch.setattr("pullbox.core.archive.configure_rarfile_backend", lambda: None)
    home = tmp_path.resolve() / "library"
    folder = home / "Test"
    folder.mkdir(parents=True)
    source = home.parent / f"Test 1{suffix}"
    documents = _book(source, "First")
    async with factory.begin() as db:
        root = await _seed_root(db, home)
        series = Series(title="Test", sort_title="test", path=str(folder), library_root=root)
        issue = Issue(series=series, issue_number=1, status=IssueStatus.WANTED)
        db.add(issue)
    file = await _register(factory, root, issue, source, documents)
    comic = Path(file.file_path)
    async with factory.begin() as db:
        cover = await _choose_cover(db, await db.get(LibraryFile, file.id))
    _, _, placement_id, copy = await _arc((factory, root, series, issue, file, comic, None), "copy")
    async with factory() as db:
        placement = await db.get(StoryArcPlacement, placement_id)

    sidecar = comic.parent / "series.json"
    art = home / ".covers" / str(series.id) / "series.jpg"
    art.parent.mkdir(parents=True, exist_ok=True)
    note = comic.parent / "notes.txt"
    sidecar.write_bytes(b'{"name":"Test"}')
    art.write_bytes(b"cached cover")
    note.write_bytes(b"personal note")
    for path in (comic, sidecar, art, copy, note):
        path.chmod(0o600)
    comic.parent.chmod(0o700)
    original = _snapshot([home, comic.parent, comic, sidecar, art, copy, note, source])
    expected = {comic.parent, comic, sidecar}
    if include_artwork:
        expected.add(art)
    if include_arc_copies:
        expected.add(copy)
    options = dict(include_artwork=include_artwork, include_arc_copies=include_arc_copies)
    async with factory() as db:
        preview = await build_library_permissions_preview(
            LibraryPermissionsPreviewRequest(**options), session=db
        )
    assert {Path(i.file_path) for i in preview.items} == expected
    assert preview.change_count == len(expected)
    dry = await _submit(factory, options)
    await manager(factory).dispatch_next()
    assert await state(factory, dry) == JobState.COMPLETED
    assert _snapshot(original) == original
    with pytest.raises(ValueError, match="permission"):
        await undo(factory, dry)

    key = await _submit(factory, options, preview=preview)
    await _interrupt(factory, key, LibraryPermissionsExecutor)
    assert await state(factory, key) == JobState.COMPLETED
    applied = dict(original)
    for path in expected:
        applied[path] = (0o755 if path.is_dir() else 0o644, original[path][1])
    assert _snapshot(original) == applied
    await _check_metadata(factory, file, cover, placement)
    child = await undo(factory, key)
    await _interrupt(factory, child, RollbackExecutor)
    assert await state(factory, child) == JobState.COMPLETED
    assert await state(factory, key) == JobState.ROLLED_BACK
    assert _snapshot(original) == original
    await _check_metadata(factory, file, cover, placement)


async def _check_metadata(factory, file, cover, placement):
    async with factory() as db:
        saved = (
            await db.scalars(select(LibraryFile).options(undefer(LibraryFile.original_metadata)))
        ).one()
        assert _reference(saved) == _reference(file)
        assert (await db.get(Issue, file.issue_id)).status == IssueStatus.OWNED
        assert (await file_variants.review(db, file.issue_id, file.id)).variant_id == cover
        arc = await db.get(StoryArcPlacement, placement.id)
        assert arc.library_file_id == file.id
        assert (arc.placement_path, arc.state, arc.source_fingerprint) == (
            placement.placement_path,
            placement.state,
            placement.source_fingerprint,
        )


async def test_cancel_with_rollback_after_interruption(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    paths = [tmp_path.resolve() / f"book-{i}.cbz" for i in range(3)]
    key = await submit(factory, *paths)
    before = _snapshot(paths)
    with patch("os.fchmod", wraps=os.fchmod) as changes:
        await _interrupt(factory, key, LibraryPermissionsExecutor, cancel=True)
        assert [call.args[1] for call in changes.call_args_list] == [0o644, 0o600]
    assert _snapshot(paths) == before
    async with factory() as db:
        assert (await db.get(UtilityJob, key)).state == JobState.ROLLED_BACK
        child = (await db.scalars(select(UtilityJob).where(UtilityJob.parent_job_id == key))).one()
        assert (child.state, child.total_items, child.completed_items) == (JobState.COMPLETED, 1, 1)
        items = await db.scalars(
            select(UtilityJobItem)
            .where(UtilityJobItem.job_id == key)
            .order_by(UtilityJobItem.item_index)
        )
        assert [i.state for i in items] == [
            ItemState.ROLLED_BACK,
            ItemState.PENDING,
            ItemState.PENDING,
        ]


async def test_pause_retains_reviewed_scope_and_rechecks_each_target(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    base = tmp_path.resolve()
    first, changed, last = [base / f"book-{i}.cbz" for i in range(3)]
    key = await submit(factory, first, changed, last)
    queue = manager(factory)
    after_commit = LibraryPermissionsExecutor.after_item_commit

    async def pause(*args, **kwargs):
        async with factory.begin() as db:
            await queue.pause_job(db, key)
        return await after_commit(*args, **kwargs)

    with patch.object(LibraryPermissionsExecutor, "after_item_commit", pause):
        await queue.dispatch_next()
    assert await state(factory, key) == JobState.PAUSED
    assert [mode(p) for p in (first, changed, last)] == [0o644, 0o600, 0o600]

    fresh = manager(factory)
    async with factory.begin() as db:
        replacement = base / "replacement.cbz"
        replacement.write_bytes(changed.read_bytes())
        replacement.chmod(0o600)
        replacement.replace(changed)
        late = put(base / "late.cbz")
        root = await db.scalar(select(LibraryRoot))
        db.add(record(root, late))
        await fresh.resume_job(db, key)
    with patch("os.fchmod", wraps=os.fchmod) as changes:
        await fresh.dispatch_next()
        assert changes.call_count == 1
    assert [mode(p) for p in (first, changed, last, late)] == [0o644, 0o600, 0o644, 0o600]
    async with factory() as db:
        result = await db.get(UtilityJob, key)
        assert (result.total_items, result.completed_items, result.skipped_items) == (3, 2, 1)
        item = await db.scalar(
            select(UtilityJobItem).where(
                UtilityJobItem.job_id == key, UtilityJobItem.file_path == str(changed)
            )
        )
        assert item.state == ItemState.SKIPPED and item.warning_message
    child = await undo(factory, key)
    await fresh.dispatch_next()
    assert await state(factory, child) == JobState.COMPLETED
    assert [mode(p) for p in (first, changed, last, late)] == [0o600] * 4
