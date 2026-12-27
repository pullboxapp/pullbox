"""A rescan registers a file before independently synchronizing its embedded metadata."""

import hashlib
import json
import os
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.api.v1.series_rescan import series_rescan_report
from pullbox.models.config import SystemConfig
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.models.series import Series
from pullbox.services.series_metadata_propagation import job_details, read_plan
from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
from pullbox.utilities.executors.series_rescan import SeriesRescanExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobState, JobType, UtilityJob
from tests.integration.metadata_identity.test_rescan_identity import _comic, _owned
from tests.integration.metadata_identity.test_rescan_ownership import ID as METRON_ID
from tests.integration.metadata_identity.test_rescan_ownership import REFERENCED, _folder

ID = (
    METRON_ID + '<Series id="21"><Name>Harbor Lights</Name><StartYear>2024</StartYear></Series>'
    "<Number>3</Number>"
)


async def _run(
    factory,
    series_id,
    executor=FileMetadataExecutor,
    *,
    scan=SeriesRescanExecutor,
    expected=JobState.COMPLETED,
):
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.SERIES_RESCAN, scan)
    manager.register_executor(JobType.FILE_METADATA, executor)
    async with factory() as session:
        job = await manager.create_job(
            session,
            JobType.SERIES_RESCAN,
            "Rescan",
            {"series_id": series_id},
            created_by="operator",
        )
        await session.commit()
    await manager.dispatch_next()
    async with factory() as session:
        report = await series_rescan_report(series_id, session, None, job_id=job.id, page=1)
        assert report["job"]["state"] == expected, report
        return report


def _toggle(on=True):
    return SystemConfig(
        key="metadata_sync_comics", value="true" if on else "false", value_type="bool"
    )


