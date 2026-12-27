"""A restored queue is evidence of historical work, not permission to repeat it."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.import_job import ImportJob, ImportJobStatus, ImportSourceType
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcResolutionState,
    StoryArcSourceKind,
)
from pullbox.services import restore_recovery_service as recovery
from pullbox.services.direct_acquisition_recovery import load_due_retry_acquisitions
from pullbox.tasks.direct_acquisition_task import DirectAcquisitionRunner
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobState, JobType, UtilityJob
from tests.unit.test_direct_acquisition_runner import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    _CompletingExecutor,
)
from tests.unit.test_direct_acquisition_runner import (
    session_factory as session_factory,
)
from tests.utilities.test_job_queue import StubExecutor, _make_job


@pytest.fixture
def factory(session_factory, monkeypatch):
    monkeypatch.setattr("pullbox.database.get_session_factory", lambda: session_factory)
    return session_factory


async def test_restore_holds_work_before_dispatch_and_only_once(factory, tmp_path):
    async with factory.begin() as db:
        direct = await db.get(DirectAcquisitionAttempt, 1)
        direct.state = DirectAcquisitionState.RETRY_PENDING
        db.add_all(
            [
                _make_job("waiting", config='{"count":1}'),
                _make_job("active", state=JobState.RUNNING, queue_position=None),
                _make_job("finished", state=JobState.COMPLETED, queue_position=None),
                ImportJob(
                    source_type=ImportSourceType.FILESYSTEM,
                    source_path="/old",
                    status=ImportJobStatus.IMPORTING,
                ),
            ]
        )
        for state in [DownloadState.RETRY_PENDING, DownloadState.COMPLETED, DownloadState.IMPORTED]:
            client = DownloadClientType.SABNZBD
            db.add(
                DownloadHistory(
                    issue_id=1,
                    download_url="https://example.invalid/",
                    title=state.value,
                    download_client=client,
                    protocol=client.acquisition_protocol,
                    state=state,
                )
            )
    recovery.mark_restore_recovery_pending("backup.zip", data_dir=tmp_path)
    assert await recovery.prepare_restore_recovery(factory, data_dir=tmp_path)
    async with factory.begin() as db:
        db.add(_make_job("new", config='{"count":1}'))
    # The review was interrupted before the marker was removed.
    assert await recovery.prepare_restore_recovery(factory, data_dir=tmp_path)
    executor = _CompletingExecutor()
    direct_runner = DirectAcquisitionRunner(factory, executor=executor)
    assert await direct_runner.recover_and_dispatch() == 0
    assert await direct_runner.dispatch_due_retries() == 0
    await direct_runner.aclose()
    assert not executor.artifact_ids
    mgr = JobQueueManager(factory)
    mgr.register_executor(JobType.FILE_CONVERT, StubExecutor)
    await mgr.recover_and_dispatch()
    async with factory() as db:
        assert not await load_due_retry_acquisitions(db, now=datetime.now(UTC))
        jobs = dict((await db.execute(select(UtilityJob.id, UtilityJob.state))).all())
        assert jobs == {
            "waiting": "PAUSED",
            "active": "PAUSED",
            "finished": "COMPLETED",
            "new": "COMPLETED",
        }
        job = await db.scalar(select(ImportJob))
        assert job.status == ImportJobStatus.PAUSED
        assert job.progress_snapshot["pause_reason"] == "restored_backup"
        assert list(
            await db.scalars(select(DownloadHistory.state).order_by(DownloadHistory.id))
        ) == [DownloadState.PAUSED, DownloadState.PAUSED, DownloadState.IMPORTED]
    report = await recovery.run_restore_recovery_if_pending(data_dir=tmp_path)
    assert report["status"] == "attention"
    assert report["held"]["utilities"] == 2
    assert report["held"]["direct"] == 1
    assert not await recovery.prepare_restore_recovery(factory, data_dir=tmp_path)
    from pullbox.tasks.download_monitor_read import load_monitor_poll_items

    async with factory.begin() as db:
        db.add(
            DownloadHistory(
                issue_id=1,
                download_url="https://example.invalid/paused",
                title="client pause",
                download_client=client,
                protocol=client.acquisition_protocol,
                state=DownloadState.PAUSED,
            )
        )
    async with factory() as db:
        result = await load_monitor_poll_items(
            db, build_download_registry=AsyncMock(return_value=object())
        )
        assert [item["title"] for item in result.poll_items] == ["client pause"]


async def test_restored_failed_download_cannot_reenter_postprocessing(factory, tmp_path):
    from pullbox.tasks.download_recovery import _recover_orphaned_downloads

    def failure(name):
        client = DownloadClientType.SABNZBD
        return DownloadHistory(
            issue_id=1,
            download_url="https://example.invalid/" + name,
            title=name,
            download_client=client,
            protocol=client.acquisition_protocol,
            state=DownloadState.FAILED,
            error_message="Input/output error",
        )

    async with factory.begin() as db:
        db.add(failure("old"))
    recovery.mark_restore_recovery_pending("archive.zip", data_dir=tmp_path)
    await recovery.prepare_restore_recovery(factory, data_dir=tmp_path)
    async with factory.begin() as db:
        db.add(failure("new"))
        await db.flush()
        await _recover_orphaned_downloads(db)
        await db.flush()
        assert list(
            await db.scalars(select(DownloadHistory.state).order_by(DownloadHistory.id))
        ) == [DownloadState.FAILED, DownloadState.COMPLETED]


async def test_restore_reconciliation_is_report_only(factory, tmp_path, monkeypatch):
    for name in (
        "pullbox.tasks.cover_backfill_task.backfill_series_covers",
        "pullbox.tasks.metadata_task.sync_new_issues",
        "pullbox.tasks.metadata_task.refresh_metadata",
    ):
        monkeypatch.setattr(
            name, AsyncMock(side_effect=AssertionError("unexpected provider request"))
        )
    folder = tmp_path.resolve() / "library"
    folder.mkdir()
    payload = b"original"
    digest = hashlib.sha256(payload).hexdigest()
    async with factory.begin() as db:
        root = LibraryRoot(name="Test", path=str(folder))
        db.add(root)
        await db.flush()
        for index, name in enumerate(["exact", "changed", "missing", "unknown", "linked"]):
            path = folder / f"{name}.cbz"
            if name == "linked":
                path.symlink_to(folder / "exact.cbz")
            elif name != "missing":
                path.write_bytes(b"modified" if name == "changed" else payload)
            db.add(
                LibraryFile(
                    library_root_id=root.id,
                    file_path=str(path),
                    file_name=path.name,
                    file_format=FileFormat.CBZ,
                    file_size=len(payload),
                    page_count=2,
                    issue_id=1 if not index else None,
                    file_modified_at=datetime.now(UTC),
                    file_hash=digest if name != "unknown" else None,
                )
            )
        db.add(StoryArc(id=1, name="Arc"))
        await db.flush()
        db.add(
            IssueStoryArc(
                story_arc_id=1,
                source_kind=StoryArcSourceKind.PROVIDER,
                source_arc_id="10",
                source_series_id="900001",
                source_issue_id="900002",
                resolution_state=StoryArcResolutionState.RESOLVED,
                sequence_number=1,
                source_ordinal=1,
            )
        )
    recovery.mark_restore_recovery_pending("copy.zip", data_dir=tmp_path)
    await recovery.prepare_restore_recovery(factory, data_dir=tmp_path)
    report = await recovery.run_restore_recovery_if_pending(data_dir=tmp_path)
    assert report["status"] == "attention"
    assert report["files"]["verified"] == 1
    assert report["files"]["changed"] == 1
    assert report["files"]["missing"] == 1
    assert report["files"]["unverified"] == 1
    assert report["files"]["unavailable"] == 1
    assert report["chapters"]["exact"] == 1
    async with factory() as db:
        assert (await db.scalar(select(IssueStoryArc))).issue_id is None
        assert (
            await db.scalar(select(LibraryFile).where(LibraryFile.file_name == "unknown.cbz"))
        ).file_hash is None
    assert (folder / "changed.cbz").read_bytes() == b"modified"
    assert not (folder / "missing.cbz").exists()
    assert (folder / "linked.cbz").is_symlink()
    assert not recovery.has_pending_restore_recovery(data_dir=tmp_path)


async def test_restore_quarantines_provider_timers_and_background_queues(factory, tmp_path):
    from datetime import timedelta

    from pullbox.models.metadata_series_retry import MetadataSeriesRetry
    from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
    from pullbox.services.metadata_series_retry import retry_candidates, retry_deadline
    from pullbox.services.wanted_search_sweep import (
        WantedSearchSweepState,
        load_wanted_search_sweep,
        save_wanted_search_sweep,
    )

    now = datetime.now(UTC)
    async with factory.begin() as db:
        for provider, kind in [
            ("artwork", "library-artwork-v1"),
            ("library", "series-provider-sync-v1"),
            ("other", "unrelated"),
        ]:
            db.add(
                Entry(
                    provider_name=provider,
                    cache_kind=kind,
                    cache_key="1",
                    request={"active": True},
                    payload={"progress": {"checked": 3}},
                    fetched_at=now,
                    expires_at=now + timedelta(days=1),
                )
            )
        await save_wanted_search_sweep(
            db,
            WantedSearchSweepState(
                state="waiting",
                trigger_type="manual",
                started_at=now,
                total_targets=1,
                pending_issue_ids=[1],
                next_batch_at=now,
            ),
        )
        db.add(
            MetadataSeriesRetry(
                task_id="refresh_metadata",
                series_id=1,
                source="comicvine_api",
                config_key="old",
                status="timeout",
                retry_at=now,
            )
        )
    async with factory() as db:
        assert await retry_candidates(db, "refresh_metadata", [], limit=10) == [1]
    recovery.mark_restore_recovery_pending("scheduled.zip", data_dir=tmp_path)
    await recovery.prepare_restore_recovery(factory, data_dir=tmp_path)
    async with factory.begin() as db:
        assert not await retry_candidates(db, "refresh_metadata", [], limit=10)
        assert await retry_deadline(db, "refresh_metadata", []) is None
        assert (await load_wanted_search_sweep(db)).state == "failed"
        entries = {row.provider_name: row for row in await db.scalars(select(Entry))}
        assert entries["artwork"].payload["paused"]
        assert entries["library"].payload["progress"] == {"checked": 3, "paused": True}
        assert entries["other"].request["active"]
        assert not entries["library"].request["active"]
        assert not entries["artwork"].request["active"]
        db.add(
            MetadataSeriesRetry(
                task_id="refresh_metadata",
                series_id=1,
                source="metron_api",
                config_key="new",
                status="timeout",
                retry_at=now,
            )
        )
    async with factory() as db:
        assert await retry_candidates(db, "refresh_metadata", [], limit=10) == [1]


async def test_restore_preserves_historical_files_and_holds_only_runnable_enrichment(
    factory, tmp_path
):
    from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportedSeries
    from pullbox.services.import_comicinfo_enrichment import _load_pending_import_job_ids

    async with factory.begin() as db:
        for i, status in enumerate(
            (ImportJobStatus.CANCELLED, ImportJobStatus.ROLLED_BACK, ImportJobStatus.COMPLETED), 1
        ):
            db.add(
                ImportJob(
                    id=i, source_type=ImportSourceType.FILESYSTEM, source_path="/old", status=status
                )
            )
            await db.flush()
            db.add(ImportedSeries(id=i, import_job_id=i, raw_series_name="Example"))
            await db.flush()
            db.add(
                ImportedFile(
                    id=i,
                    import_job_id=i,
                    import_series_id=i,
                    file_format="cbz",
                    file_name="test.cbz",
                    file_path="/old/test.cbz",
                    status=ImportedFileStatus.IMPORTED if i == 3 else ImportedFileStatus.MATCHED,
                    diagnostics={"comicinfo_enrichment": {"status": "pending"}},
                )
            )
    assert await _load_pending_import_job_ids(factory) == [3]
    recovery.mark_restore_recovery_pending("archive.zip", data_dir=tmp_path)
    await recovery.prepare_restore_recovery(factory, data_dir=tmp_path)
    assert not await _load_pending_import_job_ids(factory)
    async with factory() as db:
        assert [
            file.diagnostics["comicinfo_enrichment"]["status"]
            for file in await db.scalars(select(ImportedFile).order_by(ImportedFile.id))
        ] == ["pending", "pending", "failed"]


async def test_restore_retains_active_file_reservations_without_running_them(
    factory, tmp_path, monkeypatch
):
    from uuid import uuid4

    from pullbox.models.archive_metadata_publication import (
        ArchiveMetadataPublication,
        PublicationState,
    )
    from pullbox.models.library_conversion import LibraryConversion
    from pullbox.models.library_removal import LibraryRemoval
    from pullbox.services import (
        issue_file_metadata_recovery,
        library_conversion_recovery,
        library_removal,
    )

    async with factory.begin() as db:
        db.add(LibraryConversion(operation_id=str(uuid4()), plan_json="{}", state="registered"))
        db.add(LibraryRemoval(operation_id=str(uuid4()), plan_json="{}", state="detached"))
        db.add(
            ArchiveMetadataPublication(
                operation_id=str(uuid4()),
                plan_json="{}",
                active_path_key="a" * 64,
                state=PublicationState.PUBLISHED,
            )
        )
    recovery.mark_restore_recovery_pending("archive.zip", data_dir=tmp_path)
    await recovery.prepare_restore_recovery(factory, data_dir=tmp_path)
    await recovery.run_restore_recovery_if_pending(data_dir=tmp_path)
    load = AsyncMock(side_effect=AssertionError("historical receipt admitted"))
    monkeypatch.setattr(issue_file_metadata_recovery, "load_archive_publication", load)
    await issue_file_metadata_recovery.recover_file_metadata_jobs(factory)
    load.assert_not_called()
    async with factory() as db:
        assert await library_removal.recover_library_removals(db) == 0
        assert await library_conversion_recovery.recover_library_conversions(db) == 0
        for model in (LibraryConversion, LibraryRemoval):
            row = await db.scalar(select(model))
            assert row.active and row.state == "review"
        publication = await db.scalar(select(ArchiveMetadataPublication))
        assert (
            publication.active_path_key == "a" * 64 and publication.state == PublicationState.REVIEW
        )
