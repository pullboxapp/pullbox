"""Queue the existing utility planners without granting approval to change the library."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete

from pullbox.core.exceptions import ValidationError
from pullbox.utilities import router
from pullbox.utilities.executors.mass_rename import MassRenameExecutor
from pullbox.utilities.history_cleanup import history_policies
from pullbox.utilities.job_outcomes import result_url
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.job_queue_scheduling import shared_reader
from pullbox.utilities.models import JobState, JobType, UtilityJob, UtilityJobItem
from pullbox.utilities.schemas import (
    JobCreateRequest,
    LibraryPermissionsPreviewRequest,
    MassRenamePreviewRequest,
)

pytestmark = pytest.mark.asyncio
USER = SimpleNamespace(id=17, username="Operator")


@pytest.fixture
def queue(identity_probe_db, monkeypatch):
    manager = JobQueueManager(identity_probe_db[1])
    for kind in JobType:
        manager.register_executor(kind, MassRenameExecutor)
    monkeypatch.setattr(router, "_queue_manager", manager)
    monkeypatch.setattr(router, "_schedule_dispatch", lambda _mgr: None)
    return manager


async def test_rename_snapshot_is_read_only_and_owned(queue, identity_probe_db, tmp_path):
    from pullbox.models.library import LibraryRoot

    async with identity_probe_db[1].begin() as db:
        db.add(LibraryRoot(name="Comics", path=str(tmp_path), enabled=True))
    from pullbox.utilities.utility_previews import open_snapshot

    factory = identity_probe_db[1]
    async with factory() as db:
        response = await router.mass_rename_preview(
            MassRenamePreviewRequest(target="files", scope="library"), USER, db, "respond-async"
        )
        assert response.status_code == 202
        key = json.loads(response.body)["job_id"]
        job = await db.get(UtilityJob, key)
        assert shared_reader(job)
        assert result_url(job) == f"/utilities/mass-rename?preview_run={key}"
        assert (await open_snapshot(db, USER.id, "rename", key)).status_code == 202
    await queue.dispatch_next()
    async with factory() as db:
        job = await db.get(UtilityJob, key)
        assert job.state == JobState.COMPLETED, job.error_message
        assert not (await history_policies(db, [job]))[key].can_rollback
        from pullbox.services.utility_operation_progress import build_utility_operation_update

        update = build_utility_operation_update(job)
        assert update.overall.unit == "pages"
        assert update.message == "Preview ready. No changes applied."
        assert update.detail_url == result_url(job)
        assert (await open_snapshot(db, 99, "rename", key)).status_code == 404
        assert (await open_snapshot(db, USER.id, "db-check", key)).status_code == 404
        result = await open_snapshot(db, USER.id, "rename", key)
        assert json.loads(result.body)["preview"]["item_count"] == 0
        with pytest.raises(ValueError, match="preview"):
            await queue.queue_rollback_job(db, key)


async def test_permissions_pages_saved_once_and_never_read_partial_results(
    queue, identity_probe_db, monkeypatch
):
    from pullbox.utilities import permission_plan
    from pullbox.utilities.utility_previews import open_snapshot

    factory = identity_probe_db[1]
    calls = []

    def scan(_config, _inventory):
        calls.append(1)
        return [
            dict(
                file_path=f"/test/{i}",
                target_kind="file",
                previous_mode="600",
                requested_mode="644",
            )
            for i in range(207)
        ]

    monkeypatch.setattr(permission_plan, "plan_items", scan)
    monkeypatch.setattr(permission_plan, "preview_token", lambda *_: "original")
    async with factory() as db:
        response = await router.library_permissions_preview(
            LibraryPermissionsPreviewRequest(scope="library"), USER, db, "respond-async"
        )
        key = json.loads(response.body)["job_id"]
        assert not calls
    from pullbox.utilities.job_queue_item_preparation import prepare_dispatch_items
    from pullbox.utilities.utility_previews import SnapshotExecutor

    async with factory.begin() as db:
        job = await db.get(UtilityJob, key)
        job.state = JobState.RUNNING
        config = json.loads(job.config)
    await prepare_dispatch_items(factory, job_id=key, executor=SnapshotExecutor(), config=config)
    assert calls == [1]
    async with factory.begin() as db:
        assert await queue.recover_interrupted_jobs(db) == 1
    async with factory.begin() as db:
        assert (await open_snapshot(db, USER.id, "permissions", key)).status_code == 202
        await queue.resume_job(db, key)
    await queue.dispatch_next()
    async with factory.begin() as db:
        for offset, count in [(0, 100), (200, 7), (100, 100)]:
            result = await open_snapshot(db, USER.id, "permissions", key, offset)
            page = json.loads(result.body)["preview"]
            assert page["item_count"] == 207 and len(page["items"]) == count
            assert page["items"][0]["name"] == str(offset)
            assert page["preview_token"] == "original"
        assert calls == [1]
        await db.execute(
            delete(UtilityJobItem).where(
                UtilityJobItem.job_id == key, UtilityJobItem.item_index == 1
            )
        )
        assert (await open_snapshot(db, USER.id, "permissions", key)).status_code == 409


async def test_untrusted_job_cannot_claim_a_preview(queue, identity_probe_db, monkeypatch):
    monkeypatch.setattr(queue, "create_job", AsyncMock(side_effect=AssertionError))
    async with identity_probe_db[1]() as db:
        with pytest.raises(ValidationError, match="preview"):
            await router.create_job(
                JobCreateRequest(
                    job_type=JobType.MASS_RENAME,
                    display_name="Untrusted",
                    config={"preview_kind": "rename", "mode": "preview", "preview_owner": USER.id},
                ),
                USER,
                db,
            )


@pytest.mark.parametrize("kind", ["languages", "publishers", "metadata-cache", "covers"])
async def test_analysis_reopens_without_rechecking_library(
    kind, queue, identity_probe_db, monkeypatch
):
    from pullbox.services import library_artwork
    from pullbox.utilities import report_previews
    from pullbox.utilities.executors.metadata_enrichment import EnrichmentExecutor

    queue.register_executor(JobType.METADATA_ENRICHMENT, EnrichmentExecutor)
    options = {}
    if kind == "covers":
        cover = library_artwork.Plan(sid=42, title="Stored", items=(), online=False)
        worker = SimpleNamespace(rebuild_preview=AsyncMock(return_value=cover))
        monkeypatch.setattr(library_artwork, "active_queue", lambda _: worker)
        options = {"series_id": 42, "online": False, "include_skipped": False}
    factory = identity_probe_db[1]
    async with factory.begin() as db:
        job = await report_previews.REPORTS[kind].enqueue(
            db, USER.id, USER.username, options=options
        )
        key = job.id
        assert result_url(job) == f"/utilities/analysis/{kind}/{key}"
    await queue.dispatch_next()
    monkeypatch.setattr(report_previews, "build", AsyncMock(side_effect=AssertionError))
    async with factory() as db:
        job = await db.get(UtilityJob, key)
        assert job.state == JobState.COMPLETED, job.error_message
        report = await report_previews.read(db, job)
        assert report == await report_previews.read(db, job)
        if kind == "covers":
            assert report.token == cover.token and report.sid == 42
            worker.rebuild_preview.assert_awaited_once()
        if kind == "metadata-cache":
            assert report.cache.rows[0].reuse is not None


async def test_cancel_cannot_rollback_an_analysis(queue, identity_probe_db):
    from pullbox.utilities.utility_previews import PLANS

    async with identity_probe_db[1].begin() as db:
        job = await PLANS["rename"].enqueue(db, USER.id, USER.username, options={})
        with pytest.raises(ValueError, match="preview"):
            await queue.cancel_job(db, job.id, rollback=True)
        assert job.state == JobState.QUEUED


async def test_specialized_workers_yield_before_opening_a_transaction(
    queue, identity_probe_db, monkeypatch
):
    from pullbox.services.library_artwork import CoverQueue
    from pullbox.services.locg_overviews import OverviewQueue
    from pullbox.services.series_provider_sync import SeriesSyncQueue

    factory = identity_probe_db[1]
    gate = AsyncMock()
    monkeypatch.setattr(queue.foreground, "checkpoint", gate)
    artwork = CoverQueue(factory, foreground=queue.foreground)
    overviews = OverviewQueue(factory, None, foreground=queue.foreground)
    series = SeriesSyncQueue(factory, queue, artwork, None)
    monkeypatch.setattr(series, "step", AsyncMock())
    await series._worker(22)
    gate.assert_awaited_once()
    await overviews.tick()
    assert gate.await_count == 2
    await artwork.drain()
    assert gate.await_count == 3


async def test_db_check_snapshots_bound_large_finding_sets(queue, identity_probe_db, monkeypatch):
    from pullbox.utilities import utility_previews
    from pullbox.utilities.schemas import DBCheckPreviewFinding, DBCheckPreviewResponse

    findings = [
        DBCheckPreviewFinding(
            finding_id=str(i),
            check_type="relationships",
            record_type="issue",
            description="Check",
            suggested_action="skip",
            allowed_actions=["skip"],
        )
        for i in range(235)
    ]
    report = DBCheckPreviewResponse(checks=["relationships"], finding_count=235, findings=findings)
    monkeypatch.setattr(utility_previews, "build", AsyncMock(return_value=report))
    factory = identity_probe_db[1]
    async with factory.begin() as db:
        job = await utility_previews.PLANS["db-check"].enqueue(
            db, USER.id, USER.username, options={}
        )
        key = job.id
    await queue.dispatch_next()
    async with factory() as db:
        job = await db.get(UtilityJob, key)
        assert job.state == JobState.COMPLETED
        assert job.total_items == 3
        result = await utility_previews.open_snapshot(db, USER.id, "db-check", key)
        assert json.loads(result.body)["preview"] == report.model_dump(mode="json")


async def test_unavailable_preview_never_runs_the_mutating_executor(
    queue, identity_probe_db, monkeypatch
):
    factory = identity_probe_db[1]
    generate = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(MassRenameExecutor, "generate_items", generate)
    async with factory.begin() as db:
        job = await queue.create_job(
            db,
            JobType.MASS_RENAME,
            "Old preview",
            {"preview_kind": "discontinued", "mode": "preview"},
            USER.username,
        )
        key = job.id
    await queue.dispatch_next()
    async with factory() as db:
        assert (await db.get(UtilityJob, key)).state == JobState.FAILED
        generate.assert_not_awaited()
