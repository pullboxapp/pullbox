"""Paged catalog navigation and accepted metadata. No provider or file commands."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query
from pydantic import Field
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from pullbox.api.deps import DbSession
from pullbox.api.v2.access import Require
from pullbox.api.v2.contracts import Page
from pullbox.core.api_keys import ApiScope
from pullbox.core.exceptions import PullboxError
from pullbox.models import Issue, Series, StoryArc
from pullbox.models.issue import IssueStatus
from pullbox.models.story_arc import IssueStoryArc, StoryArcLifecycle
from pullbox.schemas.api_catalog import (
    ArcDetail,
    ArcSummary,
    IssueDetail,
    IssueSummary,
    SeriesDetail,
    SeriesSummary,
)
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.schemas.story_arc import StoryArcMembershipResponse
from pullbox.services.api_catalog import (
    arc_summaries,
    issue_summaries,
    require_record,
    series_summaries,
)
from pullbox.services.api_catalog_details import arc_detail, issue_detail, series_detail

read = Require(ApiScope.READ)
router = APIRouter(dependencies=[Depends(read)])
RecordId = Annotated[int, Path(ge=1, le=2**31 - 1)]


class SeriesPage(Page):
    monitored: bool | None = None
    q: str | None = Field(default=None, min_length=1, max_length=500)


class IssuePage(Page):
    status: IssueStatus | None = None


class AllIssues(IssuePage):
    series_id: int | None = Field(default=None, ge=1, le=2**31 - 1)


class ArcPage(SeriesPage):
    lifecycle: StoryArcLifecycle = StoryArcLifecycle.ACTIVE


async def select_page[T](db: AsyncSession, query: Select[T], page: Page) -> tuple[list[T], int]:
    count = select(func.count()).select_from(query.order_by(None).subquery())
    total = await db.scalar(count) or 0
    rows = await db.scalars(query.offset(page.offset).limit(page.limit))
    return list(rows), total


def metadata_conflict() -> PullboxError:
    return PullboxError("Review this record in Pullbox before retrying.", "METADATA_CONFLICT", 409)


@router.get("/series", openapi_extra=read.schema)
async def list_series(
    session: DbSession, page: Annotated[SeriesPage, Query()]
) -> PaginatedResponse[SeriesSummary]:
    query = (
        select(Series)
        .options(
            load_only(
                Series.id,
                Series.title,
                Series.sort_title,
                Series.publisher_id,
                Series.status,
                Series.year_start,
                Series.year_end,
                Series.monitored,
                Series.issue_count,
                Series.issue_catalog_state,
                Series.issue_catalog_last_checked_at,
                Series.issue_catalog_last_synced_at,
                raiseload=True,
            )
        )
        .order_by(Series.sort_title, Series.year_start.nulls_last(), Series.id)
    )
    if page.monitored is not None:
        query = query.where(Series.monitored == page.monitored)
    if page.q:
        query = query.where(Series.title.icontains(page.q, autoescape=True))
    rows, total = await select_page(session, query, page)
    return page.result(await series_summaries(session, rows), total)


@router.get("/series/{series_id}", openapi_extra=read.schema)
async def get_series(session: DbSession, series_id: RecordId) -> SeriesDetail:
    row = await require_record(session, Series, series_id)
    try:
        return await series_detail(session, row)
    except ValueError as exc:
        raise metadata_conflict() from exc


async def _issues(
    session: AsyncSession, page: IssuePage, series_id: int | None
) -> PaginatedResponse[IssueSummary]:
    query = (
        select(Issue)
        .options(
            load_only(
                Issue.id,
                Issue.series_id,
                Issue.issue_number,
                Issue.issue_number_text,
                Issue.title,
                Issue.status,
                Issue.release_date,
                Issue.store_date,
                Issue.page_count,
                Issue.page_count_milli,
                Issue.page_count_uncertain,
                raiseload=True,
            )
        )
        .order_by(
            Issue.series_id, Issue.issue_number, Issue.issue_number_text.nulls_last(), Issue.id
        )
    )
    if series_id is not None:
        await require_record(session, Series, series_id)
        query = query.where(Issue.series_id == series_id)
    if page.status is not None:
        query = query.where(Issue.status == page.status)
    rows, total = await select_page(session, query, page)
    return page.result(await issue_summaries(session, rows), total)


@router.get("/issues", openapi_extra=read.schema)
async def list_issues(
    session: DbSession, page: Annotated[AllIssues, Query()]
) -> PaginatedResponse[IssueSummary]:
    return await _issues(session, page, page.series_id)


@router.get("/series/{series_id}/issues", openapi_extra=read.schema)
async def series_issues(
    session: DbSession, series_id: RecordId, page: Annotated[IssuePage, Query()]
) -> PaginatedResponse[IssueSummary]:
    return await _issues(session, page, series_id)


@router.get("/issues/{issue_id}", openapi_extra=read.schema)
async def get_issue(session: DbSession, issue_id: RecordId) -> IssueDetail:
    row = await require_record(session, Issue, issue_id)
    try:
        return await issue_detail(session, row)
    except ValueError as exc:
        raise metadata_conflict() from exc


@router.get("/story-arcs", openapi_extra=read.schema)
async def list_arcs(
    session: DbSession, page: Annotated[ArcPage, Query()]
) -> PaginatedResponse[ArcSummary]:
    query = (
        select(StoryArc)
        .options(
            load_only(
                StoryArc.id,
                StoryArc.name,
                StoryArc.lifecycle,
                StoryArc.monitored,
                StoryArc.publisher_id,
                raiseload=True,
            )
        )
        .where(StoryArc.lifecycle == page.lifecycle)
        .order_by(StoryArc.normalized_name, StoryArc.id)
    )
    if page.monitored is not None:
        query = query.where(StoryArc.monitored == page.monitored)
    if page.q:
        query = query.where(StoryArc.name.icontains(page.q, autoescape=True))
    rows, total = await select_page(session, query, page)
    return page.result(await arc_summaries(session, rows), total)


@router.get("/story-arcs/{arc_id}", openapi_extra=read.schema)
async def get_arc(session: DbSession, arc_id: RecordId) -> ArcDetail:
    row = await require_record(session, StoryArc, arc_id)
    try:
        return await arc_detail(session, row)
    except ValueError as exc:
        raise metadata_conflict() from exc


@router.get("/story-arcs/{arc_id}/memberships", openapi_extra=read.schema)
async def memberships(
    session: DbSession, arc_id: RecordId, page: Annotated[Page, Query()]
) -> PaginatedResponse[StoryArcMembershipResponse]:
    await require_record(session, StoryArc, arc_id)
    query = (
        select(IssueStoryArc)
        .where(IssueStoryArc.story_arc_id == arc_id)
        .order_by(IssueStoryArc.sequence_number, IssueStoryArc.source_ordinal, IssueStoryArc.id)
    )
    rows, total = await select_page(session, query, page)
    return page.result([StoryArcMembershipResponse.model_validate(row) for row in rows], total)
