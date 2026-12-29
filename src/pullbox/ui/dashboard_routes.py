"""Dashboard page and HTMX UI routes."""

import shutil
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlencode

import structlog
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload
from starlette.responses import Response

from pullbox.api.deps import AuthenticatedUser, DbSession
from pullbox.config import get_settings
from pullbox.core.timezone import get_timezone
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.import_job import ImportJob, ImportJobStatus
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile
from pullbox.models.search_log import SearchLog
from pullbox.models.series import Series
from pullbox.services.dashboard_acquisition import acquisition_summary
from pullbox.services.dashboard_downloads import download_exceptions
from pullbox.services.dashboard_helpers import count_label, oldest_age_label
from pullbox.services.dashboard_intelligence_service import DashboardIntelligence
from pullbox.services.dashboard_storage_path import resolve_dashboard_storage_path
from pullbox.services.download_operation_progress import download_recovery_url
from pullbox.services.issue_acquisition import acquiring
from pullbox.services.post_processing_operation_progress import post_processing_history_url
from pullbox.services.post_processing_recovery import last_processing_reason
from pullbox.services.reading_query_service import list_continue_reading
from pullbox.ui.dashboard_display import (
    dashboard_completion_tone as dashboard_completion_tone,
)
from pullbox.ui.dashboard_display import (
    dashboard_gauge_offset as dashboard_gauge_offset,
)
from pullbox.ui.dashboard_display import (
    dashboard_led_tone as dashboard_led_tone,
)
from pullbox.ui.dashboard_display import (
    dashboard_relative_time_label as dashboard_relative_time_label,
)
from pullbox.ui.dashboard_display import (
    dashboard_weekly_count_delta as dashboard_weekly_count_delta,
)
from pullbox.ui.dashboard_recent_activity import (
    DashboardRecentActivityItemView as DashboardRecentActivityItemView,
)
from pullbox.ui.dashboard_recent_activity import (
    build_download_recent_activity_item,
    build_import_recent_activity_item,
)
from pullbox.ui.formatters import format_localtime
from pullbox.ui.reading_presenters import ReadingIssueCardView, present_reading_issues

logger = structlog.get_logger(__name__)

router = APIRouter()


@dataclass(frozen=True)
class DashboardGaugeView:
    """Mission-control gauge tile."""

    key: str
    label: str
    value_label: str
    tone: str
    stroke_offset: float
    description: str = ""


@dataclass(frozen=True)
class DashboardScoreboardItemView:
    """Horizontal scoreboard metric."""

    key: str
    label: str
    value_label: str
    delta_label: str


@dataclass(frozen=True)
class DashboardAlertRowView:
    """Alerts table row."""

    key: str
    led_tone: str
    title: str
    detail: str
    state: str
    state_label: str
    timing_label: str
    href: str
    also_arcs: bool = False


@dataclass(frozen=True)
class DashboardFooterStripView:
    """Footer strip metrics for the dashboard."""

    monitored_count: int
    alert_count: int
    active_download_count: int
    completion_percent: int


@dataclass(frozen=True)
class DashboardMissionControlView:
    """Aggregated dashboard presenter for the mission-control layout."""

    gauges: tuple[DashboardGaugeView, ...]
    scoreboard: tuple[DashboardScoreboardItemView, ...]
    alerts: tuple[DashboardAlertRowView, ...]
    download_exceptions: tuple[DashboardAlertRowView, ...]
    recent_activity: tuple[DashboardRecentActivityItemView, ...]
    footer: DashboardFooterStripView
    all_clear: bool


_GetTemplates = Callable[[], Jinja2Templates]
_BuildContext = Callable[..., dict[str, object]]
_FormatIssueNumber = Callable[[float], str]
_FormatFileSize = Callable[[int], str]
_DownloadClientLabel = Callable[[str], str]

_get_templates: _GetTemplates | None = None
_build_context: _BuildContext | None = None
_format_issue_number: _FormatIssueNumber | None = None
_format_filesize: _FormatFileSize | None = None
_download_client_label: _DownloadClientLabel | None = None


