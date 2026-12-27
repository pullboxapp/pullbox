"""A verified placement must survive renaming without trusting a replacement."""

import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from pullbox.core.events import EventBus
from pullbox.models.import_job import ImportJobAction
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryFileStorageMode
from pullbox.models.series import Series
from pullbox.services.library_rename_service import rename_library_entry
from pullbox.services.series_service import SeriesService
from pullbox.utilities.executors.mass_rename import MassRenameExecutor
from pullbox.utilities.executors.rollback_executor import RollbackExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobState, JobType, UtilityJob
from tests.integration.metadata_identity.test_import_edition_qualification import _import, _pair
from tests.integration.metadata_identity.test_rescan_checksums import _import as enriched
from tests.integration.metadata_identity.test_rescan_qualification import (
    _rescan_after_copy,
    _snapshot,
)
from tests.integration.metadata_identity.test_rescan_sync import _toggle
from tests.integration.test_metron_folder_import import _service


async def _mass(factory, source, target, kind, *, undo=None, blocked=False):
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.MASS_RENAME, MassRenameExecutor)
    manager.register_executor(JobType.ROLLBACK, RollbackExecutor)
    async with factory.begin() as session:
        if undo:
            job = await manager.queue_rollback_job(session, undo)
        else:
            config = {
                "target": kind + "s",
                "template": "{title}",
                "items": [{"file_path": str(source), "proposed_name": target.name}],
            }
            job = await manager.create_job(session, JobType.MASS_RENAME, "Rename", config)
    await manager.dispatch_next()
    async with factory() as session:
        saved = await session.get(UtilityJob, job.id)
        if blocked:
            assert saved.failed_items == 1
        else:
            assert saved.state == JobState.COMPLETED and saved.failed_items == 0
    return job.id


@pytest.mark.parametrize("method", ["browser", "mass", "series"])
async def test_sibling_editions_keep_ownership_through_rename_and_undo(
    identity_probe_db, tmp_path, method
):
    _, factory, _ = identity_probe_db
    service = _service()
    async with factory() as session:
        root, editions, _ = await _pair(session, tmp_path, combined=False)
        files = {}
        for tag, (issue, source, _) in editions.items():
            _, files[tag] = await _import(session, service, root, source.parent, issue)
        session.add(_toggle())
        await session.commit()
    paths = {tag: Path(file.file_path) for tag, file in files.items()}
    snapshots = {tag: _snapshot(path) for tag, path in paths.items()}
    folder = paths["TPB"].parent

    async def check(expected):
        for tag, path in expected.items():
            issue = editions[tag][0]
            report = await _rescan_after_copy(factory, issue.series_id, path)
            assert report["counts"] == {"unchanged": 1}, report["items"]
            assert not report.get("sync")
            assert _snapshot(path) == snapshots[tag]
        async with factory() as session:
            for tag, file in files.items():
                record = await session.get(LibraryFile, file.id)
                assert record.issue_id == file.issue_id
                assert record.storage_mode == LibraryFileStorageMode.MANAGED
                assert record.library_root_id == root.id
                assert record.file_path == str(expected[tag])
                assert record.source_signature == file.source_signature
                assert record.naming_snapshot == file.naming_snapshot
                issue = await session.get(Issue, record.issue_id)
                assert issue.status == IssueStatus.OWNED
                assert (await session.get(Series, issue.series_id)).path == str(
                    expected[tag].parent
                )

    if method == "series":
        target = folder.with_name("Harbor Lights (2024) Books")
        async with factory.begin() as session:
            with patch(
                "pullbox.services.series_service.build_series_relative_path",
                return_value=target.name,
            ):
                result = await SeriesService(AsyncMock(), EventBus()).rename_series_folder(
                    session, editions["HC"][0].series_id
                )
                assert result == str(target)
        await check({tag: target / path.name for tag, path in paths.items()})
        return

    for kind, source, target in (
        ("file", paths["TPB"], folder / "Harbor Lights (2024) TPB 001.cbz"),
        ("folder", folder, folder.with_name("Harbor Lights (2024) Books")),
    ):
        if method == "mass":
            job = await _mass(factory, source, target, kind)
        else:
            async with factory() as session:
                await rename_library_entry(session, source=source, target=target, kind=kind)
        await check(
            {**paths, "TPB": target}
            if kind == "file"
            else {tag: target / path.name for tag, path in paths.items()}
        )
        if method == "mass":
            await _mass(factory, target, source, kind, undo=job)
        else:
            async with factory() as session:
                await rename_library_entry(session, source=target, target=source, kind=kind)
        await check(paths)


