"""Qualify the shared Background Activity, Queue and History lifecycle."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.models.operation_progress import OperationProgress
from pullbox.schemas.series_metadata_links import LookupFailure, SeriesSyncStatus
from pullbox.services.operation_activity import acknowledge_operation, list_operation_activity
from pullbox.services.series_sync_jobs import project_sync
from pullbox.services.utility_operation_progress import (
    project_utility_operation_progress,
    reconcile_utility_activity,
)
from pullbox.ui.metadata_job_details import metadata_exceptions
from pullbox.ui.utilities_routes import load_utility_history_context
from pullbox.utilities import router
from pullbox.utilities.job_responses import active_queue
from pullbox.utilities.models import JobState, JobType, UtilityJob, UtilityJobItem, UtilityJobLog
from tests.integration.metadata_identity.test_export_qualification import _output, _queue, _submit

_OPERATOR = SimpleNamespace(id=42, username="operator")


async def test_sync_wait_pause_review_and_dismissal_survive_new_sessions(identity_probe_db):
    _, factory, _ = identity_probe_db
    run = SeriesSyncStatus(run_id="a" * 32, phase="issues", done=1, total=4, waiting=True)
    run.wait_reason = "Metron rate limit"
    due = datetime.now(UTC) + timedelta(hours=1)
    for paused in (False, True, False):
        run.paused = paused
        async with factory.begin() as db:
            await project_sync(
                db, 7, run, "operator", started=True, resume_at=due, wait_provider="Metron"
            )
        async with factory() as db:
            queue = await active_queue(db)
            activity = await list_operation_activity(db)
            (job,) = queue.jobs
            (entry,) = activity.operations
            assert job.id == run.run_id == entry.operation_key
            assert job.processed_items == entry.overall_current == 1
            assert job.progress_pct == entry.overall_percent == 25
            assert not entry.attention_required
            assert (
                job.controls
                == entry.detail_snapshot["controls"]
                == ["resume" if paused else "pause", "cancel"]
            )
            assert (
                job.resume_at
                == entry.detail_snapshot["resume_at"]
                == (None if paused else due.isoformat())
            )
            assert queue.stats.paused == int(paused)
            assert activity.spinner_count == int(not paused)
            assert (await load_utility_history_context(db))["total_history_jobs"] == 0

    run.phase, run.waiting, run.wait_reason, run.done = "finished", False, None, 4
    # Two providers failed for the same issue. The issue counts once, not twice.
    run.failures = [
        LookupFailure(
            issue_id=17,
            number="3",
            provider=provider,
            code="timeout",
            retryable=True,
            message=f"{provider} timed out.",
        )
        for provider in ("Metron", "GCD API")
    ]
    async with factory.begin() as db:
        await project_sync(db, 7, run, "operator", started=True, resume_at=None, wait_provider=None)
    async with factory.begin() as db:
        assert not (await active_queue(db)).jobs
        expired = datetime.now(UTC) + timedelta(days=1)
        activity = await list_operation_activity(db, now=expired)
        (entry,) = activity.operations
        assert activity.attention_count == 1 and not activity.spinner_count
        assert (
            entry.detail_url
            == f"/utilities?tab=history&job_id={run.run_id}#utility-job-{run.run_id}"
        )
        assert entry.detail_snapshot["controls"] == []
        assert entry.detail_snapshot["outcome"] == "partial"
        assert entry.detail_snapshot["failed_items"] == 1
        await acknowledge_operation(db, entry.id)
    async with factory.begin() as db:
        await reconcile_utility_activity(db)
        assert not (await list_operation_activity(db)).operations
        assert await router.clear_history(_OPERATOR, db) == {"deleted": 0}
        history = await load_utility_history_context(db, status="partial")
        (row,) = history["history_jobs"]
        assert row["id"] == run.run_id and row["processed_items"] == 4
        assert row["history_protection"] and not row["can_rollback"]
        details = await metadata_exceptions(db, await db.get(UtilityJob, run.run_id))
        assert {item["issue_id"] for item in details["rows"]} == {17}
        assert len(details["rows"]) == 2


async def test_bulk_preview_rechecks_all_pages_and_preserves_receipts(identity_probe_db):
    _, factory, _ = identity_probe_db
    jobs = [
        UtilityJob(
            id=f"{index:032x}",
            display_name="Same title",
            job_type=JobType.FILE_METADATA,
            state=JobState.COMPLETED,
            completed_at="2026-01-01T00:00:00Z",
        )
        for index in range(254)
    ]
    first, second, stale, live = jobs[249], jobs[250], jobs[251], jobs[-1]
    first.warning_count = 1
    second.failed_items = 1
    live.state = JobState.PAUSED
    live.completed_at = None
    async with factory.begin() as db:
        db.add_all(jobs)
        await db.flush()
        for job in (jobs[0], first, second, stale, live):
            db.add(UtilityJobLog(job_id=job.id, message="Keep with owner"))
            db.add(
                UtilityJobItem(
                    id=job.id,
                    job_id=job.id,
                    item_index=0,
                    operation="write",
                    state="PENDING" if job is live else "COMPLETED",
                )
            )
            await project_utility_operation_progress(db, job)
    async with factory() as db:
        preview = await router.preview_history(_OPERATOR, db)
        assert preview["selected"] == 251 and preview["protected"] == 2
        history = await load_utility_history_context(db, job_id=jobs[0].id)
        assert history["page"] == 11 and history["focus_job_id"] == jobs[0].id
    async with factory.begin() as db:
        changed = await db.get(UtilityJob, stale.id)
        changed.warning_count = 1
        await project_utility_operation_progress(db, changed)
    async with factory.begin() as db:
        with pytest.raises(ValidationError, match="preview"):
            await router.clear_history(_OPERATOR, db, preview["confirmation"])
        assert len((await db.scalars(select(UtilityJob.id))).all()) == 254
        current = await router.preview_history(_OPERATOR, db)
        assert current["selected"] == 250 and current["protected"] == 3
        assert await router.clear_history(_OPERATOR, db, current["confirmation"]) == {
            "deleted": 250
        }
    async with factory.begin() as db:
        await reconcile_utility_activity(db)
        expected = {first.id, second.id, stale.id, live.id}
        for key in (
            UtilityJob.id,
            UtilityJobItem.job_id,
            UtilityJobLog.job_id,
            OperationProgress.operation_key,
        ):
            assert set(await db.scalars(select(key))) == expected
        assert (await active_queue(db)).jobs[0].id == live.id
        assert await router.clear_history(_OPERATOR, db) == {"deleted": 0}


async def test_cleanup_during_export_rollback_then_restart(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    folder = tmp_path.resolve() / "exports"
    original = await _submit(factory, folder, "json")
    manager = _queue(factory)
    await manager.dispatch_next()
    path = await _output(factory, original, folder, 0, ["series_title"])
    async with factory() as db:
        plan = await router.preview_history(_OPERATOR, db, job_id=original.id)
        assert plan["protected"] == 1
    async with factory.begin() as db:
        child = await manager.queue_rollback_job(db, original.id)
    async with factory.begin() as db:
        with pytest.raises(ValidationError, match="rollback"):
            await router.delete_job(original.id, _OPERATOR, db, plan["confirmation"])
        assert await router.clear_history(_OPERATOR, db) == {"deleted": 0}
        assert path.is_file()
        assert (await active_queue(db)).jobs[0].id == child.id
    await _queue(factory).recover_and_dispatch()
    assert not path.exists()
    async with factory.begin() as db:
        history = await load_utility_history_context(db)
        assert {row["id"]: row["outcome"] for row in history["history_jobs"]} == {
            original.id: "rolled_back",
            child.id: "completed",
        }
        assert not any(row["can_rollback"] for row in history["history_jobs"])
        assert await router.clear_history(_OPERATOR, db) == {"deleted": 2}
    await _queue(factory).recover_and_dispatch()
    async with factory() as db:
        assert not (await list_operation_activity(db)).operations
        assert not (await active_queue(db)).jobs
        assert (await load_utility_history_context(db, job_id=original.id))["job_missing"]
        assert not path.exists()