@pytest.mark.parametrize("cancel", [True, False])
async def test_interrupted_handoff_preserves_registration_without_a_write(
    identity_probe_db, tmp_path, cancel
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, series, issue, folder = await _folder(session, tmp_path)
        session.add(_toggle())
        path = _comic(folder, "Harbor Lights 003.cbz", mi=ID)
        await session.commit()
    before = path.read_bytes()

    class StopAfterRegistration(SeriesRescanExecutor):
        async def apply_item_result(self, session, item, *args, **kwargs):
            result = await super().apply_item_result(session, item, *args, **kwargs)
            assert json.loads(item.after_state)["sync_target"]
            if cancel:
                job = await session.get(UtilityJob, item.job_id)
                job.state = JobState.CANCELLING
            else:
                setting = await session.scalar(
                    select(SystemConfig).where(SystemConfig.key == "metadata_sync_comics")
                )
                setting.value = "false"
            return result

    report = await _run(
        factory,
        series.id,
        scan=StopAfterRegistration,
        expected=JobState.CANCELLED if cancel else JobState.COMPLETED,
    )
    assert report["counts"] == {"added": 1} and not report.get("sync")
    async with factory() as session:
        assert (await session.get(Issue, issue.id)).status == IssueStatus.OWNED
        assert not await session.scalar(
            select(UtilityJob.id).where(UtilityJob.job_type == JobType.FILE_METADATA)
        )
    assert path.read_bytes() == before


@pytest.mark.parametrize("move", [False, True])
async def test_only_new_or_relocated_managed_cbz_gets_paired_sync(
    identity_probe_db, tmp_path, move
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _folder(session, tmp_path)
        session.add(_toggle())
        path = _comic(folder, "Harbor Lights 003.cbz", mi=ID)
        sibling = Issue(series_id=series.id, issue_number=4, issue_number_text="4")
        session.add(sibling)
        await session.flush()
        kept = _comic(folder, "Harbor Lights 004.cbz")
        session.add(_owned(root, sibling, kept))
        untouched = kept.read_bytes(), kept.stat().st_mtime_ns
        if move:
            # The archive writer uses stat.st_mtime, which can round differently
            # from a float conversion of the full nanosecond count.
            os.utime(path, ns=(1_720_000_000_000_000_597,) * 2)
            session.add(_owned(root, issue, path))
            path = path.rename(folder / "Renamed.cbz")
        await session.commit()
    report = await _run(factory, series.id)
    assert report["counts"] == {"repaired" if move else "added": 1, "unchanged": 1}
    async with factory() as session:
        file = (
            await session.scalars(select(LibraryFile).where(LibraryFile.issue_id == issue.id))
        ).one()
        job = (
            await session.scalars(
                select(UtilityJob).where(UtilityJob.job_type == JobType.FILE_METADATA)
            )
        ).one_or_none()
        assert job and job.created_by == "operator"
        (target,) = read_plan(json.loads(job.config)).targets
        assert (target.issue_id, target.file_id) == (issue.id, file.id)
        details = await job_details(session, job, 1)
        assert details["counts"] == {"written": 1}, details["targets"][0]["reason"]
        assert report["sync"]["id"] == job.id and report["sync"]["total"] == 1
        assert file.file_hash == hashlib.sha256(path.read_bytes()).hexdigest()
    with ZipFile(path) as cbz:
        assert b"Harbor Lights" in cbz.read("ComicInfo.xml")
        assert b"Harbor Lights" in cbz.read("MetronInfo.xml")
        assert cbz.read("1.jpg") == b"cover" and cbz.read("2.jpg") == b"interior"
    before = path.read_bytes(), path.stat().st_mtime_ns
    second = await _run(factory, series.id)
    assert second["counts"] == {"unchanged": 2} and not second.get("sync"), second["items"]
    assert (kept.read_bytes(), kept.stat().st_mtime_ns) == untouched
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    async with factory() as session:
        assert (
            await session.scalars(
                select(UtilityJob.id).where(UtilityJob.job_type == JobType.FILE_METADATA)
            )
        ).all() == [job.id]


@pytest.mark.parametrize(
    "case",
    [
        "disabled",
        "unverified",
        "reference_move",
        "unchanged",
        "ambiguous",
        "copying",
        "recent_change",
    ],
)
async def test_rescan_does_not_sync_ineligible_files(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _folder(session, tmp_path)
        session.add(_toggle(case != "disabled"))
        path = _comic(folder, "Harbor Lights 003.cbz", mi="" if case == "unverified" else ID)
        if case in {"reference_move", "unchanged"}:
            record = _owned(root, issue, path)
            if case == "reference_move":
                record.storage_mode = REFERENCED
                path = path.rename(folder / "Renamed.cbz")
            session.add(record)
        if case == "ambiguous":
            _comic(folder, "Harbor Lights 003 (2024).cbz", mi=ID)
        if case == "copying":
            os.utime(path, None)
        if case == "recent_change":
            record = _owned(root, issue, path)
            session.add(record)
            os.utime(path, None)
        await session.commit()
    before = path.read_bytes(), path.stat().st_mtime_ns
    report = await _run(factory, series.id)
    assert not report.get("sync")
    if case in {"copying", "recent_change"}:
        assert report["counts"] == {"review": 1}
        assert "modified recently" in report["items"][0]["reason"]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    async with factory() as session:
        assert not await session.scalar(
            select(UtilityJob.id).where(UtilityJob.job_type == JobType.FILE_METADATA)
        )


@pytest.mark.parametrize("case", ["conflict", "replaced", "disabled", "shared", "folder"])
async def test_sync_exception_preserves_registration_and_comic(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, series, issue, folder = await _folder(session, tmp_path)
        session.add(_toggle())
        issue.description = "Library summary"
        path = _comic(
            folder,
            "Harbor Lights 003.cbz",
            mi=ID,
            ci="<Summary>File summary</Summary>" if case == "conflict" else "",
        )
        await session.commit()
    before = path.read_bytes()

    class InterveningChange(FileMetadataExecutor):
        async def build_job_context(self, session, job_config):
            nonlocal before
            if case == "replaced":
                _comic(folder, path.name, mi=ID, ci="<Notes>Replacement</Notes>")
                before = path.read_bytes()
            if case == "shared":
                os.link(path, tmp_path / "shared.cbz")
            if case == "folder":
                owner = await session.get(Series, series.id)
                owner.path = str(tmp_path / "other")
                await session.commit()
            if case == "disabled":
                toggle = await session.scalar(
                    select(SystemConfig).where(SystemConfig.key == "metadata_sync_comics")
                )
                toggle.value = "false"
                await session.commit()
            return await super().build_job_context(session, job_config)

    report = await _run(factory, series.id, InterveningChange)
    assert report["counts"] == {"added": 1}
    assert report["sync"]["attention"] == 1
    async with factory() as session:
        record = (await session.scalars(select(LibraryFile))).one()
        assert record.issue_id == issue.id
        assert (await session.get(Issue, issue.id)).status == IssueStatus.OWNED
        details = await job_details(session, await session.get(UtilityJob, report["sync"]["id"]), 1)
        assert details["targets"][0]["issue_id"] == issue.id
        reason = details["targets"][0]["reason"]
        assert {"conflict": "Summary", "disabled": "turned off"}.get(case, "changed") in reason, (
            reason
        )
    assert path.read_bytes() == before