def configure_dashboard_routes(
    *,
    get_templates: _GetTemplates,
    build_context: _BuildContext,
    format_issue_number: _FormatIssueNumber,
    format_filesize: _FormatFileSize,
    download_client_label: _DownloadClientLabel,
) -> None:
    """Provide shared UI runtime dependencies from the facade module."""
    global _get_templates
    global _build_context
    global _format_issue_number
    global _format_filesize
    global _download_client_label
    _get_templates = get_templates
    _build_context = build_context
    _format_issue_number = format_issue_number
    _format_filesize = format_filesize
    _download_client_label = download_client_label


def _templates() -> Jinja2Templates:
    if _get_templates is None:
        msg = "dashboard routes have not been configured with templates"
        raise RuntimeError(msg)
    return _get_templates()


def _ctx(request: Request, user: object | None = None, **kwargs: object) -> dict[str, object]:
    if _build_context is None:
        msg = "dashboard routes have not been configured with a context builder"
        raise RuntimeError(msg)
    context: Mapping[str, object] = _build_context(request, user, **kwargs)
    return dict(context)


def _issue_number(value: float) -> str:
    if _format_issue_number is None:
        msg = "dashboard routes have not been configured with an issue formatter"
        raise RuntimeError(msg)
    return _format_issue_number(value)


def _filesize(value: int) -> str:
    if _format_filesize is None:
        msg = "dashboard routes have not been configured with a filesize formatter"
        raise RuntimeError(msg)
    return _format_filesize(value)


