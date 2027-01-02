"""Local import projections. Only load evidence for the requested page or review."""

from collections.abc import Sequence
from pathlib import PureWindowsPath
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from pullbox.core.exceptions import NotFoundError
from pullbox.core.issue_numbers import format_issue_number
from pullbox.models.import_job import ImportControlRequest, ImportSourceType
from pullbox.models.import_job import ImportedFile as File
from pullbox.models.import_job import ImportedFileStatus as FileStatus
from pullbox.models.import_job import ImportedSeries as Group
from pullbox.models.import_job import ImportJob as Job
from pullbox.models.import_job import ImportJobStatus as JobStatus
from pullbox.models.import_job import ImportSeriesStatus as SeriesStatus
from pullbox.models.series import Series
from pullbox.models.story_arc import ImportedStoryArcStatus as ArcStatus
from pullbox.models.story_arc import StoryArcResolutionState
from pullbox.models.story_arc_import import ImportedStoryArc as Arc
from pullbox.models.story_arc_import import ImportedStoryArcEntry as Entry
from pullbox.schemas.api_imports import (
    ArcRecord,
    CountMap,
    FileRecord,
    ImportRecord,
    ReviewAction,
    SeriesRecord,
)
from pullbox.services.import_catalog_outcomes import MANUAL_CATALOG_OUTCOMES, catalog_outcome
from pullbox.services.import_duplicates import duplicate_merge_is_actionable
from pullbox.services.import_edition_review import edition_reason, file_edition_lines
from pullbox.services.import_history_scope import (
    FOLLOW_UP_FILE_STATUSES,
    FOLLOW_UP_JOB_STATUSES,
    FOLLOW_UP_SERIES_STATUSES,
    archive_eligible_filter,
    follow_up_job_filter,
    misplaced_file_filter,
    pending_issue_choice,
)
from pullbox.services.import_job_archive import ARCHIVABLE_STATUSES
from pullbox.services.import_metadata_follow_up import failed_metadata_write_filter
from pullbox.services.import_workflow_state import deferred_recovery_scope, snapshot_mode_for_job


async def require_job(session: AsyncSession, job_id: int) -> Job:
    job = await session.get(Job, job_id)
    if job is None:
        raise NotFoundError("Import", job_id)
    return job


async def _counts(
    session: AsyncSession,
    parent: InstrumentedAttribute[int],
    status: InstrumentedAttribute[Any],
    ids: Sequence[int],
) -> dict[int, CountMap]:
    if not ids:
        return {}
    rows = await session.execute(
        select(parent, status, func.count()).where(parent.in_(ids)).group_by(parent, status)
    )
    result: dict[int, CountMap] = {}
    for key, state, count in rows:
        result.setdefault(key, {})[state.value] = count
    return result


def finished(job: Job) -> bool:
    return job.status in FOLLOW_UP_JOB_STATUSES and not job.archived_at


def idle(job: Job) -> bool:
    return not job.archived_at and job.control_request == ImportControlRequest.NONE


def editable(job: Job, parent_id: int | None = None) -> bool:
    if job.status != JobStatus.REVIEW or not idle(job):
        return False
    scope = deferred_recovery_scope(job)
    return scope is None or parent_id in scope


def _can_match(job: Job, group: Group) -> bool:
    snapshot = job.progress_snapshot or {}
    return (
        editable(job, group.id)
        and job.source_type == ImportSourceType.FILESYSTEM
        and not job.import_started_at
        and not job.import_completed_at
        and not snapshot.get("deferred_recovery")
        and not snapshot.get("clean_library_adoption")
        and not (group.diagnostics or {}).get("rematch_pending")
        and not group.user_selected_cv_id
    )


def unmatched_file(file: File) -> bool:
    details = file.diagnostics or {}
    return (
        file.status == FileStatus.NO_MATCH
        and not file.include_in_import
        and not file.library_file_id
        and not file.matched_issue_id
        and not file.matched_issue_cv_id
        and not file.conflict_group_id
        and not file.duplicate_group_id
        and not file.duplicate_of_file_id
        and not details.get("safety_exception")
        and not details.get("library_adoption")
        and not details.get("nested_repair")
        and (details.get("review_source_action") or {}).get("state") not in {"pending", "matching"}
    )


