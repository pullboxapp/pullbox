"""Contracts for projecting utility jobs into shared activity progress."""

from __future__ import annotations

from pullbox.models.operation_progress import (
    OperationProgressState,
    OperationProgressTone,
    OperationProgressType,
    OperationProgressVisibility,
)
from pullbox.services.utility_operation_progress import build_utility_operation_update
from pullbox.utilities.models import JobState, JobType, UtilityJob, UtilityJobItem


def _job(
    *,
    state: JobState = JobState.RUNNING,
    job_type: JobType = JobType.MASS_RENAME,
    created_by: str | None = "admin",
) -> UtilityJob:
    return UtilityJob(
        id="utility-1",
        job_type=job_type,
        display_name="Rename library files",
        state=state,
        config="{}",
        total_items=10,
        completed_items=4,
        failed_items=1,
        skipped_items=1,
        warning_count=0,
        created_by=created_by,
    )


def test_running_utility_job_projects_truthful_overall_and_current_item() -> None:
    item = UtilityJobItem(
        id="item-7",
        job_id="utility-1",
        item_index=7,
        state="IN_PROGRESS",
        file_path="/comics/Batman/Batman 007.cbz",
        operation="rename",
    )

    update = build_utility_operation_update(_job(), current_item=item)

    assert update.operation_type is OperationProgressType.UTILITY
    assert update.state is OperationProgressState.RUNNING
    assert update.visibility is OperationProgressVisibility.PROMINENT
    assert update.overall.current == 6
    assert update.overall.total == 10
    assert update.item is not None
    assert update.item.key == "item-7"
    assert update.item.label == "Batman 007.cbz"
    assert update.item.measure.percent is None


def test_failed_utility_job_requires_attention() -> None:
    job = _job(state=JobState.FAILED)
    job.error_message = "Rename could not be completed"

    update = build_utility_operation_update(job)

    assert update.state is OperationProgressState.FAILED
    assert update.tone is OperationProgressTone.DANGER
    assert update.attention_required is True
    assert update.message == "Rename could not be completed"


def test_completed_utility_job_projects_complete_progress() -> None:
    job = _job(state=JobState.COMPLETED)
    job.completed_items = 9
    job.failed_items = 0

    update = build_utility_operation_update(job)

    assert update.state is OperationProgressState.COMPLETED
    assert update.tone is OperationProgressTone.SUCCESS
    assert update.overall.current == 10
    assert update.overall.percent == 100.0
    assert not update.attention_required


def test_partial_is_not_success_and_links_to_the_recorded_run() -> None:
    job = _job(state=JobState.COMPLETED)
    update = build_utility_operation_update(job)
    assert update.detail_snapshot["outcome"] == "partial"
    assert update.tone is OperationProgressTone.WARNING and update.attention_required
    assert update.overall.current == 6
    assert update.overall.percent == 60
    assert update.detail_url == "/utilities?tab=history&job_id=utility-1#utility-job-utility-1"
    assert "1 failed" in update.message


def test_only_actionable_metadata_warnings_stick() -> None:
    job = _job(state=JobState.COMPLETED, job_type=JobType.SERIES_METADATA_SYNC)
    job.failed_items = 0
    job.warning_count = 1
    job.config = '{"series_id":1,"phase":"finished","status_message":"Notice","notice_count":1}'
    notice = build_utility_operation_update(job)
    assert notice.tone is OperationProgressTone.WARNING and not notice.attention_required
    job.config = '{"series_id":1,"phase":"finished","status_message":"Review","match_count":1}'
    review = build_utility_operation_update(job)
    assert review.attention_required and review.detail_snapshot["outcome"] == "partial"
    assert "tab=history" in review.detail_url


def test_rollback_and_transition_states_are_not_success_or_resumable() -> None:
    for state in (JobState.ROLLED_BACK, JobState.PAUSING, JobState.CANCELLING):
        update = build_utility_operation_update(_job(state=state))
        assert update.detail_snapshot["outcome"] == state.lower()
        assert "resume" not in update.detail_snapshot["controls"]
        assert not update.attention_required and update.tone != OperationProgressTone.SUCCESS


def test_generic_job_controls_follow_the_worker_state() -> None:
    for state, actions in (
        (JobState.RUNNING, ["pause", "cancel"]),
        (JobState.PAUSED, ["resume", "cancel"]),
        (JobState.QUEUED, ["cancel"]),
        (JobState.CANCELLING, []),
    ):
        update = build_utility_operation_update(_job(state=state))
        assert update.detail_snapshot["controls"] == actions


def test_automatic_database_maintenance_is_quiet() -> None:
    update = build_utility_operation_update(
        _job(job_type=JobType.DB_CHECK_CLEANUP, created_by=None)
    )

    assert update.visibility is OperationProgressVisibility.QUIET
