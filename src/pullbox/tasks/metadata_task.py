"""Source-aware metadata sweeps with bounded batches and atomic library progress."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import or_, select

from pullbox.config import get_settings
from pullbox.core.config_resolver import get_int_setting, load_system_config_values, parse_bool
from pullbox.core.exceptions import ProviderError
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.core.metadata_scheduling import background_sync
from pullbox.core.scheduler import TaskExecutionResult, get_scheduler
from pullbox.core.sqlite_lock import is_sqlite_locked_error
from pullbox.database import get_session_factory
from pullbox.models.series import IssueCatalogState, Series
from pullbox.providers.metadata.comicvine import ComicVineError
from pullbox.providers.metadata.locg import CatalogPendingError, LocgDiscovery
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services.metadata_daily_sync import sync_scheduled_issue_catalog
from pullbox.services.metadata_scheduled_refresh import (
    ScheduledLocg,
    ScheduledSeriesRefresh,
    refresh_scheduled_series,
    scheduled_series_eligibility,
)
from pullbox.services.metadata_series_refresh import SeriesRefreshError, refresh_series_artwork
from pullbox.services.metadata_series_retry import (
    admit_retry,
    prune_retries,
    retry_candidates,
    retry_deadline,
    retry_runtime,
    settle_retry,
    timed_retry,
)
from pullbox.services.series_metadata_links import SOURCE_LABELS
from pullbox.services.series_sync_waits import ProviderWaitError
from pullbox.tasks.metadata_sweep_state import (
    SweepException,
    save_sweep,
    schedule_sweep,
    start_sweep,
)

logger = structlog.get_logger(__name__)

_METADATA_BATCH_SIZE = 25
_METADATA_BATCH_SECONDS = 120.0
_METADATA_SERIES_SECONDS = 900.0


_locg: LocgDiscovery | None = None


def scheduled_locg() -> LocgDiscovery | None:
    return _locg


def bind_scheduled_locg(reader: LocgDiscovery | None) -> None:
    """Share the app's reader, cache, admission lane and limits; never build a second client."""
    global _locg
    _locg = reader


def _reviews(sid: int, result: ScheduledSeriesRefresh) -> list[SweepException]:
    entries = []
    for match in result.matches:
        provider = "LOCG" if match.source == "locg" else SOURCE_LABELS[match.source]
        entries.append(
            SweepException(sid, f"Compare the {provider} match in Link provider.", match.issue_id)
        )
    if (
        result.notices
        and not entries
        and not any(timed_retry(outcome) for outcome in result.outcomes)
    ):
        entries.append(SweepException(sid, _reason(result.notices[0])))
    return entries


def _reason(message: str) -> str:
    # Only authored messages reach the task history, never external text or credentials.
    if "Metron" in message and "identity checks" in message:
        return "Metron verification limit reached. Review issue links."
    if "unnumbered" in message:
        return "Check the GCD edition and printing before linking."
    if "GCD" in message and "catalog" in message:
        return "Check the GCD catalog and series link."
    if "LOCG" in message:
        return "Check the LOCG link and access in Metadata settings."
    return "Review provider links and the issue catalog."


def _provider_pause_seconds(exc: Exception) -> float | None:
    if isinstance(exc, ProviderWaitError):
        return max(60, exc.seconds)
    if isinstance(exc, CatalogPendingError):
        return max(60, int(str(exc.progress["wait_seconds"])))
    if is_sqlite_locked_error(exc):
        return 60
    if isinstance(exc, TimeoutError):
        return 300
    if isinstance(exc, SeriesRefreshError):
        if exc.retry_after_seconds is not None:
            return float(max(60, exc.retry_after_seconds))
        delays = [
            max(
                60,
                outcome.retry_after_seconds
                or (3600 if outcome.status is SourceStatus.RATE_LIMITED else 300),
            )
            for outcome in exc.outcomes
            if timed_retry(outcome)
        ]
        return float(min(delays)) if delays else None
    details = exc.details or {} if isinstance(exc, ProviderError) else {}
    status = exc.status_code if isinstance(exc, ComicVineError) else details.get("status_code")
    retryable = exc.retryable if isinstance(exc, ComicVineError) else details.get("retryable")
    if status in {100, 107, 401, 403, 420, 429}:
        retry = (
            exc.retry_after_seconds
            if isinstance(exc, ComicVineError)
            else details.get("retry_after_seconds")
        )
        return float(retry) if retry else 3600
    return 300 if retryable else None


