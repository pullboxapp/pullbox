"""Import workspace history context helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import ColumnElement, String, case, cast, func, or_, select

from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportFileHandlingMode,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportJobStatus,
    ImportSeriesStatus,
)
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, LibraryFileStorageMode
from pullbox.services.import_history_scope import (
    FOLLOW_UP_JOB_STATUSES,
    follow_up_job_filter,
    history_filters,
)
from pullbox.services.import_job_archive import ARCHIVABLE_STATUSES
from pullbox.services.import_workflow_state import (
    import_control_state_for_job,
    snapshot_mode_for_job,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


_IMPORT_HISTORY_PER_PAGE = 25
_IMPORT_HISTORY_LIMIT = _IMPORT_HISTORY_PER_PAGE
_IMPORT_HISTORY_SORT_OPTIONS = {
    "source_path",
    "source_type",
    "status",
    "series_found",
    "series_imported",
    "series_failed",
    "series_no_match",
    "created_at",
}


def _history_resume_step_for_job(job: ImportJob) -> int | None:
    """Return the explicit collection step that should reopen this history job."""
    if job.status == ImportJobStatus.REVIEW and job.import_started_at is None:
        return 3

    mode = snapshot_mode_for_job(job)
    if job.status in {ImportJobStatus.PAUSED, ImportJobStatus.STALLED}:
        if mode in {"import", "rollback"} or job.import_started_at is not None:
            return 4
        return 2

    if (
        job.status
        in {
            ImportJobStatus.PENDING,
            ImportJobStatus.SCANNING,
            ImportJobStatus.PAUSING,
            ImportJobStatus.ANALYZING,
            ImportJobStatus.MATCHING,
            ImportJobStatus.FILE_MATCHING,
        }
        and job.import_started_at is None
    ):
        return 2

    if job.status in {
        ImportJobStatus.IMPORTING,
        ImportJobStatus.CANCELLING,
        ImportJobStatus.ROLLING_BACK,
    }:
        return 4

    return None


def _normalize_import_history_sort(sort: str | None) -> str:
    """Return a safe import history sort key."""
    if not sort:
        return "-created_at"
    field = sort.lstrip("-")
    if field not in _IMPORT_HISTORY_SORT_OPTIONS:
        return "-created_at"
    return f"-{field}" if sort.startswith("-") else field


def _history_metrics(files: bool) -> dict[str, ColumnElement[int]]:
    """Correlated, indexed counts keep the visible values and SQL page order identical."""
    model = ImportedFile if files else ImportedSeries
    status = ImportedFileStatus if files else ImportSeriesStatus
    base = (
        select(func.count())
        .select_from(model)
        .where(model.import_job_id == ImportJob.id)
        .correlate(ImportJob)
    )
    has_rows = (
        select(model.id).where(model.import_job_id == ImportJob.id).correlate(ImportJob).exists()
    )
    recorded = (ImportJob.status.in_(ARCHIVABLE_STATUSES)) & has_rows
    metrics: dict[str, ColumnElement[int]] = {}
    for name, outcome in [
        ("found", None),
        ("imported", status.IMPORTED),
        ("failed", status.FAILED),
        ("no_match", status.NO_MATCH),
    ]:
        key = "series_" + name
        fallback = getattr(ImportJob, "total_files_" + name if files else key)
        query = base if outcome is None else base.where(model.status == outcome)
        metrics[key] = case((recorded, query.scalar_subquery()), else_=fallback).label(
            "outcome_" + key
        )
    return metrics


def _get_import_history_order_by(
    sort: str, metrics: dict[str, ColumnElement[int]]
) -> list[ColumnElement[object]]:
    """Build stable order clauses for import history sorting."""
    normalized_sort = _normalize_import_history_sort(sort)
    sort_desc = normalized_sort.startswith("-")
    sort_field = normalized_sort.lstrip("-")

    status_sort = case(
        (ImportJob.status == ImportJobStatus.PENDING, 0),
        (ImportJob.status == ImportJobStatus.SCANNING, 1),
        (ImportJob.status == ImportJobStatus.ANALYZING, 2),
        (ImportJob.status == ImportJobStatus.MATCHING, 3),
        (ImportJob.status == ImportJobStatus.FILE_MATCHING, 4),
        (ImportJob.status == ImportJobStatus.REVIEW, 5),
        (ImportJob.status == ImportJobStatus.IMPORTING, 6),
        (ImportJob.status == ImportJobStatus.STALLED, 7),
        (ImportJob.status == ImportJobStatus.COMPLETED, 8),
        (ImportJob.status == ImportJobStatus.FAILED, 9),
        (ImportJob.status == ImportJobStatus.CANCELLED, 10),
        else_=99,
    )

    sort_map: dict[str, list[object]] = {
        "source_path": [ImportJob.source_path],
        "source_type": [cast(ImportJob.source_type, String), ImportJob.created_at],
        "status": [status_sort, ImportJob.created_at],
        **{key: [value] for key, value in metrics.items()},
        "created_at": [ImportJob.created_at],
    }
    sort_columns = sort_map.get(sort_field, [ImportJob.created_at])

    order_by: list[ColumnElement[object]] = []
    for col in sort_columns:
        column: ColumnElement[object] = col  # type: ignore[assignment]
        order_by.append(column.desc().nullslast() if sort_desc else column.asc().nullslast())
    order_by.append(ImportJob.id.desc())  # type: ignore[arg-type]
    return order_by


async def _load_import_history_context(
    session: AsyncSession,
    *,
    search_query: str = "",
    sort: str = "",
    requested_page: int = 1,
    show_archived: bool = False,
    status: str = "",
    handling: str = "",
    counts: str = "",
) -> dict[str, object]:
    """Load the import history page context."""
    normalized_search = (search_query or "").strip()
    normalized_sort = _normalize_import_history_sort(sort)
    status = status if status in {"follow_up", *(s.value for s in ImportJobStatus)} else ""
    handling = handling if handling in {m.value for m in ImportFileHandlingMode} else ""
    counts = "files" if counts == "files" else ""
    filters = history_filters(
        search=normalized_search, status=status, handling=handling, archived=show_archived
    )
    active_statuses = (
        ImportJobStatus.PENDING,
        ImportJobStatus.SCANNING,
        ImportJobStatus.PAUSING,
        ImportJobStatus.ANALYZING,
        ImportJobStatus.MATCHING,
        ImportJobStatus.FILE_MATCHING,
        ImportJobStatus.IMPORTING,
        ImportJobStatus.STALLED,
        ImportJobStatus.CANCELLING,
        ImportJobStatus.ROLLING_BACK,
    )
    resumable_clause = or_(
        ImportJob.status == ImportJobStatus.PAUSED,
        ImportJob.status == ImportJobStatus.STALLED,
        ((ImportJob.status == ImportJobStatus.REVIEW) & ImportJob.import_started_at.is_(None)),
    )
    results_ready_statuses = (
        ImportJobStatus.COMPLETED,
        ImportJobStatus.FAILED,
    )
    stats_result = await session.execute(
        select(
            func.count(ImportJob.id),
            func.count().filter(ImportJob.status.in_(active_statuses)),
            func.count().filter(resumable_clause),
            func.count().filter(ImportJob.status.in_(results_ready_statuses)),
            func.count().filter(ImportJob.status.in_(ARCHIVABLE_STATUSES)),
        ).where(*filters)
    )
    total_jobs, active_count, resumable_count, results_ready_count, terminal_count = (
        stats_result.one()
    )
    total_pages = max(1, (total_jobs + _IMPORT_HISTORY_PER_PAGE - 1) // _IMPORT_HISTORY_PER_PAGE)
    page = min(max(1, requested_page), total_pages)
    metrics = _history_metrics(counts == "files")
    jobs_result = await session.execute(
        select(ImportJob, *metrics.values())
        .where(*filters)
        .order_by(*_get_import_history_order_by(normalized_sort, metrics))
        .limit(_IMPORT_HISTORY_PER_PAGE)
        .offset((page - 1) * _IMPORT_HISTORY_PER_PAGE)
    )
    jobs: list[ImportJob] = []
    job_history_metrics: dict[int, dict[str, int]] = {}
    for job, *values in jobs_result:
        jobs.append(job)
        job_history_metrics[job.id] = dict(zip(metrics, values, strict=True))
    clean_library_job_ids: set[int] = set()
    if jobs:
        job_ids = [job.id for job in jobs]
        clean_library_job_ids = set(
            (
                await session.scalars(
                    select(ImportedFile.import_job_id)
                    .join(LibraryFile, LibraryFile.id == ImportedFile.library_file_id)
                    .join(Issue, Issue.id == LibraryFile.issue_id)
                    .join(ImportJob, ImportJob.id == ImportedFile.import_job_id)
                    .where(
                        ImportedFile.import_job_id.in_(job_ids),
                        ImportJob.status == ImportJobStatus.COMPLETED,
                        ImportJob.archived_at.is_(None),
                        ImportedFile.status == ImportedFileStatus.IMPORTED,
                        ImportedFile.matched_issue_id == Issue.id,
                        LibraryFile.storage_mode == LibraryFileStorageMode.REFERENCED,
                        LibraryFile.file_path == ImportedFile.file_path,
                    )
                    .distinct()
                )
            ).all()
        )
    follow_up_ids = set()
    if not show_archived and jobs:
        follow_up_ids = set(
            await session.scalars(
                select(ImportJob.id).where(
                    ImportJob.id.in_(job_ids),
                    ImportJob.status.in_(FOLLOW_UP_JOB_STATUSES),
                    follow_up_job_filter(),
                )
            )
        )
    job_control_states = {job.id: import_control_state_for_job(job) for job in jobs}
    for job in jobs:
        state = job_control_states[job.id]
        state["can_archive"] = (
            not job.archived_at
            and job.status in ARCHIVABLE_STATUSES
            and job.control_request == ImportControlRequest.NONE
        )
        if job.archived_at:
            state["can_delete"] = state["can_retry"] = False
    candidates = [
        j.id for j in jobs if not j.archived_at and job_control_states[j.id]["can_rollback"]
    ]
    if any(state["can_rollback"] for state in job_control_states.values()):
        actionable = set(
            await session.scalars(
                select(ImportJobAction.import_job_id)
                .where(
                    ImportJobAction.import_job_id.in_(candidates),
                    ImportJobAction.status == ImportJobActionStatus.COMPLETED,
                )
                .distinct()
            )
        )
        for job in jobs:
            job_control_states[job.id]["can_rollback"] = job.id in actionable
    job_resume_steps = {job.id: _history_resume_step_for_job(job) for job in jobs}
    return {
        "jobs": jobs,
        "job_history_metrics": job_history_metrics,
        "job_control_states": job_control_states,
        "job_resume_steps": job_resume_steps,
        "clean_library_job_ids": clean_library_job_ids,
        "history_has_live_jobs": any(job.status in active_statuses for job in jobs),
        "history_stats": {
            "active": int(active_count or 0),
            "resumable": int(resumable_count or 0),
            "results_ready": int(results_ready_count or 0),
        },
        "total_jobs": total_jobs,
        "page": page,
        "total_pages": total_pages,
        "clearable_jobs_total": 0 if show_archived else terminal_count,
        "status_filter": status,
        "handling_filter": handling,
        "counts_filter": counts,
        "history_filter_qs": "".join(
            f"&{k}={v}"
            for k, v in (("status", status), ("handling", handling), ("counts", counts))
            if v
        ),
        "follow_up_ids": follow_up_ids,
        "status_options": [
            ("", "All statuses"),
            ("follow_up", "Needs follow-up"),
            *((s.value, s.value.replace("_", " ").title()) for s in ImportJobStatus),
        ],
        "search_query": normalized_search,
        "sort": normalized_sort,
        "show_archived": show_archived,
    }
