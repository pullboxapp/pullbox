"""Compare the live queue and exact history navigation with persisted utility records."""

from sqlalchemy import select

from pullbox.models.operation_progress import OperationProgress
from pullbox.services.operation_activity import acknowledge_operation, list_operation_activity
from pullbox.services.utility_operation_progress import project_utility_operation_progress
from pullbox.ui.metadata_job_details import metadata_exceptions
from pullbox.ui.utilities_routes import load_utility_history_context, load_utility_queue_snapshot
from pullbox.utilities.models import JobState, JobType, UtilityJob, UtilityJobItem


def _run(key: str, state: JobState = JobState.COMPLETED) -> UtilityJob:
    return UtilityJob(
        id=key,
        state=state,
        job_type=JobType.FILE_METADATA,
        display_name=key,
        created_at="2026-01-01T00:00:00Z",
        config="{}",
    )


async def test_old_active_jobs_and_exact_history_page(db_session):
    old = _run("old", JobState.PAUSED)
    old.created_at = "2025-01-01T00:00:00Z"
    target = _run("target")
    target.created_at = "2025-02-01T00:00:00Z"
    db_session.add_all([old, target, *(_run(str(i)) for i in range(59))])
    await db_session.flush()
    jobs, stats = await load_utility_queue_snapshot(db_session)
    assert [j["id"] for j in jobs] == ["old"]
    assert jobs[0]["controls"] == ["resume", "cancel"]
    assert stats["paused"] == 1 and stats["total_completed"] == 60
    history = await load_utility_history_context(db_session, job_id="target")
    assert history["page"] == 3 and history["focus_job_id"] == target.id
    assert target.id in {j["id"] for j in history["history_jobs"]}
    missing = await load_utility_history_context(db_session, job_id="deleted")
    assert not missing["focus_job_id"] and missing["job_missing"]


async def test_legacy_file_item_exceptions_are_paged_and_run_specific(db_session):
    job = _run("old")
    job.warning_count = job.skipped_items = 21
    db_session.add_all([job, _run("other")])
    await db_session.flush()
    for index in range(22):
        db_session.add(
            UtilityJobItem(
                id=str(index),
                job_id="old" if index < 21 else "other",
                item_index=index,
                state="SKIPPED",
                operation="write",
                warning_message=f"Review field {index}",
                before_state='{"issue_id":42,"review_key":"private-data"}',
            )
        )
    await db_session.flush()
    first = await metadata_exceptions(db_session, job)
    last = await metadata_exceptions(db_session, job, 2)
    assert first["more"] and len(first["rows"]) == 20
    assert not last["more"] and len(last["rows"]) == 1
    assert "Review field 20" in last["rows"][0]["message"]
    assert last["rows"][0]["issue_id"] == 42
    assert "private-data" not in str(first)


async def test_legacy_series_exceptions_use_the_saved_target_not_the_file_index(db_session):
    job = _run("legacy-series")
    job.config = '{"series_propagation":{"targets":[{"issue_id":1},{"issue_id":8,"label":"#8"}]}}'
    job.failed_items = 1
    db_session.add(job)
    await db_session.flush()
    db_session.add(
        UtilityJobItem(
            id="wrong-order",
            job_id=job.id,
            item_index=0,
            operation="series_propagation",
            state="FAILED",
            before_state='{"target_index":1}',
            error_message="Check the file.",
        )
    )
    await db_session.flush()
    details = await metadata_exceptions(db_session, job)
    assert details["rows"][0]["issue_id"] == 8
    assert details["rows"][0]["message"] == "#8: Check the file."


async def test_rescan_review_is_visible_and_dismissal_does_not_change_history(db_session):
    job = _run("rescan")
    job.job_type = JobType.SERIES_RESCAN
    job.config = '{"series_id":9}'
    job.warning_count = job.completed_items = 1
    job.total_items = 2
    db_session.add(job)
    await db_session.flush()
    db_session.add(
        UtilityJobItem(
            id="review",
            job_id=job.id,
            item_index=0,
            operation="scan",
            state="COMPLETED",
            warning_message="Verify the binding.",
            after_state='{"outcome":"review"}',
        )
    )
    await project_utility_operation_progress(db_session, job)
    await db_session.flush()
    operation = (await db_session.scalars(select(OperationProgress))).one()
    assert operation.attention_required and operation.overall_current == 1
    assert operation.overall_percent == 50
    await acknowledge_operation(db_session, operation.id)
    await project_utility_operation_progress(db_session, job)
    await db_session.flush()
    assert (await list_operation_activity(db_session)).total_count == 0
    history = await load_utility_history_context(db_session, status="partial")
    assert history["total_history_jobs"] == 1
    assert history["history_jobs"][0]["result_url"] == "/series/9?rescan=rescan"
    details = await metadata_exceptions(db_session, job)
    assert "Verify the binding" in details["rows"][0]["message"]
