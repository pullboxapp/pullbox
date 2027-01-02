"""Paged, database-only access to Import workspaces."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import func, or_, select
from sqlalchemy.orm import load_only

from pullbox.api.deps import DbSession
from pullbox.api.v2.catalog import RecordId, read, select_page
from pullbox.api.v2.contracts import Input
from pullbox.models.import_job import ImportedFile as File
from pullbox.models.import_job import ImportedFileStatus, ImportJobLog, ImportSeriesStatus
from pullbox.models.import_job import ImportedSeries as Group
from pullbox.models.import_job import ImportJob as Job
from pullbox.models.series import Series
from pullbox.models.story_arc import ImportedStoryArcStatus
from pullbox.models.story_arc_import import ImportedStoryArc as Arc
from pullbox.schemas.api_imports import (
    ArcRecord,
    CandidatePage,
    ChildPage,
    EventPage,
    FileOutcome,
    FilePage,
    FileRecord,
    HistoryPage,
    ImportActivity,
    ImportEvent,
    ImportPage,
    ImportRecord,
    IssueCandidate,
    JobActivity,
    RecoveryReadiness,
    SeriesCandidate,
    SeriesPage,
    SeriesRecord,
)
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services import api_import_activity as activity
from pullbox.services import api_import_candidates as candidates
from pullbox.services import api_import_controls as controls
from pullbox.services import api_import_follow_up as recovery
from pullbox.services import api_import_readiness as readiness
from pullbox.services import api_imports as workspace
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.import_catalog_outcomes import MANUAL_CATALOG_OUTCOMES, catalog_outcome
from pullbox.services.import_history_scope import (
    FOLLOW_UP_FILE_STATUSES,
    FOLLOW_UP_JOB_STATUSES,
    FOLLOW_UP_SERIES_STATUSES,
    follow_up_job_filter,
    history_filters,
    misplaced_file_filter,
    pending_issue_choice,
)
from pullbox.services.import_library_selection import library_series_query
from pullbox.services.import_metadata_follow_up import failed_metadata_write_filter
from pullbox.services.import_native_issue_choices import native_issue_query
from pullbox.services.import_workflow_state import ACTIVE_IMPORT_JOB_STATUSES

router = APIRouter(prefix="/imports")
Reader = Annotated[ApiPrincipal, Depends(read)]


async def _jobs(
    session: DbSession,
    page: ImportPage,
    key: ApiPrincipal,
    *,
    collection: bool = False,
    follow_up: bool = False,
) -> PaginatedResponse[ImportRecord]:
    query = select(Job).where(
        *history_filters(
            search=page.q or "",
            handling=page.handling or "",
            status=page.status or "",
            archived=isinstance(page, HistoryPage) and page.archived,
            include_private=False,
        )
    )
    if collection:
        query = query.where(Job.status.in_(ACTIVE_IMPORT_JOB_STATUSES))
    if follow_up:
        query = query.where(Job.status.in_(FOLLOW_UP_JOB_STATUSES), follow_up_job_filter())
    jobs, total = await select_page(
        session, query.order_by(Job.created_at.desc(), Job.id.desc()), page
    )
    return page.result(await controls.records(session, jobs, key), total)


@router.get("/collection", openapi_extra=read.schema)
async def import_collection(
    session: DbSession, page: Annotated[ImportPage, Query()], key: Reader
) -> PaginatedResponse[ImportRecord]:
    return await _jobs(session, page, key, collection=True)


@router.get("/follow-up", openapi_extra=read.schema)
async def import_follow_up(
    session: DbSession, page: Annotated[ImportPage, Query()], key: Reader
) -> PaginatedResponse[ImportRecord]:
    return await _jobs(session, page, key, follow_up=True)


@router.get("/history", openapi_extra=read.schema)
async def import_history(
    session: DbSession, page: Annotated[HistoryPage, Query()], key: Reader
) -> PaginatedResponse[ImportRecord]:
    return await _jobs(session, page, key)


@router.get("/activity", openapi_extra=read.schema)
async def import_activity(session: DbSession, key: Reader) -> ImportActivity:
    return await activity.active(session, key)


@router.get("/{job_id}/activity", openapi_extra=read.schema)
async def import_checkpoint(session: DbSession, job_id: RecordId, key: Reader) -> JobActivity:
    job = await workspace.require_job(session, job_id)
    return await activity.checkpoint(session, job, key)


@router.get("/{job_id}/events", openapi_extra=read.schema)
async def import_events(
    session: DbSession, job_id: RecordId, page: Annotated[EventPage, Query()], key: Reader
) -> PaginatedResponse[ImportEvent]:
    await workspace.require_job(session, job_id)
    query = (
        select(ImportJobLog)
        .options(
            load_only(
                ImportJobLog.id,
                ImportJobLog.logged_at,
                ImportJobLog.level,
                ImportJobLog.event,
                ImportJobLog.data,
            )
        )
        .where(ImportJobLog.import_job_id == job_id, ImportJobLog.id > page.after_id)
    )
    if page.min_level:
        levels = activity.LEVELS[activity.LEVELS.index(page.min_level) :]
        query = query.where(func.lower(ImportJobLog.level).in_(levels))
    rows, total = await select_page(session, query.order_by(ImportJobLog.id), page)
    return page.result(await activity.events(session, job_id, rows), total)


@router.get("/{job_id}/files/{file_id}", openapi_extra=read.schema)
async def import_file_outcome(
    session: DbSession, job_id: RecordId, file_id: RecordId, key: Reader
) -> FileOutcome:
    job = await workspace.require_job(session, job_id)
    return await activity.outcome(session, job, file_id)


@router.get("/{job_id}", openapi_extra=read.schema)
async def import_record(session: DbSession, job_id: RecordId, key: Reader) -> ImportRecord:
    job = await workspace.require_job(session, job_id)
    return (await controls.records(session, [job], key))[0]


@router.get("/{job_id}/series", openapi_extra=read.schema)
async def import_series(
    session: DbSession, job_id: RecordId, page: Annotated[SeriesPage, Query()], key: Reader
) -> PaginatedResponse[SeriesRecord]:
    job = await workspace.require_job(session, job_id)
    query = select(Group).where(Group.import_job_id == job_id)
    if page.status:
        query = query.where(Group.status == page.status)
    if page.follow_up_only:
        if not workspace.finished(job):
            return page.result([], 0)
        query = query.where(
            or_(
                Group.status.in_(FOLLOW_UP_SERIES_STATUSES),
                (Group.status == ImportSeriesStatus.IMPORTED)
                & Group.series_id.in_(
                    select(Series.id).where(catalog_outcome().in_(MANUAL_CATALOG_OUTCOMES))
                ),
                select(File.id)
                .where(
                    File.import_job_id == job_id,
                    File.import_series_id == Group.id,
                    or_(File.status == ImportedFileStatus.NO_MATCH, pending_issue_choice()),
                )
                .exists(),
            )
        )
    groups, total = await select_page(session, query.order_by(Group.id), page)
    return page.result(await workspace.series_records(session, job, groups), total)


@router.get("/{job_id}/series/{series_id}/candidates", openapi_extra=read.schema)
async def import_series_candidates(
    session: DbSession,
    job_id: RecordId,
    series_id: RecordId,
    page: Annotated[CandidatePage, Query()],
    key: Reader,
    response: Response,
) -> PaginatedResponse[SeriesCandidate]:
    response.headers["Cache-Control"] = "no-store"
    group = await candidates.series_context(session, job_id, series_id)
    rows, total = await select_page(session, library_series_query(page.q or ""), page)
    return page.result(await candidates.series_candidates(session, group, rows), total)


@router.get("/{job_id}/files/{file_id}/candidates", openapi_extra=read.schema)
async def import_issue_candidates(
    session: DbSession,
    job_id: RecordId,
    file_id: RecordId,
    page: Annotated[CandidatePage, Query()],
    key: Reader,
    response: Response,
) -> PaginatedResponse[IssueCandidate]:
    response.headers["Cache-Control"] = "no-store"
    group, file, series, namespace = await candidates.file_context(session, job_id, file_id)
    query = native_issue_query(series.id, namespace, page.q or "", include_other_native=True)
    rows, total = await select_page(session, query, page)
    return page.result(await candidates.issue_candidates(session, group, file, series, rows), total)


@router.get("/{job_id}/follow-up/series/{series_id}/candidates", openapi_extra=read.schema)
async def import_recovery_series_candidates(
    session: DbSession,
    job_id: RecordId,
    series_id: RecordId,
    page: Annotated[CandidatePage, Query()],
    key: Reader,
    response: Response,
) -> PaginatedResponse[SeriesCandidate]:
    response.headers["Cache-Control"] = "no-store"
    group, owner = await recovery.series_context(session, job_id, series_id)
    query = library_series_query(page.q or "", series_id=owner)
    rows, total = await select_page(session, query, page)
    return page.result(await candidates.series_candidates(session, group, rows), total)


@router.get("/{job_id}/follow-up/files/{file_id}/candidates", openapi_extra=read.schema)
async def import_recovery_issue_candidates(
    session: DbSession,
    job_id: RecordId,
    file_id: RecordId,
    page: Annotated[CandidatePage, Query()],
    key: Reader,
    response: Response,
) -> PaginatedResponse[IssueCandidate]:
    response.headers["Cache-Control"] = "no-store"
    group, file, series, namespace, both = await recovery.file_context(session, job_id, file_id)
    query = native_issue_query(series.id, namespace, page.q or "", include_other_native=both)
    rows, total = await select_page(session, query, page)
    return page.result(await candidates.issue_candidates(session, group, file, series, rows), total)


@router.get("/{job_id}/follow-up/files/{file_id}/readiness", openapi_extra=read.schema)
async def import_recovery_readiness(
    session: DbSession,
    job_id: RecordId,
    file_id: RecordId,
    options: Annotated[Input, Query()],
    key: Reader,
    response: Response,
) -> RecoveryReadiness:
    """Check saved evidence for a staged match without inspecting the source or starting work."""
    response.headers["Cache-Control"] = "no-store"
    return await readiness.check(session, job_id, file_id)


@router.get("/{job_id}/files", openapi_extra=read.schema)
async def import_files(
    session: DbSession, job_id: RecordId, page: Annotated[FilePage, Query()], key: Reader
) -> PaginatedResponse[FileRecord]:
    job = await workspace.require_job(session, job_id)
    query = select(File).where(File.import_job_id == job_id)
    if page.series_id:
        query = query.where(File.import_series_id == page.series_id)
    if page.status:
        query = query.where(File.status == page.status)
    if page.follow_up_only:
        if not workspace.finished(job):
            return page.result([], 0)
        query = query.where(
            or_(
                File.status.in_(FOLLOW_UP_FILE_STATUSES),
                pending_issue_choice(),
                failed_metadata_write_filter(),
                misplaced_file_filter(),
            )
        )
    files, total = await select_page(session, query.order_by(File.id), page)
    parents = (
        (
            await session.scalars(
                select(Group).where(
                    Group.import_job_id == job_id, Group.id.in_({f.import_series_id for f in files})
                )
            )
        ).all()
        if files
        else []
    )
    return page.result(await workspace.file_records(session, job, files, parents), total)


@router.get("/{job_id}/story-arcs", openapi_extra=read.schema)
async def import_arcs(
    session: DbSession, job_id: RecordId, page: Annotated[ChildPage, Query()], key: Reader
) -> PaginatedResponse[ArcRecord]:
    job = await workspace.require_job(session, job_id)
    query = select(Arc).where(Arc.import_job_id == job_id)
    if page.follow_up_only:
        if not workspace.finished(job):
            return page.result([], 0)
        query = query.where(
            Arc.materialized_story_arc_id.is_(None), Arc.status != ImportedStoryArcStatus.SKIPPED
        )
    arcs, total = await select_page(session, query.order_by(Arc.id), page)
    return page.result(await workspace.arc_records(session, job, arcs), total)