def _client_label(client_type: str) -> str:
    if _download_client_label is None:
        msg = "dashboard routes have not been configured with a client labeler"
        raise RuntimeError(msg)
    return _download_client_label(client_type)


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def dashboard(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Render the dashboard as an executive operations briefing."""
    phase_started = time.monotonic()
    dashboard_payload = await load_dashboard_intelligence(session, allow_rollup_refresh=True)
    request.state.dashboard_intelligence_ms = round(
        (time.monotonic() - phase_started) * 1000,
        2,
    )

    phase_started = time.monotonic()
    dashboard_view = await build_dashboard_view(session, dashboard_payload)
    request.state.dashboard_view_ms = round((time.monotonic() - phase_started) * 1000, 2)

    phase_started = time.monotonic()
    continue_reading = await load_dashboard_continue_reading(session, user_id=user.id)
    request.state.dashboard_reading_ms = round((time.monotonic() - phase_started) * 1000, 2)

    phase_started = time.monotonic()
    response = _templates().TemplateResponse(
        request,
        "pages/dashboard.html",
        _ctx(
            request,
            user,
            dashboard=dashboard_payload,
            dashboard_view=dashboard_view,
            continue_reading=continue_reading,
        ),
    )
    request.state.dashboard_render_ms = round((time.monotonic() - phase_started) * 1000, 2)
    return response


async def load_dashboard_continue_reading(
    session: AsyncSession,
    *,
    user_id: int,
) -> tuple[ReadingIssueCardView, ...]:
    """Load the bounded dashboard shelf without coupling it to operations data."""
    if not get_settings().reader_enabled:
        return ()
    page = await list_continue_reading(
        session,
        user_id=user_id,
        page=1,
        per_page=8,
    )
    return present_reading_issues(page.items, density="dashboard")


@router.get(
    "/htmx/dashboard/continue-reading",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def dashboard_continue_reading_partial(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Render the non-polling private Continue Reading shelf fragment."""
    continue_reading = await load_dashboard_continue_reading(session, user_id=user.id)
    return _templates().TemplateResponse(
        request,
        "partials/dashboard_continue_reading.html",
        _ctx(request, user, continue_reading=continue_reading),
    )


async def load_dashboard_intelligence(
    session: AsyncSession,
    *,
    allow_rollup_refresh: bool,
) -> DashboardIntelligence:
    """Build the dashboard intelligence payload for a route render."""
    from pullbox.services.dashboard_intelligence_service import DashboardIntelligenceService

    service = DashboardIntelligenceService(session)
    return await service.build_dashboard(allow_rollup_refresh=allow_rollup_refresh)


async def load_dashboard_active_download_count(session: AsyncSession) -> int:
    """Return the count used by the downloads gauge and footer strip."""
    return int(await session.scalar(select(func.count(Issue.id)).where(acquiring())) or 0)


async def load_dashboard_download_exceptions(
    session: AsyncSession,
    current_time: datetime,
) -> list[DashboardAlertRowView]:
    """Return recent download failures that need dashboard attention."""
    rows: list[DashboardAlertRowView] = []
    for download, processing, recovery in await download_exceptions(session):
        issue_label = "Issue context unavailable."
        if download.issue is not None and download.issue.series is not None:
            issue_label = (
                f"{download.issue.series.title} · #{_issue_number(download.issue.issue_number)}"
            )

        when = download.updated_at
        retry_at = None
        href = download_recovery_url(download.id)
        state, led_tone = "watch", "amber"
        if recovery:
            state_label = recovery.label
            detail = f"{issue_label} {recovery.message}"
        elif download.state == DownloadState.RETRY_PENDING:
            state_label = "Retry pending"
            detail = f"{issue_label} Pullbox will retry this download."
            retry_at = download.next_retry_at
        elif download.state == DownloadState.PAUSED:
            state_label = "Paused"
            detail = f"{issue_label} Check the download queue before resuming."
        elif processing:
            state_label = "Post-processing"
            reason = last_processing_reason(download)
            advice = {
                "file_metadata": "Library copy saved. Review file metadata.",
                "file_conversion": "Library copy saved. Check conversion settings.",
            }.get(reason or "", "Check the file and recovery options in Post-processing.")
            detail = f"{issue_label} {advice}"
            href = post_processing_history_url(download.id)
        else:
            state, led_tone = "critical", "red"
            state_label = "Failed"
            detail = f"{issue_label} Check the transfer in Downloads history."
            when = download.completed_at or when
            href = "/downloads?" + urlencode({"tab": "history", "search": download.title})

        rows.append(
            DashboardAlertRowView(
                key=f"download-{download.id}",
                led_tone=led_tone,
                title=download.title,
                detail=detail,
                state=state,
                state_label=state_label,
                timing_label=(
                    f"Retry at {format_localtime(retry_at)}"
                    if retry_at and retry_at > current_time
                    else dashboard_relative_time_label(when, current_time)
                ),
                href=href,
            )
        )

    return rows


async def load_dashboard_first_run_counts(session: AsyncSession) -> dict[str, int]:
    """Return first-run summary counts for the onboarding dashboard state."""
    total_series = int((await session.execute(select(func.count(Series.id)))).scalar_one() or 0)
    library, _ = await acquisition_summary(session, datetime.now(get_timezone()).date())
    return {
        "total_series": total_series,
        "total_issues": library.total,
        "wanted_count": library.wanted,
        "owned_count": library.owned,
    }


async def build_dashboard_view(
    session: AsyncSession,
    dashboard: DashboardIntelligence,
) -> DashboardMissionControlView:
    """Build the mission-control dashboard presenter from live app data."""
    current_time = dashboard.freshness
    window_start = current_time - timedelta(days=7)

    series_counts = (
        await session.execute(
            select(
                func.count(Series.id),
                func.coalesce(func.sum(case((Series.monitored.is_(True), 1), else_=0)), 0),
            )
        )
    ).one()
    total_series = int(series_counts[0] or 0)
    monitored_count = int(series_counts[1] or 0)
    paused_count = max(0, total_series - monitored_count)

    library = dashboard.library
    total_issues = library.total
    owned_count = library.owned
    wanted_count = library.wanted
    completion_percent = round(100 * owned_count / total_issues) if total_issues else 0
    monitored_percent = (
        round(100 * library.monitored_owned / library.monitored) if library.monitored else 0
    )

    imported_time_expr = func.coalesce(
        DownloadHistory.imported_at,
        DownloadHistory.completed_at,
        DownloadHistory.updated_at,
    )
    imported_this_week = int(
        (
            await session.execute(
                select(func.count(DownloadHistory.id)).where(
                    or_(
                        DownloadHistory.imported_at.is_not(None),
                        DownloadHistory.state == DownloadState.IMPORTED,
                    ),
                    imported_time_expr >= window_start,
                    imported_time_expr < current_time,
                )
            )
        ).scalar_one()
        or 0
    )

    library_metrics = (
        await session.execute(
            select(
                func.coalesce(func.sum(LibraryFile.file_size), 0),
                func.coalesce(
                    func.sum(
                        case(
                            (LibraryFile.file_modified_at >= window_start, LibraryFile.file_size),
                            else_=0,
                        )
                    ),
                    0,
                ),
            )
        )
    ).one()
    library_size_bytes = int(library_metrics[0] or 0)
    weekly_library_growth_bytes = int(library_metrics[1] or 0)

    active_download_count = dashboard.live_pulse.active_downloads
    download_exceptions = tuple(await load_dashboard_download_exceptions(session, current_time))
    recent_activity = tuple(await load_dashboard_recent_activity(session, current_time))
    alerts = tuple(build_dashboard_alert_rows(dashboard))
    search_quality_percent, search_quality_delta = await load_dashboard_search_quality(
        session,
        window_start=window_start,
        current_time=current_time,
        first_run=dashboard.is_first_run,
    )
    storage_free_bytes, storage_delta = await load_dashboard_storage_strip(session, dashboard)

    gauges = (
        DashboardGaugeView(
            key="completion",
            label="Library",
            description=f"{owned_count:,} of {total_issues:,} issues owned across all series",
            value_label=f"{completion_percent}%",
            tone=dashboard_completion_tone(completion_percent),
            stroke_offset=dashboard_gauge_offset(
                (completion_percent / 100.0) if completion_percent > 0 else 0.0
            ),
        ),
        DashboardGaugeView(
            key="monitored",
            label="Monitored",
            description=(
                f"{library.monitored_owned:,} of {library.monitored:,} issues owned "
                "in monitored series"
            ),
            value_label=f"{monitored_percent}%" if library.monitored else "—",
            tone=dashboard_completion_tone(monitored_percent) if library.monitored else "neutral",
            stroke_offset=dashboard_gauge_offset(monitored_percent / 100.0),
        ),
        DashboardGaugeView(
            key="wanted",
            label="Wanted",
            description="Wanted issues on monitored series without a file or active acquisition",
            value_label=str(wanted_count),
            tone="info",
            stroke_offset=dashboard_gauge_offset(
                (wanted_count / library.monitored) if library.monitored else 0.0
            ),
        ),
        DashboardGaugeView(
            key="downloads",
            label="Acquiring",
            description="Issues in progress, including paused, retrying and awaiting import",
            value_label=str(active_download_count),
            tone="warning" if active_download_count > 0 else "neutral",
            stroke_offset=dashboard_gauge_offset(min(active_download_count / 10.0, 1.0)),
        ),
        DashboardGaugeView(
            key="health",
            label="Health",
            value_label=(
                "✓"
                if dashboard.live_pulse.health_alerts <= 0
                else str(dashboard.live_pulse.health_alerts)
            ),
            tone="success" if dashboard.live_pulse.health_alerts <= 0 else "danger",
            stroke_offset=dashboard_gauge_offset(
                1.0
                if dashboard.live_pulse.health_alerts <= 0
                else min(dashboard.live_pulse.health_alerts / 6.0, 1.0)
            ),
        ),
    )

    scoreboard = (
        DashboardScoreboardItemView(
            key="series",
            label="Series",
            value_label=str(total_series),
            delta_label=(
                f"{monitored_count} monitored · {paused_count} paused"
                if total_series > 0
                else "Collecting baseline"
            ),
        ),
        DashboardScoreboardItemView(
            key="issues-owned",
            label="Issues Owned",
            value_label=f"{owned_count:,}",
            delta_label=dashboard_weekly_count_delta(imported_this_week, dashboard.is_first_run),
        ),
        DashboardScoreboardItemView(
            key="library-size",
            label="Library Size",
            value_label=_filesize(library_size_bytes),
            delta_label=(
                f"+{_filesize(weekly_library_growth_bytes)} this week"
                if weekly_library_growth_bytes > 0
                else (
                    "Collecting baseline" if dashboard.is_first_run else "No file growth this week"
                )
            ),
        ),
        DashboardScoreboardItemView(
            key="storage-free",
            label="Storage Free",
            value_label=_filesize(storage_free_bytes),
            delta_label=storage_delta,
        ),
        DashboardScoreboardItemView(
            key="search-quality",
            label="Search Quality",
            value_label=search_quality_percent,
            delta_label=search_quality_delta,
        ),
    )

    footer = DashboardFooterStripView(
        monitored_count=monitored_count,
        alert_count=len(alerts),
        active_download_count=active_download_count,
        completion_percent=completion_percent,
    )

    return DashboardMissionControlView(
        gauges=gauges,
        scoreboard=scoreboard,
        alerts=alerts,
        download_exceptions=download_exceptions,
        recent_activity=recent_activity,
        footer=footer,
        all_clear=(len(alerts) == 0 and len(download_exceptions) == 0),
    )


def build_dashboard_alert_rows(
    dashboard: DashboardIntelligence,
) -> list[DashboardAlertRowView]:
    """Keep explicit decisions independent of the ranked operational alerts."""
    rows: list[DashboardAlertRowView] = []
    debt = dashboard.review_debt
    for lane in debt.lanes:
        tab = "recovery" if lane.recovery else "queue"
        scope = f"&search=series:{lane.series_id}" if lane.series_id else ""
        label = count_label(lane.issues, singular="issue")
        rows.append(
            DashboardAlertRowView(
                key="download-recovery" if lane.recovery else "review-matches",
                led_tone="amber",
                title="Download recovery" if lane.recovery else "Review matches in Intervention",
                detail=f"{lane.series_title} · {label}" if lane.series_title else label,
                state="watch",
                state_label="Needs review",
                timing_label=oldest_age_label(lane.oldest_at, dashboard.freshness),
                href=f"/intervention?tab={tab}{scope}",
            )
        )
    if dashboard.library.checks:
        rows.append(
            DashboardAlertRowView(
                key="issue-checks",
                led_tone="amber",
                title="Check issue records",
                detail=(
                    f"{count_label(dashboard.library.checks, singular='issue')} "
                    "without a verified file or transfer."
                ),
                state="watch",
                state_label="Needs review",
                timing_label="Open",
                href="/pull-list?filter=review",
            )
        )
    if debt.unmatched_backlog or debt.suggestions:
        rows.append(
            DashboardAlertRowView(
                key="import-review",
                led_tone="amber",
                title="Review imported files",
                detail=(
                    f"Unmatched files: {debt.unmatched_backlog}. "
                    f"Pending suggestions: {debt.suggestions}."
                ),
                state="watch",
                state_label="Needs review",
                timing_label="Open",
                href="/import?tab=follow-up",
            )
        )
    visible = [
        priority
        for priority in dashboard.priorities
        if priority.score >= 40 and priority.key not in {"review-debt-aging", "unmatched-growth"}
    ]
    for priority in visible[:5]:
        rows.append(
            DashboardAlertRowView(
                key=priority.key,
                led_tone=dashboard_led_tone(priority.state),
                title=priority.title,
                detail=priority.evidence,
                state=priority.state,
                state_label=priority.state_label,
                timing_label=priority.time_label,
                href=priority.cta_href,
                also_arcs=priority.also_arcs,
            )
        )
    return rows


async def load_dashboard_search_quality(
    session: AsyncSession,
    *,
    window_start: datetime,
    current_time: datetime,
    first_run: bool,
) -> tuple[str, str]:
    """Return the search-quality scoreboard value and delta label."""
    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(SearchLog.results_found), 0),
                func.coalesce(func.sum(SearchLog.results_grabbed + SearchLog.results_queued), 0),
                func.coalesce(func.sum(SearchLog.results_rejected), 0),
            ).where(SearchLog.created_at >= window_start, SearchLog.created_at < current_time)
        )
    ).one()

    found_count = int(row[0] or 0)
    matched_count = int(row[1] or 0)
    rejected_count = int(row[2] or 0)
    if found_count <= 0:
        return ("—", "Collecting baseline" if first_run else "No search results this week")

    quality_rate = round((matched_count / found_count) * 100)
    rejection_rate = round((rejected_count / found_count) * 100)
    return (f"{quality_rate}%", f"{rejection_rate}% rejection rate")


