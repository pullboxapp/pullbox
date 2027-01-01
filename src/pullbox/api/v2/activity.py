"""Scoped progress only. Job review and control use their owning workflow routes."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy import func, select

from pullbox.api.deps import DbSession
from pullbox.api.v2.catalog import read, select_page
from pullbox.api.v2.contracts import Page
from pullbox.core.exceptions import NotFoundError
from pullbox.schemas.api_activity import (
    ActivityFeed,
    ActivityPage,
    HistoryPage,
    JobSnapshot,
    UtilityHistory,
    UtilityQueue,
)
from pullbox.schemas.api_metadata import RunId
from pullbox.services import api_activity as views
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.operation_activity import list_operation_activity
from pullbox.services.scheduled_activity import active_sweeps
from pullbox.utilities.job_outcomes import history_partial_clause
from pullbox.utilities.job_queue_state import TERMINAL_STATES
from pullbox.utilities.job_responses import queue_stats
from pullbox.utilities.models import JobState, UtilityJob


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(dependencies=[Depends(_no_store)])
Reader = Annotated[ApiPrincipal, Depends(read)]


def _spacing(request: Request) -> views.Spacing | None:
    return getattr(getattr(request.app.state, "series_sync", None), "spacing_until", None)


@router.get("/activity", openapi_extra=read.schema)
async def activity(
    request: Request, session: DbSession, key: Reader, page: Annotated[ActivityPage, Query()]
) -> ActivityFeed:
    feed = await list_operation_activity(session, limit=page.limit, offset=page.offset)
    rows = await views.feed_items(session, key, feed.operations, _spacing(request))
    return ActivityFeed(
        **page.result(rows, feed.total_count).model_dump(),
        active_count=feed.active_count,
        spinner_count=feed.spinner_count,
        attention_count=feed.attention_count,
        refresh_after_ms=feed.refresh_after_ms,
    )


@router.get("/utilities/queue", openapi_extra=read.schema)
async def queue(
    request: Request, session: DbSession, key: Reader, page: Annotated[Page, Query()]
) -> UtilityQueue:
    scheduled = await active_sweeps(session)
    stats = await queue_stats(session, scheduled_count=len(scheduled))
    total = stats.queued + stats.running + stats.paused - len(scheduled)
    jobs = list(
        await session.scalars(
            select(UtilityJob)
            .where(UtilityJob.state.not_in(TERMINAL_STATES))
            .order_by(
                UtilityJob.queue_position.asc().nullslast(), UtilityJob.created_at, UtilityJob.id
            )
            .offset(page.offset)
            .limit(page.limit)
        )
    )
    items = await views.snapshots(session, key, jobs, _spacing(request))
    return UtilityQueue(
        **page.result(items, total).model_dump(),
        stats=stats,
        scheduled=[] if page.offset else [views.activity_item(op, {}) for op in scheduled],
    )


@router.get("/utilities/history", openapi_extra=read.schema)
async def history(
    session: DbSession, key: Reader, page: Annotated[HistoryPage, Query()]
) -> UtilityHistory:
    query = select(UtilityJob).where(UtilityJob.state.in_(TERMINAL_STATES))
    if page.job_type:
        query = query.where(UtilityJob.job_type == page.job_type)
    if page.status == "partial":
        query = query.where(history_partial_clause())
    elif page.status == "completed":
        query = query.where(UtilityJob.state == JobState.COMPLETED, ~history_partial_clause())
    elif page.status:
        query = query.where(UtilityJob.state == page.status.upper())
    completed = func.coalesce(UtilityJob.completed_at, UtilityJob.created_at)
    jobs, total = await select_page(
        session, query.order_by(completed.desc().nullslast(), UtilityJob.id.desc()), page
    )
    items = await views.snapshots(session, key, jobs, None)
    return UtilityHistory(
        **page.result(items, total).model_dump(),
        scheduled=await views.scheduled_results(session, page),
    )


@router.get("/utilities/jobs/{job_id}", openapi_extra=read.schema)
async def utility_job(
    request: Request, session: DbSession, key: Reader, job_id: RunId
) -> JobSnapshot:
    job = await session.get(UtilityJob, job_id)
    if not job:
        raise NotFoundError("UtilityJob", job_id)
    return (await views.snapshots(session, key, [job], _spacing(request)))[0]