@pytest.mark.parametrize("kind", ["file", "folder"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_rename_retains_only_proven_enrichment_output(
    identity_probe_db, tmp_path, kind, legacy
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        series, file, _, path, output = await enriched(session, tmp_path, legacy=legacy)
        action = await session.scalar(select(ImportJobAction))
        await session.commit()
    source = path if kind == "file" else path.parent
    target = source.with_name("Harbor Lights (2024) 003.cbz" if kind == "file" else "Books")
    new_path = target if kind == "file" else target / path.name
    before = _snapshot(path)
    job = await _mass(factory, source, target, kind)
    for current in (new_path, path):
        if current == path:
            await _mass(factory, target, source, kind, undo=job)
        assert _snapshot(current) == before
        report = await _rescan_after_copy(factory, series.id, current)
        assert report["counts"] == ({"review": 1} if legacy else {"unchanged": 1}), report["items"]
        async with factory() as session:
            record = await session.get(LibraryFile, file.id)
            assert record.file_path == str(current)
            assert record.source_signature == file.source_signature
            assert record.file_hash == (None if legacy else output["content_digest"])
            assert (await session.get(ImportJobAction, action.id)).payload == action.payload


async def test_renaming_does_not_override_a_conflicting_series(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        series, _, _, path, _ = await enriched(session, tmp_path)
        await session.commit()
        other = path.with_name("New Harbor Lights 003 (2024).cbz")
        await rename_library_entry(session, source=path, target=other, kind="file")
    report = await _rescan_after_copy(factory, series.id, other)
    assert report["counts"] == {"review": 1}
    assert "series does not match" in report["items"][0]["reason"]


@pytest.mark.parametrize("case", ["existing_hash", "wrong_path", "changed_bytes"])
async def test_rename_never_approves_new_bytes(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        series, file, _, source, output = await enriched(session, tmp_path)
        expected = output["content_digest"]
        if case == "existing_hash":
            file.file_hash = expected = "a" * 64
        elif case == "wrong_path":
            file.source_signature = {**output, "resolved_path": str(tmp_path / "other.cbz")}
            expected = None
        else:
            stat = source.stat()
            source.write_bytes(source.read_bytes().replace(b"original page", b"modified page"))
            os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        await session.commit()
        before = _snapshot(source)
        target = source.with_name("Harbor Lights (2024) 003.cbz")
        await rename_library_entry(session, source=source, target=target, kind="file")
    async with factory() as session:
        assert (await session.get(LibraryFile, file.id)).file_hash == expected
    if case != "wrong_path":
        report = await _rescan_after_copy(factory, series.id, target)
        assert report["counts"] == {"review": 1}
        assert "checksum" in report["items"][0]["reason"].lower()
    assert before == _snapshot(target)


@pytest.mark.parametrize("case", ["occupied", "replacement", "referenced"])
async def test_mass_rollback_refuses_a_different_owner(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, file, _, source, _ = await enriched(session, tmp_path)
        await session.commit()
    target = source.with_name("new.cbz")
    job = await _mass(factory, source, target, "file")
    if case == "occupied":
        source.write_bytes(b"another comic")
    elif case == "replacement":
        target.rename(target.with_suffix(".backup"))
        target.write_bytes(b"another comic")
    else:
        async with factory.begin() as session:
            record = await session.get(LibraryFile, file.id)
            record.storage_mode = LibraryFileStorageMode.REFERENCED
    before = _snapshot(target)
    await _mass(factory, target, source, "file", undo=job, blocked=True)
    assert _snapshot(target) == before
    if case == "occupied":
        assert source.read_bytes() == b"another comic"
    else:
        assert not source.exists()
    async with factory() as session:
        assert (await session.get(LibraryFile, file.id)).file_path == str(target)
