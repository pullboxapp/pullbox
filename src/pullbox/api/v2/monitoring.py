"""Explicit, key-bound Pull List monitoring and library-wide release Watches."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select

from pullbox.api.deps import DbSession
from pullbox.api.v2.access import Require
from pullbox.api.v2.catalog import RecordId, read, select_page
from pullbox.api.v2.contracts import Input, Page
from pullbox.config import get_settings
from pullbox.core.api_keys import ApiScope
from pullbox.models.series_interest import SeriesInterest
from pullbox.schemas.api_monitoring import (
    ArcMonitoringPreview,
    ArcMonitoringResult,
    CancelWatchPreview,
    ConfirmIssueIntent,
    ConfirmMonitoring,
    ConfirmWatch,
    IssueIntent,
    IssueIntentPreview,
    IssueIntentResult,
    MonitoringApproval,
    MonitoringPreview,
    MonitoringRequest,
    MonitoringResult,
    WatchPreview,
    WatchRecord,
    WatchRequest,
)
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services import api_detail_monitoring as details
from pullbox.services import api_monitoring as actions
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.series_interest import ACTIVE_STATES


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


def _watches_enabled() -> None:
    if not get_settings().metadata_whats_new_actions_enabled:
        raise HTTPException(404, "Release discovery actions are not enabled.")


router = APIRouter(dependencies=[Depends(_no_store)])
decide = Require(ApiScope.READ, ApiScope.LIBRARY, ApiScope.ACQUISITION)
Reviewer = Annotated[ApiPrincipal, Depends(decide)]
watches = APIRouter(prefix="/whats-new/watches", dependencies=[Depends(_watches_enabled)])


@router.post("/pull-list/{series_id}/monitoring/preview", openapi_extra=decide.schema)
async def preview_monitoring(
    session: DbSession, series_id: RecordId, body: MonitoringRequest, key: Reviewer
) -> MonitoringPreview:
    """Review the exact issue changes and acquisition impact of pausing or resuming."""
    return await actions.preview_monitoring(session, key, series_id, body.monitored)


@router.post("/pull-list/{series_id}/monitoring/confirm", openapi_extra=decide.schema)
async def confirm_monitoring(
    session: DbSession, series_id: RecordId, body: ConfirmMonitoring, key: Reviewer
) -> MonitoringResult:
    """Resume can trigger searches and needs separate acquisition approval."""
    return await actions.apply_monitoring(session, key, series_id, body)


@router.post("/issues/{issue_id}/monitoring/preview", openapi_extra=decide.schema)
async def preview_issue_monitoring(
    session: DbSession, issue_id: RecordId, body: IssueIntent, key: Reviewer
) -> IssueIntentPreview:
    """Show the effect of a library-wide manual Skip or Wanted decision."""
    return await details.preview_issue(session, key, issue_id, body)


@router.post("/issues/{issue_id}/monitoring/confirm", openapi_extra=decide.schema)
async def confirm_issue_monitoring(
    session: DbSession, issue_id: RecordId, body: ConfirmIssueIntent, key: Reviewer
) -> IssueIntentResult:
    """Set only issue intent. Wanted requires acquisition approval but starts no search."""
    return await details.apply_issue(session, key, issue_id, body)


@router.post("/story-arcs/{arc_id}/monitoring/preview", openapi_extra=decide.schema)
async def preview_arc_monitoring(
    session: DbSession, arc_id: RecordId, body: MonitoringRequest, key: Reviewer
) -> ArcMonitoringPreview:
    """Review automatic search eligibility including other monitored arcs and series."""
    return await details.preview_arc(session, key, arc_id, body.monitored)


@router.post("/story-arcs/{arc_id}/monitoring/confirm", openapi_extra=decide.schema)
async def confirm_arc_monitoring(
    session: DbSession, arc_id: RecordId, body: ConfirmMonitoring, key: Reviewer
) -> ArcMonitoringResult:
    """Change monitoring only, without changing chapters, parent series or storage."""
    return await details.apply_arc(session, key, arc_id, body)


@watches.get("", openapi_extra=read.schema)
async def active_watches(
    session: DbSession,
    page: Annotated[Page, Query()],
    _reader: Annotated[ApiPrincipal, Depends(read)],
) -> PaginatedResponse[WatchRecord]:
    """List active and pending library Watches, even after the release feed expires."""
    query = (
        select(SeriesInterest)
        .where(SeriesInterest.state.in_(ACTIVE_STATES))
        .order_by(SeriesInterest.title_snapshot, SeriesInterest.id)
    )
    rows, total = await select_page(session, query, page)
    return page.result([actions.record(row) for row in rows], total)


@watches.post("/preview", openapi_extra=decide.schema)
async def preview_watch(session: DbSession, body: WatchRequest, key: Reviewer) -> WatchPreview:
    """Review a future series and managed destination from fresh cached evidence."""
    return await actions.preview_watch(session, key, body)


@watches.post("/confirm", openapi_extra=decide.schema)
async def confirm_watch(session: DbSession, body: ConfirmWatch, key: Reviewer) -> WatchRecord:
    """Approve a Watch, including possible future monitoring and acquisition."""
    return await actions.apply_watch(session, key, body)


@watches.post("/{watch_id}/cancel/preview", openapi_extra=decide.schema)
async def preview_cancel_watch(
    session: DbSession, watch_id: RecordId, body: Input, key: Reviewer
) -> CancelWatchPreview:
    """Review cancellation without depending on a cached release or writable destination."""
    return await actions.review_cancel(session, key, watch_id)


@watches.post("/{watch_id}/cancel/confirm", openapi_extra=decide.schema)
async def confirm_cancel_watch(
    session: DbSession, watch_id: RecordId, body: MonitoringApproval, key: Reviewer
) -> WatchRecord:
    """Cancel a reviewed Watch, never a series or download."""
    return await actions.apply_cancel(session, key, watch_id, body.confirmation)


router.include_router(watches)
