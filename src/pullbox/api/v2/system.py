"""Read-only System Tasks and Health snapshots for scoped integrations."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import select

from pullbox.api.deps import DbSession
from pullbox.api.v2.catalog import read, select_page
from pullbox.api.v2.contracts import Page
from pullbox.core.scheduler import get_scheduler
from pullbox.models.health import (
    HealthCheckResult,
    HealthCurrentStatus,
    HealthIncident,
    HealthStatus,
)
from pullbox.schemas.api_activity import ScheduledResult
from pullbox.schemas.api_system import (
    CheckPage,
    ComponentChecks,
    HealthOverview,
    Incident,
    IncidentPage,
    Observation,
    SystemTask,
    SystemTasks,
)
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services import api_health as health
from pullbox.services import api_tasks as tasks
from pullbox.services.health_persistence import health_detail_history_filter
from pullbox.services.health_signals import HEALTH_COMPONENT_ORDER


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(dependencies=[Depends(read), Depends(_no_store)])


@router.get("/system/tasks", openapi_extra=read.schema)
async def system_tasks(session: DbSession, page: Annotated[Page, Query()]) -> SystemTasks:
    scheduled = await tasks.scheduled(session)
    rows = [scheduled[tid] for tid in sorted(scheduled)[page.offset : page.offset + page.limit]]
    for task in rows:
        await tasks.checkpoint(session, task)
    return SystemTasks(
        **page.result(rows, len(scheduled)).model_dump(), running=get_scheduler().running
    )


@router.get("/system/tasks/{task_id}", openapi_extra=read.schema)
async def system_task(session: DbSession, task_id: str) -> SystemTask:
    task = await tasks.require_task(session, task_id)
    await tasks.checkpoint(session, task)
    return task


@router.get("/system/tasks/{task_id}/history", openapi_extra=read.schema)
async def task_history(
    session: DbSession, task_id: str, page: Annotated[Page, Query()]
) -> PaginatedResponse[ScheduledResult]:
    rows = await tasks.history(session, task_id)
    return page.result(rows[page.offset : page.offset + page.limit], len(rows))


@router.get("/health", openapi_extra=read.schema)
async def health_overview(session: DbSession) -> HealthOverview:
    return await health.overview(session)


@router.get("/health/incidents", openapi_extra=read.schema)
async def incidents(
    session: DbSession, page: Annotated[IncidentPage, Query()]
) -> PaginatedResponse[Incident]:
    query = select(HealthIncident).where(HealthIncident.component.in_(HEALTH_COMPONENT_ORDER))
    if page.component is not None:
        health.require_component(page.component)
        query = query.where(HealthIncident.component == page.component)
    if not page.include_resolved:
        query = query.where(HealthIncident.resolved_at.is_(None))
    rows, total = await select_page(
        session, query.order_by(HealthIncident.last_seen_at.desc(), HealthIncident.id.desc()), page
    )
    return page.result([health.incident(row) for row in rows], total)


@router.get("/health/{component}", openapi_extra=read.schema)
async def current_checks(
    session: DbSession, component: str, page: Annotated[CheckPage, Query()]
) -> ComponentChecks:
    health.require_component(component, page.subject_key)
    query = select(HealthCurrentStatus).where(HealthCurrentStatus.component == component)
    summary_row = await session.scalar(
        query.where(
            HealthCurrentStatus.is_summary.is_(True),
            HealthCurrentStatus.subject_key_norm == (page.subject_key or ""),
        )
    )
    summary = health.observation(summary_row) if summary_row else None
    if page.subject_key:
        query = query.where(HealthCurrentStatus.subject_key_norm == page.subject_key)
    if summary_row:
        query = query.where(HealthCurrentStatus.id != summary_row.id)
    rows, total = await select_page(
        session,
        query.order_by(
            HealthCurrentStatus.subject_key_norm,
            HealthCurrentStatus.is_summary.desc(),
            HealthCurrentStatus.id,
        ),
        page,
    )
    return ComponentChecks(
        **page.result([health.observation(row) for row in rows], total).model_dump(),
        component=component,
        summary=summary,
        status=summary.status if summary else HealthStatus.UNKNOWN,
    )


@router.get("/health/{component}/history", openapi_extra=read.schema)
async def check_history(
    session: DbSession, component: str, page: Annotated[CheckPage, Query()]
) -> PaginatedResponse[Observation]:
    health.require_component(component, page.subject_key)
    query = (
        select(HealthCheckResult)
        .where(
            HealthCheckResult.component == component,
            HealthCheckResult.subject_key == page.subject_key,
            health_detail_history_filter(),
        )
        .order_by(HealthCheckResult.checked_at.desc(), HealthCheckResult.id)
    )
    rows, total = await select_page(session, query, page)
    return page.result([health.observation(row) for row in rows], total)
