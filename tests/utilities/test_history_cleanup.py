"""Recovery and activity boundaries for utility history cleanup."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.library_conversion import LibraryConversion
from pullbox.models.operation_progress import OperationProgress, OperationProgressType
from pullbox.services.operation_activity import acknowledge_operation
from pullbox.services.utility_operation_progress import project_utility_operation_progress
from pullbox.ui.utilities_routes import load_utility_history_context
from pullbox.utilities import router
from pullbox.utilities.models import JobState, JobType, UtilityJob, UtilityJobItem, UtilityJobLog

USER = SimpleNamespace(username="operator", id=1)


def _job(key, kind=JobType.FILE_METADATA, state=JobState.COMPLETED):
    return UtilityJob(id=key, job_type=kind, display_name=key, state=state, config="{}")


async def test_clear_preserves_recovery_but_not_routine_skips(db_session):
    rename = _job("rename", JobType.MASS_RENAME)
    review = _job("review")
    review.warning_count = 1
    routine = _job("routine", JobType.METADATA_ENRICHMENT)
    routine.skipped_items = routine.warning_count = 2
    db_session.add_all([rename, review, routine])
    await db_session.flush()
    for job in [rename, review, routine]:
        db_session.add(UtilityJobLog(job_id=job.id, message="log"))
        db_session.add(
            UtilityJobItem(
                id=job.id, job_id=job.id, item_index=0, state="COMPLETED", operation="work"
            )
        )
        await project_utility_operation_progress(db_session, job)
    await db_session.flush()
    activity = await db_session.scalar(
        select(OperationProgress).where(OperationProgress.operation_key == "review")
    )
    await acknowledge_operation(db_session, activity.id)
    assert await router.clear_history(USER, db_session) == {"deleted": 1}
    for column in (
        UtilityJob.id,
        UtilityJobItem.job_id,
        UtilityJobLog.job_id,
        OperationProgress.operation_key,
    ):
        assert set(await db_session.scalars(select(column))) == {"rename", "review"}
    rows = (await load_utility_history_context(db_session))["history_jobs"]
    assert {row["id"] for row in rows if row["can_rollback"]} == {"rename"}
    assert all(row["history_protection"] for row in rows)


async def test_clear_removes_only_matching_utility_activity_transactionally(db_session):
    job = _job("old")
    other = _job("other")
    db_session.add(job)
    await db_session.flush()
    await project_utility_operation_progress(db_session, job)
    await project_utility_operation_progress(db_session, other)
    await db_session.flush()
    foreign = await db_session.scalar(
        select(OperationProgress).where(OperationProgress.operation_key == "other")
    )
    foreign.operation_type = OperationProgressType.DOWNLOAD
    foreign.operation_key = job.id
    await db_session.flush()
    async with db_session.begin_nested() as nested:
        assert await router.clear_history(USER, db_session) == {"deleted": 1}
        assert list(await db_session.scalars(select(OperationProgress.operation_type))) == [
            "download"
        ]
        await nested.rollback()
    assert len(list(await db_session.scalars(select(OperationProgress.id)))) == 2
    assert await db_session.get(UtilityJob, "old")


async def test_individual_discard_requires_current_preview_and_same_operator(db_session):
    job = _job("parent", JobType.MASS_RENAME)
    db_session.add(job)
    await db_session.flush()
    receipt = UtilityJobItem(
        id="original", job_id=job.id, operation="rename", state="COMPLETED", item_index=0
    )
    db_session.add(receipt)
    await db_session.flush()
    with pytest.raises(ValidationError, match="confirm"):
        await router.delete_job(job.id, USER, db_session)
    preview = await router.preview_history(USER, db_session, job_id=job.id)
    assert preview["protected"] == 1 and preview["confirmation"]
    with pytest.raises(ValidationError, match="preview"):
        await router.delete_job(job.id, SimpleNamespace(id=2), db_session, preview["confirmation"])
    receipt.after_state = '{"new_path":"elsewhere"}'
    await db_session.flush()
    with pytest.raises(ValidationError, match="preview"):
        await router.delete_job(job.id, USER, db_session, preview["confirmation"])
    preview = await router.preview_history(USER, db_session, job_id=job.id)
    await router.delete_job(job.id, USER, db_session, preview["confirmation"])
    assert not list(await db_session.scalars(select(UtilityJobItem.id)))


async def test_new_rollback_blocks_parent_even_after_preview(db_session):
    parent = _job("original", JobType.MASS_RENAME)
    db_session.add(parent)
    await db_session.flush()
    preview = await router.preview_history(USER, db_session, job_id=parent.id)
    child = _job("rollback", JobType.ROLLBACK, JobState.PAUSED)
    child.parent_job_id = parent.id
    db_session.add(child)
    await db_session.flush()
    assert await router.clear_history(USER, db_session) == {"deleted": 0}
    with pytest.raises(ValidationError, match="rollback"):
        await router.delete_job(parent.id, USER, db_session, preview["confirmation"])
    row = (await load_utility_history_context(db_session))["history_jobs"][0]
    assert row["deletion_blocked"] and not row["can_rollback"]
    await db_session.refresh(child)
    assert child.parent_job_id == parent.id


async def test_unfinished_writes_are_not_discardable(db_session):
    db_session.add_all([_job("file"), _job("convert", JobType.FILE_CONVERT), _job("interrupted")])
    await db_session.flush()
    db_session.add_all(
        [
            ArchiveMetadataPublication(
                operation_id="archive",
                active_path_key="reserved",
                plan_json='{"metadata_job_id":"file"}',
            ),
            LibraryConversion(operation_id="abc-def", active=True, plan_json="{}"),
            UtilityJobItem(
                id="abcdef", job_id="convert", operation="convert", item_index=0, state="COMPLETED"
            ),
            UtilityJobItem(
                id="other",
                job_id="interrupted",
                operation="write",
                item_index=0,
                state="IN_PROGRESS",
            ),
        ]
    )
    await db_session.flush()
    assert await router.clear_history(USER, db_session) == {"deleted": 0}
    for key in ("file", "convert", "interrupted"):
        with pytest.raises(ValidationError, match="recovery"):
            await router.delete_job(key, USER, db_session)


async def test_clear_rechecks_preview_scope(db_session):
    db_session.add(_job("one"))
    await db_session.flush()
    preview = await router.preview_history(USER, db_session)
    db_session.add(_job("two"))
    await db_session.flush()
    with pytest.raises(ValidationError, match="preview"):
        await router.clear_history(USER, db_session, preview["confirmation"])
    assert set(await db_session.scalars(select(UtilityJob.id))) == {"one", "two"}


async def test_restart_repairs_only_live_or_orphaned_activity(db_session):
    from pullbox.services.utility_operation_progress import reconcile_utility_activity

    missing = _job("missing", state=JobState.PAUSED)
    done = _job("done", state=JobState.RUNNING)
    dismissed = _job("dismissed", state=JobState.FAILED)
    db_session.add_all([missing, done, dismissed, _job("quiet")])
    await db_session.flush()
    for job in (done, dismissed, _job("orphan"), _job("standalone")):
        await project_utility_operation_progress(db_session, job)
    await db_session.flush()
    rows = {r.operation_key: r for r in await db_session.scalars(select(OperationProgress))}
    await acknowledge_operation(db_session, rows["dismissed"].id)
    rows["standalone"].detail_snapshot = {"source": "release_refresh"}
    done.state = JobState.COMPLETED
    done.completed_at = "2025-02-03T15:31:43Z"
    await db_session.flush()
    await reconcile_utility_activity(db_session)
    await reconcile_utility_activity(db_session)
    await db_session.flush()
    saved = {r.operation_key: r for r in await db_session.scalars(select(OperationProgress))}
    assert set(saved) == {"missing", "done", "dismissed", "standalone"}
    assert saved["missing"].state == "paused"
    assert saved["done"].state == "completed" and "tab=history" in saved["done"].detail_url
    assert saved["dismissed"].acknowledged_at
    assert saved["done"].completed_at.isoformat() == "2025-02-03T15:31:43+00:00"


async def test_held_job_never_loses_the_restore_notice(db_session):
    from pullbox.services.utility_operation_progress import reconcile_utility_activity

    held = _job("held", state=JobState.PAUSED)
    held.error_message = "Held after database restore. Check the current files."
    db_session.add(held)
    await db_session.flush()
    await project_utility_operation_progress(db_session, held)
    await db_session.flush()
    op = (await db_session.scalars(select(OperationProgress))).one()
    op.attention_required = True
    held.state = JobState.FAILED
    await db_session.flush()
    await reconcile_utility_activity(db_session)
    assert await router.clear_history(USER, db_session) == {"deleted": 0}
    await db_session.refresh(op)
    assert op.state == "paused" and op.attention_required
    assert op.message == held.error_message


async def test_interrupted_cancellation_retains_evidence_without_replaying_it(db_session):
    from pullbox.utilities.job_queue import JobQueueManager

    interrupted = _job("write", state=JobState.CANCELLING)
    db_session.add_all([interrupted, _job("ordinary", state=JobState.CANCELLED)])
    await db_session.flush()
    db_session.add(
        UtilityJobItem(
            id="open", job_id=interrupted.id, operation="write", item_index=0, state="IN_PROGRESS"
        )
    )
    await db_session.flush()
    assert await JobQueueManager(None).recover_interrupted_jobs(db_session) == 1
    assert await router.clear_history(USER, db_session) == {"deleted": 1}
    assert list(await db_session.scalars(select(UtilityJob.id))) == ["write"]
    assert await db_session.scalar(select(UtilityJobItem.state)) == "PENDING"
    assert await db_session.scalar(select(UtilityJobLog.id).where(UtilityJobLog.item_id == "open"))
