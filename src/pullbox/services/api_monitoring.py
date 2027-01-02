"""Review and confirm exactly one Pull List change or cached release Watch."""

from datetime import UTC, datetime

import structlog
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import false, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.events import IssueWanted, get_event_bus
from pullbox.core.exceptions import PullboxError
from pullbox.core.operation_logging import committed_event
from pullbox.models.library import LibraryRoot
from pullbox.models.series import Series
from pullbox.models.series_interest import SeriesInterest, SeriesInterestState
from pullbox.schemas.api_monitoring import (
    CancelWatchPreview,
    ConfirmMonitoring,
    ConfirmWatch,
    MonitoringPreview,
    MonitoringResult,
    WatchPreview,
    WatchRecord,
    WatchRequest,
)
from pullbox.schemas.series import SeriesMonitorSelection
from pullbox.schemas.whats_new import WhatsNewWatchRequest
from pullbox.services import series_interest, whats_new_listing
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.library_root_management import available_add_series_roots
from pullbox.services.series_monitoring import (
    MonitoringChangedError,
    MonitoringPlan,
    monitoring_plan,
    transition_issues,
)
from pullbox.services.whats_new_actions import (
    WhatsNewSelectionError,
    load_release_selection,
    release_series_id,
)
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from pullbox.services.whats_new_editions import positive_id
from pullbox.services.whats_new_exact_add import lock_current_release_feeds
from pullbox.services.whats_new_grab import cache_fingerprint

logger = structlog.get_logger(__name__)


def _changed() -> PullboxError:
    return PullboxError(
        "Monitoring or release evidence changed. Preview the action again.",
        "MONITORING_CHANGED",
        409,
    )


def _signer(key: ApiPrincipal, purpose: str) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        get_application_secret(), salt=f"api-v2-monitoring:{key.user_id}:{key.key_id}:{purpose}"
    )


async def reserve_writer(db: AsyncSession) -> None:
    # SQLite ignores FOR UPDATE. Reserve the writer before re-reading the reviewed rows.
    if db.get_bind().dialect.name == "sqlite":
        await db.execute(update(Series).where(false()).values(monitored=Series.monitored))


async def _plan(
    db: AsyncSession,
    key: ApiPrincipal,
    series_id: int,
    monitored: bool,
    confirmation: str | None = None,
) -> MonitoringPlan:
    version = select(Series.updated_at).where(Series.id == series_id)
    if confirmation is not None:
        await reserve_writer(db)
        version = version.with_for_update()
    revision = await db.scalar(version)
    if revision is None:
        raise _changed()
    try:
        plan = await monitoring_plan(
            db,
            SeriesMonitorSelection(series_ids=[series_id], monitored=monitored),
            key.user_id,
            confirm=confirmation,
            signer=_signer(key, f"series:{series_id}:{revision.isoformat()}"),
        )
    except MonitoringChangedError as exc:
        raise _changed() from exc
    if plan.series_changes != {series_id}:
        raise _changed()
    return plan


async def preview_monitoring(
    db: AsyncSession, key: ApiPrincipal, series_id: int, monitored: bool
) -> MonitoringPreview:
    preview = (await _plan(db, key, series_id, monitored)).preview
    return MonitoringPreview(
        series_id=series_id,
        monitored=monitored,
        title=preview.titles[0],
        issue_changes=preview.issue_changes,
        reactivated=preview.reactivated,
        eligible_now=preview.eligible_now,
        waiting_release=preview.waiting_release,
        waiting_review=preview.waiting_review,
        arc_monitored=preview.arc_monitored,
        requires_acquisition_confirmation=monitored,
        confirmation=preview.token,
    )


async def apply_monitoring(
    db: AsyncSession, key: ApiPrincipal, series_id: int, body: ConfirmMonitoring
) -> MonitoringResult:
    plan = await _plan(db, key, series_id, body.monitored, body.confirmation)
    changed = await db.scalar(
        update(Series)
        .where(Series.id == series_id, Series.monitored != body.monitored)
        .values(monitored=body.monitored, updated_at=datetime.now(UTC))
        .returning(Series.id)
    )
    transitions = await transition_issues(db, [series_id], enabled=body.monitored)
    if changed != series_id or set(transitions) != plan.transitions:
        await db.rollback()
        raise _changed()
    committed_event(
        db,
        logger,
        "series_monitoring_toggled",
        series_id=series_id,
        monitored=body.monitored,
        issues_updated=len(transitions),
    )
    await db.commit()
    if body.monitored:
        for issue_id, owner in transitions:
            await get_event_bus().emit(IssueWanted(issue_id=issue_id, series_id=owner))
    return MonitoringResult(
        series_id=series_id, monitored=body.monitored, issue_changes=len(transitions)
    )


def record(row: SeriesInterest) -> WatchRecord:
    return WatchRecord(
        id=row.id,
        state=row.state,
        locg_series_id=row.source_series_id,
        title=row.title_snapshot,
        publisher=row.publisher_snapshot,
        year=row.year_snapshot,
        next_known_release_date=row.next_known_release_date,
        library_root_id=row.target_library_root_id,
    )