async def job_records(session: AsyncSession, jobs: Sequence[Job]) -> list[ImportRecord]:
    ids = [job.id for job in jobs]
    groups = await _counts(session, Group.import_job_id, Group.status, ids)
    files = await _counts(session, File.import_job_id, File.status, ids)
    arcs = await _counts(session, Arc.import_job_id, Arc.status, ids)
    follow_ids = [j.id for j in jobs if finished(j)]
    follow = (
        set(
            await session.scalars(
                select(Job.id).where(Job.id.in_(follow_ids), follow_up_job_filter())
            )
        )
        if follow_ids
        else set()
    )
    candidates = [
        j.id for j in jobs if j.status in ARCHIVABLE_STATUSES and idle(j) and j.id not in follow
    ]
    archivable = (
        set(
            await session.scalars(
                select(Job.id).where(Job.id.in_(candidates), archive_eligible_filter())
            )
        )
        if candidates
        else set()
    )
    result = []
    for j in jobs:
        actions: list[ReviewAction] = []
        if j.id in archivable:
            actions.append("archive")
        if (
            j.archived_at
            and j.control_request == ImportControlRequest.NONE
            and j.status in ARCHIVABLE_STATUSES
        ):
            actions.append("restore")
        progress = (j.progress_snapshot or {}).get("progress")
        result.append(
            ImportRecord(
                id=j.id,
                source_type=j.source_type,
                handling=j.file_handling_mode,
                status=j.status,
                control_request=j.control_request,
                target_library_root_id=j.target_library_root_id,
                created_at=j.created_at,
                updated_at=j.updated_at,
                archived_at=j.archived_at,
                mode=snapshot_mode_for_job(j),
                progress=progress if type(progress) is int and 0 <= progress <= 100 else None,
                progress_revision=j.progress_revision,
                follow_up=j.id in follow,
                actions=actions,
                series_counts=groups.get(j.id, {}),
                file_counts=files.get(j.id, {}),
                story_arc_counts=arcs.get(j.id, {}),
            )
        )
    return result


async def series_records(
    session: AsyncSession, job: Job, groups: Sequence[Group]
) -> list[SeriesRecord]:
    counts = await _counts(session, File.import_series_id, File.status, [g.id for g in groups])
    pending: set[int] = set()
    if finished(job) and any(FileStatus.MATCHED.value in stats for stats in counts.values()):
        pending = set(
            await session.scalars(
                select(File.import_series_id)
                .where(
                    File.import_job_id == job.id,
                    File.import_series_id.in_([g.id for g in groups]),
                    pending_issue_choice(),
                )
                .distinct()
            )
        )
    library_ids = [g.series_id for g in groups if g.series_id and g.status == SeriesStatus.IMPORTED]
    outcomes = (
        dict(
            (
                await session.execute(
                    select(Series.id, catalog_outcome()).where(Series.id.in_(library_ids))
                )
            )
            .tuples()
            .all()
        )
        if library_ids
        else {}
    )
    result = []
    for g in groups:
        stats = counts.get(g.id, {})
        catalog = (
            outcomes.get(g.series_id) if g.series_id and g.status == SeriesStatus.IMPORTED else None
        )
        actions: list[ReviewAction] = []
        if editable(job, g.id) and g.status == SeriesStatus.MATCHED and g.files_matched > 0:
            actions.append("select_series")
        unmatched = stats.get(FileStatus.NO_MATCH.value, 0)
        if (
            _can_match(job, g)
            and g.status == SeriesStatus.NO_MATCH
            and not g.series_id
            and not g.selected_for_import
            and not (g.diagnostics or {}).get("metron_import")
            and unmatched
            and unmatched == sum(stats.values())
        ):
            actions.append("match_series")
        if (
            idle(job)
            and job.status == JobStatus.COMPLETED
            and g.id not in pending
            and (
                (
                    g.status in (SeriesStatus.NO_MATCH, SeriesStatus.RECOVERY_PENDING)
                    and not unmatched
                )
                or (
                    g.status == SeriesStatus.IMPORTED
                    and unmatched == 1
                    and unmatched == g.files_no_match
                )
            )
        ):
            actions.append("dismiss")
        result.append(
            SeriesRecord(
                id=g.id,
                job_id=job.id,
                name=g.raw_series_name,
                year=g.raw_year,
                status=g.status,
                library_series_id=g.series_id,
                comicvine_id=g.user_selected_cv_id or g.cv_id,
                matched_title=g.cv_title,
                catalog=catalog,
                selected=g.selected_for_import,
                file_counts=stats,
                actions=actions,
                follow_up=finished(job)
                and (
                    g.status in FOLLOW_UP_SERIES_STATUSES
                    or g.id in pending
                    or catalog in MANUAL_CATALOG_OUTCOMES
                    or bool(unmatched)
                ),
            )
        )
    return result


def selectable(file: File, group: Group) -> bool:
    return file.status in (FileStatus.MATCHED, FileStatus.CONFIRMED) and (
        group.status == SeriesStatus.MATCHED or duplicate_merge_is_actionable(group)
    )


