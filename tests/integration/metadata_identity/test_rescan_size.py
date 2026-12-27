"""One-file Rescan decisions use the same size receipt as metadata sync."""

import os
import time
from datetime import UTC, datetime
from zipfile import ZipFile

import pytest

from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models.config import SystemConfig
from pullbox.models.library import LibraryFile, LibraryFileStorageMode
from pullbox.services.archive_metadata_binding import (
    inspect_archive_metadata_target,
    read_archive_metadata_binding,
)
from pullbox.services.metadata_sync_exemption import KEY, _receipt
from pullbox.utilities.executors.series_rescan import SeriesRescanExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType
from tests.integration.metadata_identity.test_rescan_identity import _catalog, _comic, _owned, _plan

LIMIT = 1048576


async def seed(factory, tmp_path, case):
    async with factory() as session:
        root, series, issue, folder = await _catalog(session, tmp_path, IdentityNamespace.METRON)
        series_id = series.id
        path = _comic(
            folder,
            "Harbor Lights 003 (2024).cbz",
            mi=f'<IDS><ID source="Metron">{102 if case == "conflict" else 101}</ID></IDS>',
        )
        with ZipFile(path, "a") as archive:
            archive.writestr("3.jpg", b"x" * (LIMIT + 1))
            if case == "unsafe":
                archive.writestr("bad.exe", b"payload")
        os.utime(path, (time.time() - 120,) * 2)
        file = _owned(root, issue, path)
        file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        file.source_signature = build_managed_placement_signature(path)
        if case == "placement":
            file.file_hash = None
        if case == "referenced":
            file.storage_mode = LibraryFileStorageMode.REFERENCED
        if case == "unverified":
            file.file_hash = "a" * 64
        session.add_all(
            [file, SystemConfig(key="archive_size_limit_mb", value="1", value_type="int")]
        )
        await session.flush()
        file_id = file.id
        if case == "legacy":
            target = await inspect_archive_metadata_target(
                await read_archive_metadata_binding(session, file.id)
            )
            file.naming_snapshot = {
                **file.naming_snapshot,
                KEY: _receipt(target, file.file_hash, LIMIT),
            }
        await session.commit()
        queue = JobQueueManager(factory)
        queue.register_executor(JobType.SERIES_RESCAN, SeriesRescanExecutor)
        await queue.create_job(session, JobType.SERIES_RESCAN, "Rescan", {"series_id": series_id})
        await session.commit()
    await queue.dispatch_next()
    return series_id, file_id, path


@pytest.mark.parametrize("case", ["legacy", "placement"])
async def test_rescan_rechecks_permission_before_registration(identity_probe_db, tmp_path, case):
    from pullbox.api.v1.series_rescan import SizeDecision, allow_rescan_size, series_rescan_report
    from pullbox.models.series import Series
    from pullbox.services.metadata_sync_exemption import revoke
    from pullbox.services.series_rescan_registration import apply_rescan_match

    _, factory, _ = identity_probe_db
    sid, fid, path = await seed(factory, tmp_path, case)
    before = path.read_bytes()
    async with factory() as session:
        report = await series_rescan_report(sid, session, None, page=1)
        decision = SizeDecision(
            job_id=report["job"]["id"], item_id=report["items"][0]["id"], remember=True
        )
        assert (await allow_rescan_size(sid, decision, session, None))["outcome"] == "unchanged"
    async with factory() as session:
        series = await session.get(Series, sid)
        item = await _plan(session, series)
        assert item["size_check"]["approved"]
        file = await session.get(LibraryFile, fid)
        assert (await apply_rescan_match(session, sid, item))[0] == "unchanged"
        await session.commit()
    async with factory.begin() as session:
        await revoke(session, file.issue_id, fid)
    async with factory() as session:
        assert (await apply_rescan_match(session, sid, item))[0] == "review"
        assert KEY not in (await session.get(LibraryFile, fid)).naming_snapshot
    assert path.read_bytes() == before