async def _run_metadata_sweep(task_id: str) -> TaskExecutionResult:
    settings = get_settings()
    factory = get_session_factory()
    started = time.monotonic()
    async with factory() as session:
        config = await load_system_config_values(
            session,
            ("metadata_refresh_days", "metadata_sync_unmonitored", "metadata_scheduled_locg_live"),
        )
        refresh_days = min(90, max(1, get_int_setting(config, "metadata_refresh_days", 7)))
        reader = _locg if locg_enabled() else None
        eligible = await scheduled_series_eligibility(
            session,
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
            include_locg=reader is not None,
        )
        if task_id == "refresh_metadata" or not parse_bool(config["metadata_sync_unmonitored"]):
            eligible = eligible & Series.monitored.is_(True)
        normal = eligible & (Series.issue_catalog_state != IssueCatalogState.HYDRATING)
        if task_id == "refresh_metadata":
            normal &= or_(
                Series.metadata_last_refreshed.is_(None),
                Series.metadata_last_refreshed < datetime.now(UTC) - timedelta(days=refresh_days),
            )
        state = await start_sweep(session, task_id, eligible=normal)
        await prune_retries(session, task_id, eligible)
        runtime = await retry_runtime(session, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled)
        predicates = [
            normal,
            Series.id > state.cursor,
            Series.id <= state.upper_bound,
        ]
        ids = list(
            await session.scalars(
                select(Series.id)
                .where(*predicates)
                .order_by(Series.id)
                .limit(_METADATA_BATCH_SIZE + 1)
            )
        )
        pending = await retry_candidates(session, task_id, runtime, limit=_METADATA_BATCH_SIZE)
        due = (
            list(
                await session.scalars(
                    select(Series.id)
                    .where(
                        eligible,
                        Series.id.in_(pending),
                        Series.issue_catalog_state != IssueCatalogState.HYDRATING,
                    )
                    .order_by(Series.id)
                )
            )
            if pending
            else []
        )
        if not ids and not due:
            deadline = await retry_deadline(session, task_id, runtime)
            state.active = deadline is not None
            if not state.active:
                state.ended_at = datetime.now(UTC).timestamp()
                state.wait_reason = ""
            state.retry_at = deadline.timestamp() if deadline else 0
            await save_sweep(session, task_id, state)
            await session.commit()
            schedule_sweep(task_id, state)
            return state.result()

        schedule_sweep(task_id, state)
        if state.retry_at > datetime.now(UTC).timestamp() and not due:
            await session.commit()
            return state.result()
        if state.wait_reason or state.retry_at:
            state.wait_reason = ""
            state.retry_at = 0
            await save_sweep(session, task_id, state)
        await session.commit()
        state.batches += 1
        state.wait_reason = ""
        # Reserve space for both fresh work and overdue retries, avoiding starvation.
        quota = max(1, _METADATA_BATCH_SIZE // 2) if due else _METADATA_BATCH_SIZE
        work = [(sid, False) for sid in ids[:quota]]
        selected = {sid for sid, _ in work}
        work.extend((sid, True) for sid in due if sid not in selected)
        processed = normal_done = failed = new_issues = 0
        paused = False
        for series_id, retry_only in work[:_METADATA_BATCH_SIZE]:
            if processed and time.monotonic() - started >= _METADATA_BATCH_SECONDS:
                break
            previous_cursor = state.cursor
            admission = await admit_retry(
                session,
                task_id,
                series_id,
                gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
                retry_only=retry_only,
            )
            if retry_only and not admission.registry.runtime:
                await session.rollback()
                continue
            refreshed: ScheduledSeriesRefresh | None = None
            locg = None
            if (
                reader
                and locg_enabled()
                and (not retry_only or any(t.source == "*" for t in admission.tokens))
            ):
                locg = ScheduledLocg(reader, parse_bool(config["metadata_scheduled_locg_live"]))
            committing = False
            try:
                async with asyncio.timeout(_METADATA_SERIES_SECONDS):
                    with background_sync():
                        refreshed = (
                            await refresh_scheduled_series(
                                session, series_id, registry=admission.registry, locg=locg
                            )
                            if task_id == "refresh_metadata"
                            else await sync_scheduled_issue_catalog(
                                session,
                                series_id,
                                refresh_days=refresh_days,
                                registry=admission.registry,
                                locg=locg,
                            )
                        )
                committing = True
                await settle_retry(
                    session, task_id, series_id, admission, outcomes=refreshed.outcomes
                )
                if not retry_only:
                    state.cursor = series_id
                    state.checked += 1
                state.skipped += int(refreshed.skipped)
                state.added += refreshed.added
                state.record(_reviews(series_id, refreshed))
                state.retry_at = 0
                await save_sweep(session, task_id, state)
                await session.commit()
            except Exception as exc:
                refreshed = None
                await session.rollback()
                state.cursor = previous_cursor
                if committing:
                    # A failed atomic write must leave the previous cursor/retry intact.
                    raise
                if is_sqlite_locked_error(exc):
                    state.wait_reason = "Waiting for the database"
                    state.retry_at = (datetime.now(UTC) + timedelta(seconds=60)).timestamp()
                    await save_sweep(session, task_id, state)
                    await session.commit()
                    paused = True
                    logger.warning(
                        "metadata_sweep_paused",
                        task_id=task_id,
                        series_id=series_id,
                        retry_seconds=60,
                        failure_type=type(exc).__name__,
                    )
                    break
                outcomes = exc.outcomes if isinstance(exc, SeriesRefreshError) else ()
                delay = _provider_pause_seconds(exc)
                await settle_retry(
                    session,
                    task_id,
                    series_id,
                    admission,
                    outcomes=outcomes,
                    retry_seconds=delay if not outcomes else None,
                )
                if not retry_only:
                    state.cursor = series_id
                    state.checked += 1
                if delay:
                    state.wait_reason = (
                        "Waiting for LOCG catalog pages"
                        if isinstance(exc, CatalogPendingError)
                        else f"Waiting for {exc.provider}: {exc.reason}"
                        if isinstance(exc, ProviderWaitError)
                        else "Waiting for provider retry"
                    )
                else:
                    if any(o.status is SourceStatus.AUTHENTICATION_FAILED for o in outcomes):
                        reason = "Check credentials in Metadata settings."
                    elif local := next(
                        (
                            o
                            for o in outcomes
                            if o.status is SourceStatus.UNAVAILABLE and not timed_retry(o)
                        ),
                        None,
                    ):
                        reason = (
                            f"Check the {SOURCE_LABELS[local.source]} catalog in Metadata settings."
                        )
                    elif isinstance(exc, SeriesRefreshError):
                        reason = _reason(str(exc))
                    else:
                        reason = "Check System logs for this series and task."
                    state.record(
                        [SweepException(series_id, reason)],
                        failed=not isinstance(exc, SeriesRefreshError),
                    )
                state.retry_at = 0
                await save_sweep(session, task_id, state)
                await session.commit()
                failed += int(not delay and not isinstance(exc, SeriesRefreshError))
                if isinstance(exc, (CatalogPendingError, ProviderWaitError)):
                    logger.info(
                        "metadata_catalog_continuation",
                        task_id=task_id,
                        series_id=series_id,
                        provider="locg",
                        retry_seconds=delay,
                    )
                elif isinstance(exc, SeriesRefreshError):
                    logger.warning(
                        f"{task_id}_series_deferred" if delay else f"{task_id}_series_needs_review",
                        series_id=series_id,
                        reason=state.wait_reason if delay else reason,
                        source_statuses={item.source.value: item.status.value for item in outcomes},
                    )
                elif delay:
                    logger.info(
                        f"{task_id}_series_deferred", series_id=series_id, retry_seconds=delay
                    )
                else:
                    logger.exception(f"{task_id}_series_failed", series_id=series_id)
            processed += 1
            normal_done += int(not retry_only)
            # Issue writes, deferred source work and sweep progress precede search.
            if refreshed is not None:
                new_issues += refreshed.added
                if refreshed.search_wanted:
                    _schedule_new_issue_search(series_id)
                if refreshed.cover_url:
                    await refresh_series_artwork(
                        session, series_id, refreshed.cover_url, refreshed.covers
                    )

        deadline = await retry_deadline(session, task_id, runtime)
        more = normal_done < len(ids)
        state.active = paused or more or deadline is not None
        if not paused:
            state.retry_at = 0 if more or deadline is None else deadline.timestamp()
            state.wait_reason = (
                "Next batch"
                if more
                else (state.wait_reason or "Waiting for provider retry")
                if deadline
                else ""
            )
        if not state.active:
            state.ended_at = datetime.now(UTC).timestamp()
        await save_sweep(session, task_id, state)
        await session.commit()
    schedule_sweep(task_id, state)
    logger.info(
        f"{task_id}_batch_complete",
        series_checked=processed,
        new_issues=new_issues,
        failed=failed,
        cursor=state.cursor,
        upper_bound=state.upper_bound,
        waiting=state.active,
        sweep_checked=state.checked,
        sweep_failed=state.failed,
        sweep_review=state.reviews,
        sweep_status=state.result().status,
    )
    return state.result()


def _schedule_new_issue_search(series_id: int) -> None:
    from pullbox.tasks.search_task import search_series_issues

    get_scheduler()._scheduler.add_job(
        search_series_issues,
        trigger="date",
        args=[series_id],
        id=f"search_new_{series_id}_{int(time.time())}",
        misfire_grace_time=300,
    )


async def sync_new_issues() -> TaskExecutionResult:
    """Check monitored catalogs, plus unmonitored catalogs when explicitly requested."""
    return await _run_metadata_sweep("sync_new_issues")


async def refresh_metadata() -> TaskExecutionResult:
    """Resume a bounded sweep of stale monitored-series metadata."""
    return await _run_metadata_sweep("refresh_metadata")
