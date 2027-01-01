"""Explicit, resumable LOCG Overview retrieval. Never apply library or file changes."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

import structlog
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pullbox.core.metadata_proxy import locg_enabled
from pullbox.core.metadata_scheduling import background_sync
from pullbox.core.operation_logging import job_scope, trace_fields
from pullbox.providers.metadata.locg import (
    CatalogPreviewError,
    CheckedIssue,
    LocgDeniedError,
    LocgDiscovery,
    LocgPausedError,
    LocgProxyError,
)
from pullbox.services.locg_budget import MAX_INTERVAL, MIN_INTERVAL
from pullbox.services.locg_overview_plan import Batch, Group, Profile, current, plan, save
from pullbox.services.utility_operation_progress import project_utility_operation_progress
from pullbox.utilities.job_outcomes import history_status_key
from pullbox.utilities.job_queue_scheduling import ForegroundActivity
from pullbox.utilities.logging_config import persist_runtime_utility_log
from pullbox.utilities.models import JobState, JobType, UtilityJob

_NAME = "LOCG series Overviews"
_HOLD = "Check LOCG access in Metadata settings before resuming this run."
_ACTIVE = (JobState.PAUSED, JobState.RUNNING)
logger = structlog.get_logger()


class Checkpoint(BaseModel):
    trace: dict[str, str] = Field(default_factory=dict)
    phase: Literal["overviews"] = "overviews"
    status_message: str = "Checking saved Overviews."
    resume_at: datetime | None = None
    pending: list[Batch]


async def latest(db: AsyncSession, *, active: bool = False) -> UtilityJob | None:
    query = select(UtilityJob).where(
        UtilityJob.job_type == JobType.SERIES_METADATA_SYNC, UtilityJob.display_name == _NAME
    )
    if active:
        query = query.where(UtilityJob.state.in_(_ACTIVE))
    return await db.scalar(query.order_by(UtilityJob.created_at.desc()).limit(1))


async def _project(
    db: AsyncSession, job: UtilityJob, work: Checkpoint, message: str, *, warning: bool = False
) -> None:
    now = datetime.now(UTC).isoformat()
    work.status_message = message
    job.config = work.model_dump_json()
    job.paused_at = now if job.state == JobState.PAUSED else None
    if job.is_terminal:
        job.completed_at = now
    with job_scope(job.id, work.trace):
        persist_runtime_utility_log(
            db,
            configured_level="INFO",
            job_id=job.id,
            level="WARNING" if warning else "INFO",
            message=message,
            extra={
                "event": "overview_progress",
                "phase": "overviews",
                "provider": "locg",
                "outcome": "waiting"
                if work.resume_at and job.state == JobState.RUNNING
                else history_status_key(job),
            },
        )
    await db.flush()
    await project_utility_operation_progress(db, job)


class OverviewQueue:
    """Use the existing LOCG request lane, without occupying the serial utility worker."""

    def __init__(
        self,
        factory: async_sessionmaker[AsyncSession],
        reader: LocgDiscovery | None,
        *,
        foreground: ForegroundActivity | None = None,
    ):
        self.foreground = foreground or ForegroundActivity()
        self.factory = factory
        self.reader = reader
        self._lock = asyncio.Lock()
        self._changed = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="locg-overviews")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task

    async def enqueue(self, token: str, username: str, *, addresses_only: bool = False) -> str:
        if not locg_enabled() or not self.reader:
            raise ValueError("Enable LOCG in Metadata settings first.")
        async with self._lock, self.factory.begin() as db:
            if await latest(db, active=True):
                raise ValueError("An Overview run is already active.")
            preview = await plan(db)
            if addresses_only:
                preview = preview.addresses_only()
            if not preview.pending or token != preview.token:
                raise ValueError("The available Overviews changed. Review the updated list.")
            now = datetime.now(UTC).isoformat()
            key = uuid4().hex
            job = UtilityJob(
                id=key,
                job_type=JobType.SERIES_METADATA_SYNC,
                display_name=_NAME,
                created_at=now,
                created_by=username,
                started_at=now,
                state=JobState.RUNNING,
                total_items=len(preview.pending),
                completed_items=0,
                skipped_items=0,
                failed_items=0,
                warning_count=0,
            )
            db.add(job)
            work = Checkpoint(pending=preview.pending, trace=trace_fields(key))
            await _project(db, job, work, work.status_message)
        self._changed.set()
        return key

    async def control(self, key: str, action: str) -> str:
        async with self._lock, self.factory.begin() as db:
            job = await db.get(UtilityJob, key, with_for_update=True)
            if (
                not job
                or job.job_type != JobType.SERIES_METADATA_SYNC
                or job.display_name != _NAME
                or job.state not in _ACTIVE
            ):
                raise ValueError("This Overview run is no longer active.")
            work = Checkpoint.model_validate_json(job.config)
            if action == "pause" and job.state == JobState.RUNNING:
                job.state = JobState.PAUSED
            elif (
                action == "resume"
                and job.state == JobState.PAUSED
                and self.reader
                and locg_enabled()
            ):
                job.state = JobState.RUNNING
            elif action == "cancel":
                job.state = JobState.CANCELLED
                work.pending.clear()
            else:
                raise ValueError("Check LOCG settings and the current Overview run.")
            state = job.state.lower()
            work.resume_at = None
            await _project(
                db, job, work, f"Overview retrieval {state}. Saved comparisons are retained."
            )
        self._changed.set()
        return state

    async def _run(self) -> None:
        while True:
            self._changed.clear()
            try:
                delay = await self.tick()
            except Exception as exc:
                logger.error("locg_overview_worker_failed", error=type(exc).__name__)
                delay = 60
            if delay is None:
                await self._changed.wait()
            elif delay > 0:
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._changed.wait(), timeout=delay)

    async def tick(self) -> float | None:
        await self.foreground.checkpoint()
        async with self.factory() as db:
            job = await latest(db, active=True)
            if not job or job.state != JobState.RUNNING:
                return None
            key = job.id
            work = Checkpoint.model_validate_json(job.config)
            batch = work.pending[0]
            group = await current(db, batch)
        try:
            with background_sync():
                return await self._process(key, batch, group, work.resume_at)
        except Exception as exc:
            # Don't send the same request repeatedly if parsing or persistence failed.
            logger.error("locg_overview_failed", parent=batch.parent, error=type(exc).__name__)
            return await self._checkpoint(
                key,
                batch,
                pause=f"Unable to save LOCG {batch.parent}. Check the logs before resuming.",
            )

    async def _process(
        self, key: str, batch: Batch, group: Group, resume_at: datetime | None
    ) -> float | None:
        if not self.reader or not locg_enabled():
            return await self._checkpoint(key, batch, pause=_HOLD)
        if not group.missing:
            return await self._checkpoint(key, batch)
        profile = group.cached(tuple(group.missing))
        if not profile and (batch.slug or batch.witness):
            if store := self.reader.store:
                usage = await store.diagnostics()
                if usage.hold:
                    return await self._checkpoint(key, batch, pause=_HOLD)
            # A restart must respect a deferred request even when the lane is idle.
            now = datetime.now(UTC)
            if resume_at and resume_at > now:
                return (resume_at - now).total_seconds()
            if store and (when := usage.next_available) and when > (clock := store.now()):
                delay = (when - clock).total_seconds()
                # Another request's crash lease usually clears well before expiry.
                # Recheck the ledger, never shorten the provider's actual cooldown.
                if when == usage.active_until:
                    delay = min(delay, MIN_INTERVAL)
                return await self._checkpoint(key, batch, delay=delay)
            try:
                async with asyncio.timeout(MAX_INTERVAL + 20):
                    if not batch.slug:
                        candidate = group.candidate
                        if not candidate:
                            return await self._checkpoint(key, batch)
                        slug = candidate.cached_slug
                        if not slug:
                            checked = await self.reader.editor_issue(
                                candidate.parent,
                                candidate.proof.number,
                                candidate.proof.external_id,
                                candidate.binding,
                                revalidate=True,
                                linked=candidate.publication,
                                linked_only=True,
                            )
                            if isinstance(checked, CheckedIssue):
                                slug = checked.observation[1].parent_slug
                        return await self._checkpoint(key, batch, discovered=slug)
                    profile = await self.reader.editor_series(
                        "", batch.parent, remote=True, revalidate=False, slug=batch.slug
                    )
            except LocgPausedError as exc:
                if exc.status in (401, 403):
                    return await self._checkpoint(key, batch, pause=_HOLD)
                return await self._checkpoint(key, batch, delay=max(1, exc.seconds))
            except (LocgDeniedError, LocgProxyError):
                return await self._checkpoint(key, batch, pause=_HOLD)
            except CatalogPreviewError:
                profile = None
            except (OSError, ValueError, RuntimeError) as exc:
                logger.warning(
                    "locg_overview_interrupted", parent=batch.parent, error=type(exc).__name__
                )
                return await self._checkpoint(
                    key, batch, pause="LOCG did not respond. Resume to retry this Overview."
                )
        return await self._checkpoint(key, batch, profile=profile)

    async def _checkpoint(
        self,
        key: str,
        batch: Batch,
        *,
        profile: Profile | None = None,
        discovered: str | None = None,
        pause: str | None = None,
        delay: float | None = None,
    ) -> float | None:
        # Re-read both the job and the verified links after I/O. The cache entry and
        # checkpoint commit together, so a restart cannot replay completed parents.
        async with self._lock, self.factory.begin() as db:
            job = await db.get(UtilityJob, key, with_for_update=True)
            if not job or job.state != JobState.RUNNING:
                return None
            work = Checkpoint.model_validate_json(job.config)
            if not work.pending or work.pending[0] != batch:
                return 0
            work.resume_at = None
            if pause:
                job.state = JobState.PAUSED
                await _project(db, job, work, pause, warning=True)
                return None
            if delay is not None:
                work.resume_at = datetime.now(UTC) + timedelta(seconds=delay)
                await _project(db, job, work, "Waiting for LOCG request limits.")
                return delay
            if discovered:
                # Keep the candidate private until the canonical parent page agrees.
                work.pending[0] = Batch.model_validate({**batch.model_dump(), "slug": discovered})
                await _project(db, job, work, f"Checking the LOCG series page for {batch.parent}.")
                return 0
            count = await save(db, batch, profile) if profile else 0
            work.pending.pop(0)
            job.completed_items = (job.completed_items or 0) + int(count > 0)
            job.skipped_items = (job.skipped_items or 0) + int(count == 0)
            warning = count != len(batch.targets)
            job.warning_count = (job.warning_count or 0) + int(warning)
            message = (
                f"LOCG {batch.parent}: saved {count} of {len(batch.targets)} series comparisons."
            )
            if warning and batch.witness and not batch.slug:
                message += (
                    f" Could not confirm the parent address from issue"
                    f" {batch.witness.external_id}. Check the issue link."
                )
            elif warning and batch.verify_address:
                message += " The series page or current links could not verify the address."
            elif warning:
                message += " Link changed, already cached or no verified Overview."
            if not work.pending:
                job.state = JobState.COMPLETED
                message += f" Finished: {job.completed_items} saved, {job.skipped_items} skipped."
            await _project(db, job, work, message, warning=warning)
            return 0
