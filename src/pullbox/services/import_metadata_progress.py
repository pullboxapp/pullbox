"""Overall import metadata activity, derived from durable catalog and file state."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import String, cast, func, select

from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
)
from pullbox.models.operation_progress import (
    OperationProgress,
    OperationProgressState,
    OperationProgressTone,
    OperationProgressType,
    OperationProgressVisibility,
)
from pullbox.models.series import IssueCatalogState, Series
from pullbox.services.import_catalog_outcomes import catalog_outcome
from pullbox.services.import_job_execution_progress import progress_session_factory_for_runtime
from pullbox.services.operation_progress import (
    OperationProgressMeasure,
    OperationProgressUpdate,
    publish_operation_progress,
)
from pullbox.services.operation_progress_dispatch import notify_activity_changed

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = structlog.get_logger(__name__)
_REFRESH_SECONDS = 5.0


@dataclass
class _MetadataActivity:
    factory: async_sessionmaker[AsyncSession]
    job_id: int
    workers: int = 0
    task: asyncio.Task[None] | None = None
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    async def refresh(self) -> None:
        try:
            async with self.lock:
                async with self.factory() as session:
                    update = await build_import_metadata_progress(
                        session,
                        job_id=self.job_id,
                        running=self.workers > 0,
                    )
                    if update is None:
                        return
                    existing = await session.scalar(
                        select(OperationProgress).where(
                            OperationProgress.operation_type == update.operation_type,
                            OperationProgress.operation_key == update.operation_key,
                        )
                    )
                    if existing is not None and (
                        existing.state == update.state
                        and existing.message == update.message
                        and existing.detail_url == update.detail_url
                        and existing.attention_required == update.attention_required
                        and existing.visibility == update.visibility
                        and existing.overall_current == update.overall.current
                        and existing.overall_total == update.overall.total
                    ):
                        return
                    await publish_operation_progress(session, update)
                    await session.commit()
                await notify_activity_changed(update)
        except Exception:
            # Progress failure must never interrupt a catalog fetch or archive write.
            logger.exception("import_metadata_activity_update_failed", job_id=self.job_id)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await self.refresh()
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=_REFRESH_SECONDS)


_activities: dict[tuple[asyncio.AbstractEventLoop, int], _MetadataActivity] = {}


@asynccontextmanager
async def track_import_metadata_progress(
    factory: async_sessionmaker[AsyncSession],
    *,
    job_ids: list[int],
) -> AsyncIterator[None]:
    """Share one periodic summary across both metadata lanes for each import."""
    loop = asyncio.get_running_loop()
    tracked = []
    for job_id in set(job_ids):
        key = (loop, job_id)
        activity = _activities.setdefault(key, _MetadataActivity(factory, job_id))
        activity.workers += 1
        if activity.task is None:
            activity.stop = asyncio.Event()
            activity.task = asyncio.create_task(activity.run(activity.stop))
        tracked.append((key, activity))
    try:
        yield
    finally:
        for key, activity in tracked:
            activity.workers -= 1
            if activity.workers:
                continue
            task, activity.task = activity.task, None
            activity.stop.set()
            if task is not None:
                await task
            await activity.refresh()
            if activity.workers == 0:
                _activities.pop(key, None)


async def catalog_hydration_import_job_ids(
    factory: async_sessionmaker[AsyncSession],
    *,
    series_id: int | None = None,
    include_retries: bool = False,
) -> list[int]:
    """Find import owners without expanding large series lists into SQL parameters."""
    try:
        async with factory() as session:
            statement = (
                select(ImportedSeries.import_job_id)
                .join(ImportJob, ImportJob.id == ImportedSeries.import_job_id)
                .join(Series, Series.id == ImportedSeries.series_id)
                .where(ImportJob.status.in_([ImportJobStatus.IMPORTING, ImportJobStatus.COMPLETED]))
                .distinct()
            )
            if series_id is not None:
                statement = statement.where(Series.id == series_id)
            elif include_retries:
                statement = statement.where(
                    ImportedSeries.status == ImportSeriesStatus.IMPORTED,
                    Series.comicvine_id.is_not(None),
                    catalog_outcome().in_(("pending", "retry")),
                )
            else:
                statement = statement.where(
                    Series.issue_catalog_state == IssueCatalogState.HYDRATING
                )
            return list((await session.scalars(statement)).all())
    except Exception:
        # Activity ownership is observability only and cannot block real metadata work.
        logger.exception("import_metadata_owner_lookup_failed", series_id=series_id)
        return []


async def refresh_existing_catalog_activity(session: AsyncSession, series_id: int) -> None:
    """Update existing import notices only, after an explicit series refresh commits."""
    try:
        factory = progress_session_factory_for_runtime(session)
        if factory is None:
            return
        async with factory() as reader:
            owners = await reader.scalars(
                select(ImportedSeries.import_job_id)
                .join(
                    OperationProgress,
                    OperationProgress.operation_key
                    == "metadata:" + cast(ImportedSeries.import_job_id, String),
                )
                .where(
                    ImportedSeries.series_id == series_id,
                    ImportedSeries.status == ImportSeriesStatus.IMPORTED,
                    OperationProgress.operation_type == OperationProgressType.IMPORT,
                    OperationProgress.group_key == "import_metadata",
                    OperationProgress.state != OperationProgressState.CANCELLED,
                    (OperationProgress.state != OperationProgressState.COMPLETED)
                    | OperationProgress.attention_required.is_(True),
                )
                .distinct()
            )
            job_ids = owners.all()
        for job_id in job_ids:
            activity = _activities.get((asyncio.get_running_loop(), job_id))
            await (activity or _MetadataActivity(factory, job_id)).refresh()
    except Exception:
        # Metadata is already committed; reporting must not make its refresh fail.
        logger.exception("import_catalog_notice_refresh_failed", series_id=series_id)


async def build_import_metadata_progress(
    session: AsyncSession,
    *,
    job_id: int,
    running: bool,
) -> OperationProgressUpdate | None:
    """Count finished work, not individual-file bytes or elapsed-time guesses."""
    job = await session.get(ImportJob, job_id)
    if job is None:
        return None
    key = f"metadata:{job_id}"
    if job.status != ImportJobStatus.COMPLETED:
        existing = await session.scalar(
            select(OperationProgress.id).where(
                OperationProgress.operation_type == OperationProgressType.IMPORT,
                OperationProgress.operation_key == key,
            )
        )
        if existing is None:
            return None
        return OperationProgressUpdate(
            operation_type=OperationProgressType.IMPORT,
            operation_key=key,
            revision=None,
            state=OperationProgressState.CANCELLED,
            phase="metadata_sync",
            title="Import metadata sync",
            message="Metadata sync stopped because the import is no longer complete.",
            source_label=f"Import #{job_id}",
            group_key="import_metadata",
        )

    series_ids = select(ImportedSeries.series_id).where(
        ImportedSeries.import_job_id == job_id,
        ImportedSeries.status == ImportSeriesStatus.IMPORTED,
    )
    outcome = catalog_outcome().label("catalog_outcome")
    catalog_rows = await session.execute(
        select(outcome, Series.metadata_source, func.count())
        .where(Series.id.in_(series_ids))
        .group_by(outcome, Series.metadata_source)
    )
    catalog_groups = list(catalog_rows.all())
    catalogs: dict[str, int] = {}
    profile_done = 0
    for catalog_state, metadata_source, count in catalog_groups:
        catalogs[catalog_state] = catalogs.get(catalog_state, 0) + count
        if metadata_source == "comicvine" or catalog_state == "complete":
            profile_done += count
    status = ImportedFile.diagnostics["comicinfo_enrichment"]["status"].as_string()
    file_rows = await session.execute(
        select(status, func.count())
        .where(
            ImportedFile.import_job_id == job_id,
            ImportedFile.status == ImportedFileStatus.IMPORTED,
            status.in_(["pending", "complete", "failed"]),
        )
        .group_by(status)
    )
    files = {state: count for state, count in file_rows.all()}
    catalog_total = sum(catalogs.values())
    file_total = sum(files.values())
    total = catalog_total + file_total
    if not total:
        return None
    catalog_done = catalogs.get("complete", 0)
    file_done = files.get("complete", 0)
    failed = catalogs.get("failed", 0) + files.get("failed", 0)
    partial = catalogs.get("partial", 0)
    retry = catalogs.get("retry", 0)
    finished = catalog_done + file_done + failed + partial
    pending = total - finished
    state = OperationProgressState.RUNNING
    tone = OperationProgressTone.INFO
    manual = bool(partial or failed)
    attention = manual and job.archived_at is None
    visibility = OperationProgressVisibility.PROMINENT
    detail_url = f"/import?tab=follow-up&job_id={job_id}" if attention else "/import?tab=history"
    summary = (
        f"Series details: {profile_done:,} of {catalog_total:,}. "
        f"Issue catalogs: {catalog_done:,} of {catalog_total:,}. "
        f"ComicInfo files: {file_done:,} of {file_total:,}."
    )
    if not pending:
        state = OperationProgressState.FAILED if failed else OperationProgressState.COMPLETED
        tone = OperationProgressTone.WARNING if manual else OperationProgressTone.SUCCESS
        summary = (
            f"Metadata sync finished with {failed:,} failed updates. "
            if failed
            else ("Background updates finished. " if partial else "Metadata sync complete. ")
        ) + summary
    elif retry and (not running or pending == retry):
        state = OperationProgressState.RETRYING
        visibility = OperationProgressVisibility.PASSIVE
        lists = "issue list" if retry == 1 else "issue lists"
        summary = f"Waiting for an automatic retry on {retry:,} {lists}. " + summary
    elif not running:
        state = OperationProgressState.PAUSED
        tone = OperationProgressTone.WARNING
        attention = True
        summary = "Metadata sync paused. Check import logs for provider or file errors. " + summary
    else:
        summary = "Syncing metadata in the background. " + summary
    if partial:
        action = (
            "Open Follow-up to refresh metadata."
            if job.archived_at is None
            else "Refresh metadata from the series page."
        )
        status_text = (
            "has an incomplete issue list" if partial == 1 else "have incomplete issue lists"
        )
        summary = f"{partial:,} series {status_text}. {action} " + summary
    return OperationProgressUpdate(
        operation_type=OperationProgressType.IMPORT,
        operation_key=key,
        revision=None,
        state=state,
        phase="metadata_sync",
        title="Import metadata sync",
        message=summary,
        source_label=f"Import #{job_id}",
        group_key="import_metadata",
        detail_url=detail_url,
        visibility=visibility,
        tone=tone,
        attention_required=attention,
        overall=OperationProgressMeasure(current=finished, total=total, unit="updates"),
        detail_snapshot={
            "job_id": job_id,
            "profiles_complete": profile_done,
            "profiles_total": catalog_total,
            "catalogs_complete": catalog_done,
            "catalogs_total": catalog_total,
            "catalogs_partial": partial,
            "catalogs_retrying": retry,
            "files_complete": file_done,
            "files_total": file_total,
            "failed": failed,
            "pending": pending,
        },
    )
