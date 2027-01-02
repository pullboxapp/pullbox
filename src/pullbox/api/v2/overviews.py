"""Read-only overviews. No private reading, scheduling or acquisition commands."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import joinedload, load_only

from pullbox.api.deps import DbSession
from pullbox.api.v2.catalog import read, select_page
from pullbox.models import DownloadHistory, Issue, Series
from pullbox.schemas.api_overviews import (
    DownloadQuery,
    DownloadStatus,
    DownloadSummary,
    PullListPage,
    PullQuery,
    PullSeries,
    PullTotals,
    ReleasePage,
    ReleaseQuery,
)
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services.api_releases import cached_releases
from pullbox.services.download_history_classification import (
    DOWNLOAD_QUEUE_STATES,
    download_history_clause,
)
from pullbox.services.pull_list_page import load_pull_list
from pullbox.services.submission_guard import recovery_status


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(dependencies=[Depends(read), Depends(_no_store)])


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


def _download_summary(row: DownloadHistory) -> DownloadSummary:
    if row.cancelled:
        state = DownloadStatus.CANCELLED
    elif recovery := recovery_status(row):
        state = DownloadStatus.NEEDS_REVIEW if recovery.needs_review else DownloadStatus.CONFIRMING
    else:
        state = DownloadStatus(row.state)
    return DownloadSummary(
        id=row.id,
        series_id=row.issue.series_id,
        series_title=row.issue.series.title,
        issue_id=row.issue_id,
        number=row.issue.effective_issue_number_text,
        state=state,
        protocol=row.protocol,
        size_bytes=row.file_size,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


@router.get("/downloads", openapi_extra=read.schema)
async def downloads(
    session: DbSession, query: Annotated[DownloadQuery, Query()]
) -> PaginatedResponse[DownloadSummary]:
    """Show saved download status using library identities, not release or client details."""
    queue = query.view == "queue"
    condition = (
        DownloadHistory.state.in_(DOWNLOAD_QUEUE_STATES) if queue else download_history_clause()
    )
    timestamp = DownloadHistory.created_at if queue else DownloadHistory.updated_at
    statement = (
        select(DownloadHistory)
        .options(
            load_only(
                DownloadHistory.id,
                DownloadHistory.issue_id,
                DownloadHistory.state,
                DownloadHistory.protocol,
                DownloadHistory.file_size,
                DownloadHistory.created_at,
                DownloadHistory.updated_at,
                # Needed only to classify cancellations and unconfirmed submissions.
                DownloadHistory.error_message,
                DownloadHistory.external_id,
                DownloadHistory.download_client,
                DownloadHistory.download_client_config_id,
                DownloadHistory.submission_hold,
                raiseload=True,
            ),
            joinedload(DownloadHistory.issue)
            .load_only(Issue.series_id, Issue.issue_number, Issue.issue_number_text, raiseload=True)
            .joinedload(Issue.series)
            .load_only(Series.title, raiseload=True),
        )
        .where(condition)
        .order_by(timestamp.desc(), DownloadHistory.id.desc())
    )
    rows, total = await select_page(session, statement, query)
    return query.result([_download_summary(row) for row in rows], total)
