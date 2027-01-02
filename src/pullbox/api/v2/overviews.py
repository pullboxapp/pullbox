"""Read-only overviews. No private reading, scheduling or acquisition commands."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from pullbox.api.deps import DbSession
from pullbox.api.v2.catalog import read
from pullbox.api.v2.contracts import Input
from pullbox.schemas.api_overviews import (
    DashboardOverview,
    PullListPage,
    PullQuery,
    PullSeries,
    PullTotals,
    ReleasePage,
    ReleaseQuery,
)
from pullbox.services.api_releases import cached_releases
from pullbox.services.dashboard_intelligence_service import DashboardIntelligenceService
from pullbox.services.pull_list_page import load_pull_list


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(dependencies=[Depends(read), Depends(_no_store)])


@router.get("/dashboard", openapi_extra=read.schema)
async def dashboard(session: DbSession, query: Annotated[Input, Query()]) -> DashboardOverview:
    """Return dashboard counts and signals without recording rollups or personal activity."""
    view = await DashboardIntelligenceService(session).build_dashboard(allow_rollup_refresh=False)
    return DashboardOverview.model_validate(view)


@router.get("/pull-list", openapi_extra=read.schema)
async def pull_list(session: DbSession, query: Annotated[PullQuery, Query()]) -> PullListPage:
    """Filter series without changing monitoring. Totals always describe the full library."""
    summary, total, rows = await load_pull_list(
        session,
        filter_value=query.filter,
        search_query=query.q.strip(),
        sort_value=query.sort,
        offset=query.offset,
        per_page=query.limit,
    )
    items = [
        PullSeries(
            series_id=row.series.id,
            title=row.series.title,
            year_start=row.series.year_start,
            publisher=row.series.publisher.name if row.series.publisher else None,
            monitored=row.series.monitored,
            total_issues=row.total_issues,
            owned_count=row.owned_count,
            wanted_count=row.wanted_count,
            downloading_count=row.downloading_count,
            searchable_count=row.searchable_count,
            due_count=row.due_count,
            review_count=row.review_count,
            arc_count=row.arc_count,
            completion_pct=row.completion_pct,
        )
        for row in rows
    ]
    return PullListPage(
        **query.result(items, total).model_dump(), summary=PullTotals.model_validate(summary)
    )


@router.get("/whats-new", openapi_extra=read.schema)
async def whats_new(session: DbSession, query: Annotated[ReleaseQuery, Query()]) -> ReleasePage:
    """Read an existing release feed; never fetch, replace or enqueue a missing feed."""
    return await cached_releases(session, query)