def chosen(file: File, group: Group) -> bool:
    if group.status == SeriesStatus.MATCHED and file.status in (
        FileStatus.MATCHED,
        FileStatus.CONFIRMED,
    ):
        return (file.diagnostics or {}).get("review_selection") is not False
    return file.include_in_import


async def file_records(
    session: AsyncSession, job: Job, files: Sequence[File], parents: Sequence[Group]
) -> list[FileRecord]:
    if not files:
        return []
    groups = {g.id: g for g in parents}
    flags = await session.execute(
        select(
            File.id, failed_metadata_write_filter(), misplaced_file_filter(), pending_issue_choice()
        ).where(File.id.in_([f.id for f in files]))
    )
    by_id = {
        fid: (bool(failed), bool(misplaced), bool(pending))
        for fid, failed, misplaced, pending in flags
    }
    result = []
    for f in files:
        group = groups.get(f.import_series_id)
        failed, misplaced, pending = by_id.get(f.id, (False, False, False))
        actions: list[ReviewAction] = []
        if group and selectable(f, group) and editable(job, group.id):
            actions.append("select_file")
        if (
            group
            and _can_match(job, group)
            and group.status == SeriesStatus.DUPLICATE
            and group.series_id
            and (
                group.diagnostics.get("manual_library_series")
                or group.diagnostics.get("metron_import")
            )
            and unmatched_file(f)
        ):
            actions.append("match_file")
        if (
            group
            and idle(job)
            and job.status == JobStatus.COMPLETED
            and group.status
            in (
                SeriesStatus.IMPORTED,
                SeriesStatus.MATCHED,
                SeriesStatus.NO_MATCH,
                SeriesStatus.RECOVERY_PENDING,
            )
            and f.status == FileStatus.NO_MATCH
            and f.library_file_id is None
            and f.matched_issue_id is None
            and not f.conflict_group_id
        ):
            actions.append("dismiss_file")
        number = f.issue_number_raw or (
            format_issue_number(f.parsed_issue_number)
            if f.parsed_issue_number is not None
            else None
        )
        result.append(
            FileRecord(
                id=f.id,
                job_id=job.id,
                series_id=f.import_series_id,
                file_name=PureWindowsPath(f.file_name).name,
                size_bytes=f.file_size,
                status=f.status,
                issue_number_text=number,
                matched_issue_id=f.matched_issue_id,
                matched_issue_cv_id=f.matched_issue_cv_id,
                library_file_id=f.library_file_id,
                conflict_group_id=f.conflict_group_id,
                edition_reason=edition_reason(f),
                editions=[line.description for line in file_edition_lines(f)],
                selected=chosen(f, group) if group else False,
                metadata_write_failed=failed,
                misplaced_source=misplaced,
                follow_up=finished(job)
                and (f.status in FOLLOW_UP_FILE_STATUSES or pending or failed or misplaced),
                actions=actions,
            )
        )
    return result


async def arc_records(session: AsyncSession, job: Job, arcs: Sequence[Arc]) -> list[ArcRecord]:
    ids = [arc.id for arc in arcs]
    counts = await _counts(session, Entry.imported_story_arc_id, Entry.resolution_state, ids)
    blocked = (
        set(
            await session.scalars(
                select(Entry.imported_story_arc_id)
                .join(File, Entry.import_file_id == File.id)
                .where(
                    Entry.imported_story_arc_id.in_(ids),
                    (File.status == FileStatus.SAFETY_BLOCKED) | (File.import_job_id != job.id),
                )
            )
        )
        if ids
        else set()
    )
    result = []
    for arc in arcs:
        stats = counts.get(arc.id, {})
        available = (
            editable(job)
            and not arc.materialized_story_arc_id
            and not arc.proposed_story_arc_id
            and arc.status
            in (ArcStatus.DETECTED, ArcStatus.READY, ArcStatus.NEEDS_REVIEW, ArcStatus.SKIPPED)
            and arc.id not in blocked
            and bool(stats)
            and StoryArcResolutionState.CONFLICT.value not in stats
        )
        result.append(
            ArcRecord(
                id=arc.id,
                job_id=job.id,
                name=arc.name,
                status=arc.status,
                selected=arc.selected_for_import,
                library_story_arc_id=arc.materialized_story_arc_id,
                follow_up=finished(job)
                and not arc.materialized_story_arc_id
                and arc.status != ArcStatus.SKIPPED,
                entry_counts=stats,
                actions=["select_arc"] if available else [],
            )
        )
    return result
