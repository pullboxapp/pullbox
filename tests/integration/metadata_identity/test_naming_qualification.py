"""Qualify real rename jobs across reader, arc and managed library records."""

from pathlib import Path

import pytest

from pullbox.models.library import LibraryFile
from pullbox.models.series import Series
from pullbox.utilities.executors.mass_rename import MassRenameExecutor
from pullbox.utilities.executors.rollback_executor import RollbackExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobState, JobType, UtilityJob
from tests.integration.metadata_identity.test_rescan_qualification import _snapshot
from tests.integration.metadata_identity.test_story_arc_file_continuity import drain, setup_arc
from tests.integration.test_reader_file_continuity import (
    _load_state_row,
    _seed_reader_file,
    _state_values,
)
from tests.unit.test_mass_rename_preview_builder import _preview, _root_templates


async def _dispatch(factory, target, *, undo=None, blocked=False):
    # Use a fresh queue each time so undo must work from the persisted job.
    queue = JobQueueManager(factory)
    queue.register_executor(JobType.MASS_RENAME, MassRenameExecutor)
    queue.register_executor(JobType.ROLLBACK, RollbackExecutor)
    async with factory.begin() as db:
        if undo is not None:
            job = await queue.queue_rollback_job(db, undo)
        else:
            (row,) = (await _preview(db, target)).items
            assert row.actionable and row.preview_key
            config = {
                "target": target,
                "template": row.template,
                "items": [row.model_dump(include={"file_path", "proposed_name", "preview_key"})],
            }
            job = await queue.create_job(db, JobType.MASS_RENAME, "Rename", config)
    await queue.dispatch_next()
    async with factory() as db:
        result = await db.get(UtilityJob, job.id)
        if blocked:
            assert result.state == JobState.FAILED and result.failed_items == 1
        else:
            assert result.state == JobState.COMPLETED, result.error_message
            assert result.completed_items == 1 and result.failed_items == 0
            if undo is None:
                assert (await _preview(db, target)).actionable_count == 0
    return job.id


@pytest.mark.parametrize("folder_first", [False, True], ids=["files-first", "folders-first"])
@pytest.mark.parametrize("mode", ["copy", "hardlink", "relative", "absolute"])
async def test_rename_jobs_and_undo_preserve_reader_and_arc(
    identity_probe_db, tmp_path, mode, folder_first
):
    _, factory, _ = identity_probe_db
    root = tmp_path / "library"
    async with factory.begin() as db:
        _, issue, file, state = await _seed_reader_file(db, root_path=root)
        await _root_templates(
            db,
            series_path_template="Shelf/{Series} ({Year})",
            comic_file_template="{Series} #{Issue:03d}",
        )
        before = _state_values(state)
    source = Path(file.file_path)
    sidecar = source.parent / "series.json"
    sidecar.write_bytes(b'{"name":"Reader Series"}')
    snapshots = _snapshot(source), _snapshot(sidecar)
    await setup_arc(factory, tmp_path, source, file.id, mode)
    async with factory() as db:
        checksum = (await db.get(LibraryFile, file.id)).file_hash
        assert checksum

    async def verify(current):
        assert (_snapshot(current), _snapshot(current.parent / sidecar.name)) == snapshots
        async with factory() as db:
            saved = await db.get(LibraryFile, file.id)
            assert saved.issue_id == issue.id and saved.file_hash == checksum
            assert (saved.file_path, saved.file_name) == (str(current), current.name)
            assert (await db.get(Series, issue.series_id)).path == str(current.parent)
            assert _state_values(await _load_state_row(db, state.id)) == before
        arc_file = await drain(factory, current, mode)
        assert arc_file.name == "001 - " + current.name

    renamed = source.with_name("Reader Series #001.cbz")
    moved = root / "Shelf" / source.parent.name
    first, second = ("folders", "files") if folder_first else ("files", "folders")
    intermediate = moved / source.name if folder_first else renamed
    first_job = await _dispatch(factory, first)
    await verify(intermediate)
    second_job = await _dispatch(factory, second)
    await verify(moved / renamed.name)
    await _dispatch(factory, second, undo=second_job)
    await verify(intermediate)
    await _dispatch(factory, first, undo=first_job)
    await verify(source)


async def test_folder_undo_does_not_move_a_new_untracked_file(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    root = tmp_path / "library"
    async with factory.begin() as db:
        _, issue, file, _ = await _seed_reader_file(db, root_path=root)
        await _root_templates(db, series_path_template="Shelf/{Series} ({Year})")
    source = Path(file.file_path)
    original = _snapshot(source)
    job = await _dispatch(factory, "folders")
    moved = root / "Shelf" / source.parent.name
    addition = moved / "unexpected.cbz"
    addition.write_bytes(b"new comic")
    await _dispatch(factory, "folders", undo=job, blocked=True)
    assert not source.parent.exists()
    assert _snapshot(moved / source.name) == original
    assert addition.read_bytes() == b"new comic"
    async with factory() as db:
        assert (await db.get(Series, issue.series_id)).path == str(moved)
        assert (await db.get(LibraryFile, file.id)).file_path == str(moved / source.name)


@pytest.mark.parametrize("rollback", [False, True], ids=["apply", "undo"])
async def test_folder_rechecks_nested_edits_before_queue_publication(
    identity_probe_db, tmp_path, monkeypatch, rollback
):
    from pullbox.utilities.executors import mass_rename

    _, factory, _ = identity_probe_db
    root = tmp_path / "library"
    async with factory.begin() as db:
        _, issue, file, _ = await _seed_reader_file(db, root_path=root)
        await _root_templates(db, series_path_template="Shelf/{Series} ({Year})")
    source = Path(file.file_path)
    moved = root / "Shelf" / source.parent.name
    nested = source.parent / "extras"
    nested.mkdir()
    (nested / "notes.txt").write_text("original")
    job = await _dispatch(factory, "folders") if rollback else None
    current = moved if rollback else source.parent
    expected = _snapshot(current / source.name)
    capture = mass_rename.folder_evidence

    def edit_after_worker_check(path):
        proof = capture(path)
        (path / "extras" / "notes.txt").write_text("new contents")
        return proof

    monkeypatch.setattr(mass_rename, "folder_evidence", edit_after_worker_check)
    await _dispatch(factory, "folders", undo=job, blocked=True)
    assert not (source.parent if rollback else moved).exists()
    assert (current / "extras" / "notes.txt").read_text() == "new contents"
    assert _snapshot(current / source.name) == expected
    async with factory() as db:
        assert (await db.get(Series, issue.series_id)).path == str(current)
        assert (await db.get(LibraryFile, file.id)).file_path == str(current / source.name)