def _watch_proof(
    key: ApiPrincipal,
    action: str,
    row: SeriesInterest | None,
    confirmation: str | None,
    **evidence: object,
) -> str:
    if row:
        evidence.update(
            watch=record(row).model_dump(),
            created=row.created_at,
            updated=row.updated_at,
            resolved=row.resolved_series_id,
        )
    return monitoring_proof(key, action, confirmation, **evidence)


def monitoring_proof(
    key: ApiPrincipal, action: str, confirmation: str | None, **evidence: object
) -> str:
    """Only the digest is sent to the client, never paths or cached provider data."""
    digest = cache_fingerprint(evidence)
    signer = _signer(key, action)
    if confirmation is not None:
        try:
            if signer.loads(confirmation, max_age=900) != digest:
                raise _changed()
        except BadData as exc:
            raise _changed() from exc
    return signer.dumps(digest)


async def _watch_plan(
    db: AsyncSession, key: ApiPrincipal, body: WatchRequest, confirmation: str | None = None
) -> tuple[WatchPreview, WhatsNewWatchRequest]:
    if confirmation is not None:
        await reserve_writer(db)
    cache = WhatsNewCacheService()
    current = await cache.get_latest_current_week(db)
    upcoming = await cache.get_upcoming(db)
    await lock_current_release_feeds(db, current, upcoming)
    feed = upcoming if body.window == "upcoming" else current
    if not feed or cache.is_stale(feed) or feed.fetched_at > datetime.now(UTC):
        raise PullboxError(
            "Choose a fresh cached release before creating a Watch.", "WATCH_FEED_UNAVAILABLE", 409
        )

    rows = [
        row
        for row in whats_new_listing.payload_view(feed.payload).get("issues", [])
        if positive_id(row.get("locg_issue_id")) == body.locg_issue_id
    ]
    if len(rows) != 1 or rows[0].get("_ambiguous_primary") or rows[0].get("variant_only"):
        raise _changed()
    parent = release_series_id(whats_new_listing.series_action_source(rows[0]))
    context = await load_release_selection(db, feed.id, int(body.locg_issue_id))
    if (
        parent != body.locg_series_id
        or context.locg_series_id != parent
        or not context.store_date
        or not await series_interest.watch_allowed(db, context)
    ):
        raise PullboxError(
            "Watch requires an unpublished, unlinked primary series release.",
            "WATCH_INELIGIBLE",
            409,
        )

    existing = await series_interest.find_watch(db, parent)
    if existing and existing.state != SeriesInterestState.CANCELLED:
        raise _changed()
    root = await db.get(
        LibraryRoot, body.library_root_id, with_for_update=True, populate_existing=True
    )
    if not root or not any(
        r["id"] == root.id for r in await available_add_series_roots(db, require_default=False)
    ):
        raise PullboxError(
            "Choose an available managed library root.", "WATCH_ROOT_UNAVAILABLE", 409
        )
    selection = body.model_dump(include=set(WatchRequest.model_fields))
    proof = _watch_proof(
        key,
        "watch",
        existing,
        confirmation,
        selection=selection,
        root=(root.name, root.path, root.updated_at),
        feeds=[
            (row.id, row.fetched_at, cache_fingerprint(row.payload))
            for row in (current, upcoming)
            if row
        ],
    )
    preview = WatchPreview(
        **selection,
        title=context.title,
        publisher=context.publisher,
        year=context.year,
        store_date=context.store_date,
        library_root_name=root.name,
        confirmation=proof,
    )
    return preview, WhatsNewWatchRequest(selection=context.selection, library_root_id=root.id)


async def preview_watch(db: AsyncSession, key: ApiPrincipal, body: WatchRequest) -> WatchPreview:
    try:
        preview, _ = await _watch_plan(db, key, body)
        return preview
    except WhatsNewSelectionError as exc:
        raise _changed() from exc


async def _finish_watch(db: AsyncSession, row: SeriesInterest) -> WatchRecord:
    # A cancelled Watch can be reused in the same SQLite timestamp second.
    row.updated_at = datetime.now(UTC)
    result = record(row)
    committed_event(db, logger, "series_watch_changed", watch_id=row.id, state=row.state.value)
    await db.commit()
    return result


async def apply_watch(db: AsyncSession, key: ApiPrincipal, body: ConfirmWatch) -> WatchRecord:
    try:
        _, request = await _watch_plan(db, key, body, body.confirmation)
        row = await series_interest.save_watch(db, request, key.user_id)
    except WhatsNewSelectionError as exc:
        raise _changed() from exc
    return await _finish_watch(db, row)


async def review_cancel(
    db: AsyncSession, key: ApiPrincipal, watch_id: int, confirmation: str | None = None
) -> CancelWatchPreview:
    if confirmation is not None:
        await reserve_writer(db)
    row = await db.get(SeriesInterest, watch_id, with_for_update=True, populate_existing=True)
    if not row or row.state not in series_interest.ACTIVE_STATES:
        raise _changed()
    return CancelWatchPreview(
        watch=record(row), confirmation=_watch_proof(key, "cancel", row, confirmation)
    )


async def apply_cancel(
    db: AsyncSession, key: ApiPrincipal, watch_id: int, confirmation: str
) -> WatchRecord:
    await review_cancel(db, key, watch_id, confirmation)
    try:
        row = await series_interest.cancel_watch(db, watch_id, key.user_id)
    except WhatsNewSelectionError as exc:
        raise _changed() from exc
    return await _finish_watch(db, row)