async def load_dashboard_storage_strip(
    session: AsyncSession,
    dashboard: DashboardIntelligence,
) -> tuple[int, str]:
    """Return storage-free bytes plus the runway label for the scoreboard."""
    storage_path = await resolve_dashboard_storage_path(session)
    try:
        free_bytes = int(shutil.disk_usage(storage_path).free)
    except OSError as exc:
        logger.warning(
            "dashboard.storage_usage.disk_usage_failed",
            path=str(storage_path),
            error=str(exc),
        )
        free_bytes = 0
    storage_card = next(
        (scorecard for scorecard in dashboard.scorecards if scorecard.key == "storage-runway"),
        None,
    )
    if storage_card is None:
        return (free_bytes, "Runway unavailable")
    return (free_bytes, storage_card.value_label)


async def load_dashboard_recent_activity(
    session: AsyncSession,
    current_time: datetime,
) -> list[DashboardRecentActivityItemView]:
    """Build the recent outcomes feed shown under the dashboard tables."""
    recent_items: list[tuple[datetime, DashboardRecentActivityItemView]] = []

    download_rows = (
        (
            await session.execute(
                select(DownloadHistory)
                .options(joinedload(DownloadHistory.issue).joinedload(Issue.series))
                .where(
                    or_(
                        DownloadHistory.imported_at.is_not(None),
                        DownloadHistory.state.in_(
                            (DownloadState.COMPLETED, DownloadState.IMPORTED)
                        ),
                    )
                )
                .order_by(
                    func.coalesce(
                        DownloadHistory.imported_at,
                        DownloadHistory.completed_at,
                        DownloadHistory.updated_at,
                    ).desc()
                )
                .limit(6)
            )
        )
        .scalars()
        .all()
    )

    for download in download_rows:
        activity_item = build_download_recent_activity_item(
            download,
            current_time,
            format_issue_number=_issue_number,
            download_client_label=_client_label,
        )
        if activity_item is not None:
            recent_items.append(activity_item)

    import_rows = (
        (
            await session.execute(
                select(ImportJob)
                .where(ImportJob.status.in_((ImportJobStatus.COMPLETED, ImportJobStatus.FAILED)))
                .order_by(func.coalesce(ImportJob.import_completed_at, ImportJob.updated_at).desc())
                .limit(4)
            )
        )
        .scalars()
        .all()
    )

    for job in import_rows:
        activity_item = build_import_recent_activity_item(job, current_time)
        if activity_item is not None:
            recent_items.append(activity_item)

    recent_items.sort(key=lambda item: item[0], reverse=True)
    return [item for _, item in recent_items[:5]]


