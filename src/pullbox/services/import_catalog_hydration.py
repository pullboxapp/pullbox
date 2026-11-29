"""Background catalog hydration helpers for targeted-first imports."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import func, or_, update
from sqlalchemy import select as sa_select

from pullbox.config import get_settings
from pullbox.core.exceptions import ProviderError
from pullbox.core.library_root_resolution import preferred_managed_root_id
from pullbox.models.series import IssueCatalogState, Series
from pullbox.services.import_metadata_priority import catalog_metadata_work
from pullbox.services.import_metadata_progress import (
    catalog_hydration_import_job_ids,
    track_import_metadata_progress,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from sqlalchemy.sql.elements import ColumnElement

logger = structlog.get_logger(__name__)

COMICVINE_BULK_BATCH_SIZE = 100
CATALOG_HYDRATION_RETRY_DELAY = timedelta(hours=2)
_RETRYABLE_ERROR_PREFIX = "Retryable ComicVine hydration failure: "

catalog_hydration_tasks: set[asyncio.Task[None]] = set()
catalog_hydration_retry_tasks: set[asyncio.Task[None]] = set()
_catalog_hydration_semaphore: asyncio.Semaphore | None = None
_catalog_hydration_semaphore_loop: asyncio.AbstractEventLoop | None = None


@dataclass(frozen=True, slots=True)
class CatalogHydrationPlan:
    comicvine_id: int
    library_root_id: int | None
    search_on_add: bool


@dataclass(frozen=True, slots=True)
class PendingCatalogHydration:
    series_id: int
    search_on_add: bool


class _CatalogHydrationDeferredError(Exception):
    """Stop the current drain while a shared provider outage cools down."""


def _is_retryable_provider_error(exc: Exception) -> bool:
    if isinstance(exc, ProviderError):
        details = exc.details if isinstance(exc.details, dict) else {}
        status_code = details.get("status_code")
        return bool(details.get("retryable")) or status_code in {408, 420, 429}
    status_code = getattr(exc, "status_code", None)
    return bool(getattr(exc, "retryable", False)) or status_code in {408, 420, 429}


def _is_retryable_error_text(error: str | None) -> bool:
    normalized = (error or "").casefold()
    return bool(
        normalized.startswith(_RETRYABLE_ERROR_PREFIX.casefold())
        or "http 420" in normalized
        or "http 429" in normalized
        or "rate limit" in normalized
        or "rate limited" in normalized
    )


def reset_catalog_hydration_gate() -> None:
    """Reset the app-local hydration gate for tests and loop restarts."""
    global _catalog_hydration_semaphore, _catalog_hydration_semaphore_loop
    _catalog_hydration_semaphore = None
    _catalog_hydration_semaphore_loop = None


def schedule_catalog_hydration(
    session_factory: async_sessionmaker[AsyncSession] | None,
    *,
    series_service: Any,
    series_id: int,
    search_on_add: bool,
) -> None:
    """Nudge the singleton catalog drain after the Step 4 file-placement hot path."""
    if session_factory is None:
        return
    if _catalog_hydration_methods(series_service) is None:
        return
    for retry_task in tuple(catalog_hydration_retry_tasks):
        if not retry_task.done():
            retry_task.cancel()
    if any(not task.done() for task in catalog_hydration_tasks):
        return

    async def run_hydration() -> None:
        _ = series_id, search_on_add
        while True:
            try:
                await run_pending_catalog_hydration(
                    session_factory,
                    series_service=series_service,
                )
            except Exception as exc:
                logger.warning(
                    "import_catalog_hydration_drain_failed",
                    error=str(exc),
                )
                return
            await asyncio.sleep(0)
            if not await load_pending_catalog_hydration(session_factory, limit=1):
                await ensure_catalog_hydration_retry_scheduled(
                    session_factory,
                    series_service=series_service,
                )
                return

    task = asyncio.create_task(run_hydration())
    catalog_hydration_tasks.add(task)
    task.add_done_callback(catalog_hydration_tasks.discard)


async def ensure_catalog_hydration_retry_scheduled(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    series_service: Any,
) -> None:
    """Wake the catalog drain when the shared provider cooldown expires."""
    retry_delay = await load_catalog_hydration_retry_delay(session_factory)
    if retry_delay is None:
        return
    if any(not task.done() for task in catalog_hydration_retry_tasks):
        return

    async def retry_after_cooldown() -> None:
        await asyncio.sleep(retry_delay)
        current_task = asyncio.current_task()
        if current_task is not None:
            catalog_hydration_retry_tasks.discard(current_task)
        schedule_catalog_hydration(
            session_factory,
            series_service=series_service,
            series_id=0,
            search_on_add=False,
        )

    task = asyncio.create_task(retry_after_cooldown())
    catalog_hydration_retry_tasks.add(task)
    task.add_done_callback(catalog_hydration_retry_tasks.discard)


async def run_pending_catalog_hydration(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    series_service: Any,
    limit: int | None = None,
) -> int:
    """Resume full catalog hydration rows abandoned by restart or task loss."""
    paired = get_settings().metadata_paired_import_writer_enabled
    owner_ids = await catalog_hydration_import_job_ids(session_factory) if paired else []
    recovered = await _run_pending_catalog_hydration(
        session_factory, series_service=series_service, limit=limit
    )
    if owner_ids:
        from pullbox.composition.services import build_import_service

        try:
            async with session_factory() as session:
                import_service = await build_import_service(session)
            # The catalog transaction and priority gate have closed. Successful
            # catalogs unblock writing; permanent failures become actionable.
            for job_id in owner_ids:
                import_service.schedule_comicinfo_enrichment(session_factory, job_id=job_id)
        except Exception as exc:
            logger.warning(
                "import_paired_metadata_resume_failed",
                owner_count=len(owner_ids),
                error_type=type(exc).__name__,
            )
    return recovered


async def _run_pending_catalog_hydration(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    series_service: Any,
    limit: int | None = None,
) -> int:
    """Hydrate outside archive-writing coordination and release the catalog gate."""
    hydration_methods = _catalog_hydration_methods(series_service)
    if hydration_methods is None:
        return 0
    prefetch_comicvine_bundle, add_from_comicvine_prefetched = hydration_methods
    pending = await load_pending_catalog_hydration(session_factory, limit=limit)
    recovered = 0

    job_ids = await catalog_hydration_import_job_ids(session_factory)
    async with (
        catalog_metadata_work(len(pending)) as priority,
        track_import_metadata_progress(session_factory, job_ids=job_ids),
        catalog_hydration_gate(),
    ):
        batch_methods = _catalog_hydration_batch_methods(series_service)
        if batch_methods is not None and pending:
            return await _run_pending_catalog_hydration_batch(
                session_factory,
                pending=pending,
                batch_methods=batch_methods,
                add_from_comicvine_prefetched=add_from_comicvine_prefetched,
                priority=priority,
            )
        for request in pending:
            try:
                hydrated = await run_catalog_hydration(
                    session_factory,
                    series_id=request.series_id,
                    search_on_add=request.search_on_add,
                    prefetch_comicvine_bundle=prefetch_comicvine_bundle,
                    add_from_comicvine_prefetched=add_from_comicvine_prefetched,
                )
            except Exception as exc:
                if _is_retryable_provider_error(exc):
                    await mark_catalog_hydration_deferred(
                        session_factory,
                        series_ids=[request.series_id],
                        error=str(exc),
                    )
                    logger.warning(
                        "import_catalog_hydration_provider_deferred",
                        series_id=request.series_id,
                        error=str(exc),
                    )
                    break
                await mark_catalog_hydration_failed(
                    session_factory,
                    series_id=request.series_id,
                    error=str(exc),
                )
                logger.warning(
                    "import_catalog_hydration_recovery_failed",
                    series_id=request.series_id,
                    error=str(exc),
                )
                continue
            finally:
                await priority.complete_one()

            if not hydrated:
                continue

            recovered += 1
            logger.info(
                "import_catalog_hydration_recovered",
                series_id=request.series_id,
            )

    return recovered


def _catalog_hydration_batch_methods(
    series_service: Any,
) -> (
    tuple[
        Callable[..., Awaitable[Any]],
        Callable[..., Awaitable[Any]],
        Callable[..., Awaitable[Any]],
    ]
    | None
):
    methods = (
        getattr(series_service, "prefetch_comicvine_profiles", None),
        getattr(series_service, "prefetch_comicvine_issue_catalogs", None),
        getattr(series_service, "upsert_comicvine_profile", None),
    )
    if not all(callable(method) for method in methods):
        return None
    return methods  # type: ignore[return-value]


async def _run_pending_catalog_hydration_batch(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    pending: list[PendingCatalogHydration],
    batch_methods: tuple[
        Callable[..., Awaitable[Any]],
        Callable[..., Awaitable[Any]],
        Callable[..., Awaitable[Any]],
    ],
    add_from_comicvine_prefetched: Callable[..., Awaitable[Series]],
    priority: Any,
) -> int:
    """Persist visible profiles first, then complete issue catalogs in bulk."""
    planned: list[tuple[PendingCatalogHydration, CatalogHydrationPlan]] = []
    for request in pending:
        plan = await load_catalog_hydration_plan(
            session_factory,
            series_id=request.series_id,
            search_on_add=request.search_on_add,
            only_if_hydrating=True,
        )
        if plan is None:
            await priority.complete_one()
            continue
        planned.append((request, plan))

    comicvine_ids = [plan.comicvine_id for _request, plan in planned]
    if not comicvine_ids:
        return 0

    recovered = 0
    for start in range(0, len(planned), COMICVINE_BULK_BATCH_SIZE):
        try:
            recovered += await _run_planned_catalog_hydration_batch(
                session_factory,
                planned=planned[start : start + COMICVINE_BULK_BATCH_SIZE],
                batch_methods=batch_methods,
                add_from_comicvine_prefetched=add_from_comicvine_prefetched,
                priority=priority,
            )
        except _CatalogHydrationDeferredError:
            break
    return recovered


async def _run_planned_catalog_hydration_batch(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    planned: list[tuple[PendingCatalogHydration, CatalogHydrationPlan]],
    batch_methods: tuple[
        Callable[..., Awaitable[Any]],
        Callable[..., Awaitable[Any]],
        Callable[..., Awaitable[Any]],
    ],
    add_from_comicvine_prefetched: Callable[..., Awaitable[Series]],
    priority: Any,
) -> int:
    """Hydrate one provider-safe batch without failing unrelated backlog rows."""
    prefetch_profiles, prefetch_catalogs, upsert_profile = batch_methods
    comicvine_ids = [plan.comicvine_id for _request, plan in planned]

    try:
        profiles = await prefetch_profiles(comicvine_ids)
    except Exception as exc:
        if _is_retryable_provider_error(exc):
            await mark_catalog_hydration_deferred(
                session_factory,
                series_ids=[request.series_id for request, _plan in planned],
                error=str(exc),
            )
            for _request, _plan in planned:
                await priority.complete_one()
            logger.warning(
                "import_catalog_hydration_provider_deferred",
                affected_series=len(planned),
                error=str(exc),
            )
            raise _CatalogHydrationDeferredError from exc
        for request, _plan in planned:
            await mark_catalog_hydration_failed(
                session_factory,
                series_id=request.series_id,
                error=str(exc),
            )
            await priority.complete_one()
        return 0

    eligible: list[tuple[PendingCatalogHydration, CatalogHydrationPlan]] = []
    for request, plan in planned:
        profile = profiles.get(plan.comicvine_id)
        if profile is None:
            await mark_catalog_hydration_failed(
                session_factory,
                series_id=request.series_id,
                error="ComicVine did not return the requested series profile",
            )
            await priority.complete_one()
            continue
        try:
            async with session_factory() as session:
                state = await session.scalar(
                    sa_select(Series.issue_catalog_state).where(Series.id == request.series_id)
                )
                if state != IssueCatalogState.HYDRATING:
                    await priority.complete_one()
                    continue
                await upsert_profile(session, plan.comicvine_id, profile)
                await session.commit()
            eligible.append((request, plan))
        except Exception as exc:
            await mark_catalog_hydration_failed(
                session_factory,
                series_id=request.series_id,
                error=str(exc),
            )
            await priority.complete_one()

    if not eligible:
        return 0

    try:
        catalogs = await prefetch_catalogs([plan.comicvine_id for _request, plan in eligible])
    except Exception as exc:
        if _is_retryable_provider_error(exc):
            await mark_catalog_hydration_deferred(
                session_factory,
                series_ids=[request.series_id for request, _plan in eligible],
                error=str(exc),
            )
            for _request, _plan in eligible:
                await priority.complete_one()
            logger.warning(
                "import_catalog_hydration_provider_deferred",
                affected_series=len(eligible),
                error=str(exc),
            )
            raise _CatalogHydrationDeferredError from exc
        for request, _plan in eligible:
            await mark_catalog_hydration_failed(
                session_factory,
                series_id=request.series_id,
                error=str(exc),
            )
            await priority.complete_one()
        return 0

    recovered = 0
    for request, plan in eligible:
        try:
            profile = profiles[plan.comicvine_id]
            summaries = catalogs.get(plan.comicvine_id)
            if summaries is None:
                raise ValueError("ComicVine did not return the requested issue catalog")
            persisted = await _persist_catalog_hydration(
                session_factory,
                series_id=request.series_id,
                plan=plan,
                series_meta=profile,
                issue_summaries=summaries,
                add_from_comicvine_prefetched=add_from_comicvine_prefetched,
            )
            if persisted:
                recovered += 1
                logger.info("import_catalog_hydration_recovered", series_id=request.series_id)
        except Exception as exc:
            await mark_catalog_hydration_failed(
                session_factory,
                series_id=request.series_id,
                error=str(exc),
            )
        finally:
            await priority.complete_one()
    return recovered


def retryable_catalog_error_filter() -> ColumnElement[bool]:
    """Stored failures the catalog worker can retry without an operator."""
    return or_(
        Series.issue_catalog_error.startswith(_RETRYABLE_ERROR_PREFIX),
        Series.issue_catalog_error.ilike("%HTTP 420%"),
        Series.issue_catalog_error.ilike("%HTTP 429%"),
        Series.issue_catalog_error.ilike("%rate limit%"),
    )


async def load_pending_catalog_hydration(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    limit: int | None = None,
) -> list[PendingCatalogHydration]:
    """Load incomplete catalog rows that should resume after process restart."""
    async with session_factory() as session:
        retry_cutoff = datetime.now(UTC) - CATALOG_HYDRATION_RETRY_DELAY
        recent_provider_pause = await session.scalar(
            sa_select(Series.id)
            .where(
                Series.issue_catalog_state == IssueCatalogState.HYDRATING,
                Series.issue_catalog_error.startswith(_RETRYABLE_ERROR_PREFIX),
                Series.issue_catalog_last_checked_at.isnot(None),
                Series.issue_catalog_last_checked_at > retry_cutoff,
            )
            .limit(1)
        )
        if recent_provider_pause is not None:
            return []

        retryable_failure = retryable_catalog_error_filter()
        stmt = (
            sa_select(Series.id, Series.monitored)
            .where(
                or_(
                    Series.issue_catalog_state == IssueCatalogState.HYDRATING,
                    ((Series.issue_catalog_state == IssueCatalogState.FAILED) & retryable_failure),
                ),
                Series.comicvine_id.isnot(None),
            )
            .order_by(Series.id.asc())
        )
        if limit is not None and limit > 0:
            stmt = stmt.limit(limit)
        result = await session.execute(stmt)
        return [
            PendingCatalogHydration(
                series_id=int(series_id),
                search_on_add=bool(monitored),
            )
            for series_id, monitored in result.all()
        ]


async def load_catalog_hydration_retry_delay(
    session_factory: async_sessionmaker[AsyncSession],
) -> float | None:
    """Return seconds until the earliest active provider cooldown expires."""
    now = datetime.now(UTC)
    retry_cutoff = now - CATALOG_HYDRATION_RETRY_DELAY
    async with session_factory() as session:
        paused_at = await session.scalar(
            sa_select(func.min(Series.issue_catalog_last_checked_at)).where(
                Series.issue_catalog_state == IssueCatalogState.HYDRATING,
                Series.issue_catalog_error.startswith(_RETRYABLE_ERROR_PREFIX),
                Series.issue_catalog_last_checked_at.isnot(None),
                Series.issue_catalog_last_checked_at > retry_cutoff,
            )
        )
    if paused_at is None:
        return None
    retry_at = paused_at + CATALOG_HYDRATION_RETRY_DELAY
    return max(0.0, (retry_at - now).total_seconds())


def catalog_hydration_gate() -> asyncio.Semaphore:
    """Return the app-local lane for background catalog hydration."""
    global _catalog_hydration_semaphore, _catalog_hydration_semaphore_loop

    loop = asyncio.get_running_loop()
    if _catalog_hydration_semaphore is None or _catalog_hydration_semaphore_loop is not loop:
        _catalog_hydration_semaphore = asyncio.Semaphore(1)
        _catalog_hydration_semaphore_loop = loop
    return _catalog_hydration_semaphore


def _catalog_hydration_methods(
    series_service: Any,
) -> (
    tuple[
        Callable[[int], Awaitable[tuple[Any, list[Any]]]],
        Callable[..., Awaitable[Series]],
    ]
    | None
):
    prefetch_comicvine_bundle = getattr(series_service, "prefetch_comicvine_bundle", None)
    add_from_comicvine_prefetched = getattr(series_service, "add_from_comicvine_prefetched", None)
    if not callable(prefetch_comicvine_bundle) or not callable(add_from_comicvine_prefetched):
        return None
    return prefetch_comicvine_bundle, add_from_comicvine_prefetched


async def run_catalog_hydration(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    series_id: int,
    search_on_add: bool,
    prefetch_comicvine_bundle: Callable[[int], Awaitable[tuple[Any, list[Any]]]],
    add_from_comicvine_prefetched: Callable[..., Awaitable[Series]],
) -> bool:
    plan = await load_catalog_hydration_plan(
        session_factory,
        series_id=series_id,
        search_on_add=search_on_add,
        only_if_hydrating=True,
    )
    if plan is None:
        return False

    # ComicVine can be slow for giant series. Fetch outside any DB session so
    # the UI and active import writer keep access to the pool while we wait.
    series_meta, issue_summaries = await prefetch_comicvine_bundle(plan.comicvine_id)

    return await _persist_catalog_hydration(
        session_factory,
        series_id=series_id,
        plan=plan,
        series_meta=series_meta,
        issue_summaries=issue_summaries,
        add_from_comicvine_prefetched=add_from_comicvine_prefetched,
    )


async def _persist_catalog_hydration(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    series_id: int,
    plan: CatalogHydrationPlan,
    series_meta: Any,
    issue_summaries: list[Any],
    add_from_comicvine_prefetched: Callable[..., Awaitable[Series]],
) -> bool:
    """Persist one prefetched catalog only while its exact row still needs it."""

    async with session_factory() as hydrate_session:
        # A cancellation rollback can delete the series while the provider
        # request is in flight. Revalidate the exact row under the write
        # transaction so the general ComicVine upsert path cannot recreate a
        # series that the rollback already removed.
        persisted_series_id = await hydrate_session.scalar(
            sa_select(Series.id)
            .where(
                Series.id == series_id,
                Series.comicvine_id == plan.comicvine_id,
                Series.issue_catalog_state == IssueCatalogState.HYDRATING,
            )
            .with_for_update()
        )
        if persisted_series_id is None:
            return False
        await add_from_comicvine_prefetched(
            hydrate_session,
            comicvine_id=plan.comicvine_id,
            library_root_id=plan.library_root_id,
            search_on_add=plan.search_on_add,
            series_meta=series_meta,
            issue_summaries=issue_summaries,
        )
        await hydrate_session.commit()
    return True


async def load_catalog_hydration_plan(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    series_id: int,
    search_on_add: bool,
    only_if_hydrating: bool = False,
) -> CatalogHydrationPlan | None:
    async with session_factory() as session:
        series = await session.get(Series, series_id)
        if series is None:
            return None
        retryable_failure = (
            series.issue_catalog_state == IssueCatalogState.FAILED
            and _is_retryable_error_text(series.issue_catalog_error)
        )
        if (
            only_if_hydrating
            and series.issue_catalog_state != IssueCatalogState.HYDRATING
            and not retryable_failure
        ):
            return None
        if series.comicvine_id is None:
            msg = "Series has no ComicVine ID"
            raise ValueError(msg)

        series.issue_catalog_state = IssueCatalogState.HYDRATING
        series.issue_catalog_error = None
        series.issue_catalog_last_synced_at = None
        series.issue_catalog_last_checked_at = None
        await session.commit()

        return CatalogHydrationPlan(
            comicvine_id=int(series.comicvine_id),
            library_root_id=preferred_managed_root_id(series),
            search_on_add=search_on_add,
        )


async def mark_catalog_hydration_deferred(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    series_ids: list[int],
    error: str,
) -> None:
    """Keep transient provider failures resumable and persist a shared cooldown marker."""
    if not series_ids:
        return
    async with session_factory() as session:
        await session.execute(
            update(Series)
            .where(Series.id.in_(series_ids))
            .values(
                issue_catalog_state=IssueCatalogState.HYDRATING,
                issue_catalog_error=f"{_RETRYABLE_ERROR_PREFIX}{error}",
                issue_catalog_last_synced_at=None,
                issue_catalog_last_checked_at=datetime.now(UTC),
            )
        )
        await session.commit()


async def mark_catalog_hydration_failed(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    series_id: int,
    error: str,
) -> None:
    async with session_factory() as session:
        series = await session.get(Series, series_id)
        if series is None:
            return
        series.issue_catalog_state = IssueCatalogState.FAILED
        series.issue_catalog_error = error
        series.issue_catalog_last_synced_at = None
        series.issue_catalog_last_checked_at = None
        await session.commit()
