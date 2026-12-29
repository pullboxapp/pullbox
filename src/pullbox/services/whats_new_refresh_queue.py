"""Refresh queue coordinator for What's New cache refresh requests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

import structlog

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from pullbox.models.whats_new import WhatsNewReleaseCache
    from pullbox.services.whats_new_cache_service import WhatsNewCacheService
    from pullbox.services.whats_new_refresh_service import (
        WhatsNewRefreshResult,
        WhatsNewReleaseClient,
    )

logger = structlog.get_logger(__name__)


class BackgroundTaskSink(Protocol):
    """Subset of FastAPI BackgroundTasks used by the refresh coordinator."""

    def add_task(self, func: Callable[[], Awaitable[None]]) -> None: ...


class RefreshQueueStatus(StrEnum):
    """Possible outcomes when requesting a refresh."""

    QUEUED = "queued"
    ALREADY_RUNNING = "already_running"


class StartupRefreshStatus(StrEnum):
    """Possible outcomes for startup freshness checks."""

    REFRESHED = "refreshed"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass(frozen=True)
class RefreshQueueResult:
    """Result returned by the refresh queue coordinator."""

    status: RefreshQueueStatus
    message: str


@dataclass(frozen=True)
class StartupRefreshResult:
    """Result returned by startup cache freshness checks."""

    status: StartupRefreshStatus
    reason: str


async def noop_refresh_runner() -> None:
    """Placeholder refresh runner until PD-6.4 wires upstream refresh behavior."""


async def _activity(
    factory: async_sessionmaker[AsyncSession],
    started: datetime,
    phase: str,
    result: WhatsNewRefreshResult | None = None,
) -> None:
    from pullbox.models.operation_progress import (
        OperationProgressState as State,
    )
    from pullbox.models.operation_progress import (
        OperationProgressTone,
        OperationProgressType,
    )
    from pullbox.services.operation_progress import (
        OperationProgressUpdate,
        publish_operation_progress,
    )
    from pullbox.services.operation_progress_dispatch import notify_activity_changed

    counts: dict[str, object] = {}
    if result:
        counts.update(
            current_week_count=result.current_week_count,
            upcoming_release_count=result.upcoming_release_count,
            watch_checks=len(result.watch_adds),
        )
    state, message = {
        "feed": (State.RUNNING, "Checking This Week and Coming Soon."),
        "watch": (State.RUNNING, "Releases saved. Checking watched series."),
        "complete": (State.COMPLETED, "Release lists updated."),
        "cancelled": (State.CANCELLED, "Refresh interrupted. Check What's New before retrying."),
        "failed": (
            State.FAILED,
            "Releases saved. Check Watches in Pull List."
            if result
            else "Could not update releases. Retry in What's New.",
        ),
    }[phase]
    update = OperationProgressUpdate(
        operation_type=OperationProgressType.UTILITY,
        operation_key="whats-new:refresh",
        revision=None,
        state=state,
        phase=phase,
        title="Refresh What's New",
        message=message,
        started_at=started,
        detail_snapshot=counts,
        detail_url="/pull-list" if phase == "failed" and result else "/whats-new",
        attention_required=state == State.FAILED,
        tone=OperationProgressTone.WARNING if state == State.FAILED else OperationProgressTone.INFO,
    )
    try:
        async with factory() as session:
            await publish_operation_progress(session, update)
            await session.commit()
        await notify_activity_changed(update)
    except Exception as exc:
        # Reporting failure must not roll back a release or repeat a successful Add.
        logger.warning("whats_new_activity_failed", phase=phase, reason=type(exc).__name__)


async def run_whats_new_refresh(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    client: WhatsNewReleaseClient | None = None,
) -> None:
    """Fetch pullbox-data releases and commit them to the local cache."""

    from pullbox.database import get_session_factory
    from pullbox.services.whats_new_refresh_service import WhatsNewRefreshService
    from pullbox.services.whats_new_watch_add import finish_watch_adds

    factory = session_factory or get_session_factory()
    started = datetime.now(UTC)
    result = None
    await _activity(factory, started, "feed")
    try:
        async with factory() as session:
            try:
                refreshed = await WhatsNewRefreshService(client=client).refresh(session)
                await session.commit()
                result = refreshed
            except BaseException:
                await session.rollback()
                raise
        if result.watch_adds:
            await _activity(factory, started, "watch", result)
            await finish_watch_adds(factory, result.watch_adds)
    except asyncio.CancelledError:
        await _activity(factory, started, "cancelled", result)
        raise
    except Exception as exc:
        logger.warning(
            "whats_new_refresh_failed",
            phase="watch" if result else "feed",
            reason=type(exc).__name__,
        )
        await _activity(factory, started, "failed", result)
        raise
    await _activity(factory, started, "complete", result)
    logger.info(
        "whats_new_refresh_complete",
        current_week_count=result.current_week_count,
        upcoming_release_count=result.upcoming_release_count,
        watch_checks=len(result.watch_adds),
    )


async def refresh_whats_new_cache_if_needed(
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    client: WhatsNewReleaseClient | None = None,
) -> StartupRefreshResult:
    """Refresh the cache at startup when it is missing or stale."""

    from pullbox.config import get_settings
    from pullbox.database import get_session_factory
    from pullbox.services.series_interest import active_watch_series_ids
    from pullbox.services.whats_new_actions import release_series_evidence
    from pullbox.services.whats_new_cache_service import WhatsNewCacheService
    from pullbox.services.whats_new_watch_add import pending_adds

    factory = session_factory or get_session_factory()
    async with factory() as session:
        cache = WhatsNewCacheService()
        current = await cache.get_latest_current_week(session)
        upcoming = await cache.get_upcoming(session)
        reason = _startup_refresh_reason(cache, current, upcoming)
        if (
            reason is None
            and current
            and upcoming
            and get_settings().metadata_whats_new_actions_enabled
            and (watch_ids := await active_watch_series_ids(session, watching_only=True))
        ):
            observed = datetime.now(UTC).date()
            evidence = release_series_evidence(
                current.payload,
                upcoming.payload,
                as_of=(current.fetched_at.date(), upcoming.fetched_at.date()),
                series_ids=watch_ids,
            )
            if await pending_adds(
                session,
                evidence.published_claims,
                observed,
                upcoming.fetched_at,
                interrupted_only=True,
            ):
                # Cached evidence can request a new observation, never authorize a stale Add.
                reason = "pending_watch"
        if reason is None:
            return StartupRefreshResult(status=StartupRefreshStatus.SKIPPED, reason="fresh")

        await session.rollback()
    try:
        await run_whats_new_refresh(session_factory=factory, client=client)
    except Exception as exc:
        logger.warning(
            "whats_new_startup_refresh_failed", reason=reason, failure=type(exc).__name__
        )
        return StartupRefreshResult(status=StartupRefreshStatus.FAILED, reason=reason)
    logger.info("whats_new_startup_refresh_complete", reason=reason)
    return StartupRefreshResult(status=StartupRefreshStatus.REFRESHED, reason=reason)


def _startup_refresh_reason(
    cache: WhatsNewCacheService,
    current: WhatsNewReleaseCache | None,
    upcoming: WhatsNewReleaseCache | None,
) -> str | None:
    if current is None or upcoming is None:
        return "missing"
    if cache.is_stale(current) or cache.is_stale(upcoming):
        return "stale"
    return None


class WhatsNewRefreshCoordinator:
    """Coordinates manual refresh requests and prevents overlapping refreshes."""

    def __init__(
        self,
        *,
        runner: Callable[[], Awaitable[None]] = noop_refresh_runner,
    ) -> None:
        self._runner = runner
        self._lock = asyncio.Lock()
        self._running = False

    async def queue_refresh(self, background_tasks: BackgroundTaskSink) -> RefreshQueueResult:
        """Queue a refresh unless one is already running."""

        async with self._lock:
            if self._running:
                return RefreshQueueResult(
                    status=RefreshQueueStatus.ALREADY_RUNNING,
                    message="What's New refresh is already in progress.",
                )
            self._running = True
            background_tasks.add_task(self._run)
            return RefreshQueueResult(
                status=RefreshQueueStatus.QUEUED,
                message="What's New refresh queued.",
            )

    async def _run(self) -> None:
        try:
            await self._runner()
        finally:
            async with self._lock:
                self._running = False