@router.get(
    "/htmx/dashboard/briefing",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def dashboard_briefing_partial(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Return the mission-control header fragment for HTMX refreshes."""
    dashboard_payload = await load_dashboard_intelligence(session, allow_rollup_refresh=True)
    dashboard_view = await build_dashboard_view(session, dashboard_payload)
    return _templates().TemplateResponse(
        request,
        "partials/dashboard_briefing.html",
        _ctx(request, user, dashboard=dashboard_payload, dashboard_view=dashboard_view),
    )


@router.get(
    "/htmx/dashboard/live-pulse",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def dashboard_live_pulse_partial(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Return the compact live-pulse fragment for HTMX refreshes."""
    dashboard_payload = await load_dashboard_intelligence(session, allow_rollup_refresh=False)
    return _templates().TemplateResponse(
        request,
        "partials/dashboard_live_pulse.html",
        _ctx(request, user, dashboard=dashboard_payload),
    )


@router.get(
    "/htmx/dashboard/scoreboard",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def dashboard_scoreboard_partial(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Return the operating scoreboard fragment for HTMX refreshes."""
    dashboard_payload = await load_dashboard_intelligence(session, allow_rollup_refresh=False)
    dashboard_view = await build_dashboard_view(session, dashboard_payload)
    return _templates().TemplateResponse(
        request,
        "partials/dashboard_scoreboard.html",
        _ctx(request, user, dashboard=dashboard_payload, dashboard_view=dashboard_view),
    )


@router.get(
    "/htmx/dashboard/priorities",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def dashboard_priorities_partial(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Return the mission-control alerts table fragment for HTMX refreshes."""
    dashboard_payload = await load_dashboard_intelligence(session, allow_rollup_refresh=False)
    dashboard_view = await build_dashboard_view(session, dashboard_payload)
    return _templates().TemplateResponse(
        request,
        "partials/dashboard_attention.html",
        _ctx(
            request,
            user,
            dashboard=dashboard_payload,
            dashboard_view=dashboard_view,
            refresh_footer=True,
        ),
    )


@router.get(
    "/htmx/dashboard/watchlist",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def dashboard_watchlist_partial(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Return the 7-day watchlist fragment for HTMX refreshes."""
    dashboard_payload = await load_dashboard_intelligence(session, allow_rollup_refresh=False)
    return _templates().TemplateResponse(
        request,
        "partials/dashboard_watchlist.html",
        _ctx(request, user, dashboard=dashboard_payload),
    )


@router.get(
    "/htmx/dashboard/exceptions",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def dashboard_exceptions_partial(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Return the aggregated exceptions fragment for HTMX refreshes."""
    dashboard_payload = await load_dashboard_intelligence(session, allow_rollup_refresh=False)
    return _templates().TemplateResponse(
        request,
        "partials/dashboard_exceptions.html",
        _ctx(request, user, dashboard=dashboard_payload),
    )


@router.get(
    "/htmx/dashboard/download-exceptions-panel",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def dashboard_download_exceptions_panel_partial(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Return the dashboard download-exceptions fragment for HTMX refreshes."""
    dashboard_payload = await load_dashboard_intelligence(session, allow_rollup_refresh=False)
    dashboard_view = await build_dashboard_view(session, dashboard_payload)
    return _templates().TemplateResponse(
        request,
        "partials/dashboard_download_exceptions_panel.html",
        _ctx(request, user, dashboard=dashboard_payload, dashboard_view=dashboard_view),
    )


@router.get(
    "/htmx/dashboard/recent-activity",
    response_class=HTMLResponse,
    include_in_schema=False,
)
async def dashboard_recent_activity_partial(
    request: Request,
    user: AuthenticatedUser,
    session: DbSession,
) -> Response:
    """Return the recent activity feed fragment for HTMX refreshes."""
    dashboard_payload = await load_dashboard_intelligence(session, allow_rollup_refresh=False)
    dashboard_view = await build_dashboard_view(session, dashboard_payload)
    return _templates().TemplateResponse(
        request,
        "partials/dashboard_recent_activity.html",
        _ctx(request, user, dashboard=dashboard_payload, dashboard_view=dashboard_view),
    )
