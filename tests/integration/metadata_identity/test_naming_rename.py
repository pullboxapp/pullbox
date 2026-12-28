"""Exercise the actual rename queue on isolated library roots."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.core.events import EventBus
from pullbox.models.library import LibraryFile
from pullbox.models.series import Series
from pullbox.services.series_service import SeriesService
from pullbox.utilities.executors.mass_rename import MassRenameExecutor
from pullbox.utilities.executors.rollback_executor import RollbackExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType, UtilityJob
from tests.unit.test_mass_rename_preview_builder import (
    _create_library_file_fixture,
    _preview,
    _root_templates,
)


@pytest.mark.parametrize(
    "change", ["none", "template", "occupied", "contents", "database", "tampered"]
)
async def test_nested_move_and_rollback_require_current_preview(
    identity_probe_db, tmp_path, change, monkeypatch
):
    _, factory, _ = identity_probe_db
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.MASS_RENAME, MassRenameExecutor)
    manager.register_executor(JobType.ROLLBACK, RollbackExecutor)
    folder = tmp_path / "Batman (2026)"
    folder.mkdir()
    source = folder / "issue.cbz"
    source.write_bytes(b"comic")
    async with factory.begin() as db:
        await _create_library_file_fixture(db, tmp_path, source)
        policy = await _root_templates(db)
        row = (await _preview(db)).items[0]
        assert row.actionable and row.preview_key
        dest = tmp_path / "DC Comics 1" / folder.name
        assert row.target_path == str(dest)
        config = {
            "target": "folders",
            "template": "root",
            "items": [
                {
                    "file_path": str(folder),
                    "proposed_name": row.proposed_name if change != "tampered" else "Wrong",
                    "preview_key": row.preview_key,
                }
            ],
        }
        job = await manager.create_job(db, JobType.MASS_RENAME, "Rename", config)
        if change == "template":
            policy.series_path_template = "Other/{Series}"
        elif change == "occupied":
            dest.mkdir(parents=True)
        elif change == "contents":
            (folder / "new.cbz").write_bytes(b"other")
        elif change == "database":
            monkeypatch.setattr(
                "pullbox.utilities.executors.mass_rename._sync_folder_records",
                AsyncMock(side_effect=RuntimeError("injected failure")),
            )
    await manager.dispatch_next()
    async with factory.begin() as db:
        saved = await db.get(UtilityJob, job.id)
        if change != "none":
            assert saved.failed_items == 1
            assert source.read_bytes() == b"comic"
            assert (await db.scalar(select(Series.path))) == str(folder)
            if change != "occupied":
                assert not dest.parent.exists()
            return
        assert saved.failed_items == 0
        assert (dest / source.name).read_bytes() == b"comic"
        assert not folder.exists()
        assert await db.scalar(select(LibraryFile.file_path)) == str(dest / source.name)
        rollback = await manager.queue_rollback_job(db, job.id)
    await manager.dispatch_next()
    async with factory() as db:
        assert (await db.get(UtilityJob, rollback.id)).failed_items == 0
        assert source.read_bytes() == b"comic"
        assert not dest.exists()
        assert await db.scalar(select(Series.path)) == str(folder)
        assert await db.scalar(select(LibraryFile.file_path)) == str(source)


async def test_missing_series_folder_is_not_rewritten(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    folder = tmp_path / "old"
    folder.mkdir()
    source = folder / "one.cbz"
    source.write_bytes(b"comic")
    async with factory.begin() as db:
        await _create_library_file_fixture(db, tmp_path, source)
        await _root_templates(db)
        series = await db.scalar(select(Series))
        source.unlink()
        folder.rmdir()
        assert (
            await SeriesService(AsyncMock(), EventBus()).rename_series_folder(db, series.id) is None
        )
        assert series.path == str(folder)


@pytest.mark.parametrize("stale", [False, True])
async def test_browser_auto_rename_revalidates_full_path(identity_probe_db, tmp_path, stale):
    from pullbox.api.v1.library import rename_library_browser_entry
    from pullbox.core.exceptions import ValidationError
    from pullbox.schemas.library import LibraryBrowserManualRenameRequest

    _, factory, _ = identity_probe_db
    folder = tmp_path / "old"
    folder.mkdir()
    source = folder / "one.cbz"
    source.write_bytes(b"comic")
    async with factory() as db:
        await _create_library_file_fixture(db, tmp_path, source)
        await _root_templates(db)
        await db.commit()
        row = (await _preview(db)).items[0]
        body = LibraryBrowserManualRenameRequest(
            path=str(folder), proposed_name=row.proposed_name, preview_key=row.preview_key
        )
        if stale:
            (folder / "new.cbz").write_bytes(b"other")
            with pytest.raises(ValidationError, match="Preview"):
                await rename_library_browser_entry(body, None, db)
            assert source.is_file()
        else:
            result = await rename_library_browser_entry(body, None, db)
            assert result["target_path"] == row.target_path
            assert (Path(row.target_path) / source.name).is_file()


@pytest.mark.parametrize("replace", [True, False])
async def test_file_preview_is_bound_to_the_original_copy(identity_probe_db, tmp_path, replace):
    _, factory, _ = identity_probe_db
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.MASS_RENAME, MassRenameExecutor)
    folder = tmp_path / "Batman"
    folder.mkdir()
    source = folder / "original.cbz"
    source.write_bytes(b"comic")
    async with factory.begin() as db:
        await _create_library_file_fixture(db, tmp_path, source)
        await _root_templates(db)
        row = (await _preview(db, "files")).items[0]
        assert row.actionable and row.preview_key
        target = folder / "Batman local 001.cbz"
        assert row.target_path == str(target)
        config = {
            "target": "files",
            "template": "root",
            "items": [
                {
                    "file_path": str(source),
                    "proposed_name": row.proposed_name,
                    "preview_key": row.preview_key,
                }
            ],
        }
        job = await manager.create_job(db, JobType.MASS_RENAME, "Rename", config)
    if replace:
        replacement = folder / "replacement.cbz"
        replacement.write_bytes(b"other")
        replacement.replace(source)
    await manager.dispatch_next()
    async with factory() as db:
        saved = await db.get(UtilityJob, job.id)
        assert saved.failed_items == int(replace)
        file = await db.scalar(select(LibraryFile))
        if replace:
            assert file.file_path == str(source)
            assert source.read_bytes() == b"other" and not target.exists()
        else:
            assert file.file_path == str(target)
            assert target.read_bytes() == b"comic" and not source.exists()
