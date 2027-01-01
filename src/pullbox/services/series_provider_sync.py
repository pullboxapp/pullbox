"""Checkpoint explicit, interactive series operations. No scheduled provider discovery."""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

import structlog
from pydantic import BaseModel, Field
from sqlalchemy import Select, false, func, or_, select, update

from pullbox.config import get_settings
from pullbox.core.exceptions import NotFoundError
from pullbox.core.issue_numbers import format_issue_number
from pullbox.core.metadata_identity import MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.core.metadata_scheduling import background_sync
from pullbox.core.operation_logging import committed_event, job_scope, trace_fields
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.locg import CatalogPendingError, LocgPausedError
from pullbox.schemas.metadata_snapshot import MetadataValues  # noqa: TC001 - runtime Pydantic model
from pullbox.schemas.series_metadata_links import LookupFailure, SeriesSyncStatus
from pullbox.services import gcd_variants, series_lookup
from pullbox.services.import_metadata_progress import refresh_existing_catalog_activity
from pullbox.services.locg_budget import DetailTiming
from pullbox.services.locg_catalog_refresh import PendingMatch  # noqa: TC001 - Pydantic checkpoint
from pullbox.services.metadata_issue_refresh import (
    IssueRefreshConflictError,
    refresh_issue_from_sources,
)
from pullbox.services.metadata_series_refresh import (
    SeriesRefreshError,
    refresh_series_catalog_from_sources,
)
from pullbox.services.metadata_sync import before_sync, queue_series_sync
from pullbox.services.series_metadata_links import SOURCE_LABELS
from pullbox.services.series_sidecar import sync_refreshed_series_sidecars
from pullbox.services.series_sync_diagnostics import SyncDiagnostics, match_key
from pullbox.services.series_sync_jobs import project_sync
from pullbox.services.series_sync_notices import reconcile_notices
from pullbox.services.series_sync_waits import ProviderWaitError
from pullbox.utilities.models import UtilityJob

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.metadata_identity import ExternalIdentityRef
    from pullbox.providers.metadata.locg import LocgDiscovery
    from pullbox.services.cover_sources import Factory
    from pullbox.services.library_artwork import CoverQueue
    from pullbox.services.metadata_series_refresh_state import RefreshEntityState
    from pullbox.utilities.job_queue import JobQueueManager

logger = structlog.get_logger(__name__)
_KIND = "series-provider-sync-v1"
_SERIES_SLOTS = 2
_END = {"finished", "cancelled", "failed"}
_LEGACY_PAUSE = "Provider still unavailable. Check Metadata settings before resuming."
_MAX_RETRIES = 3


class SyncBusyError(ValueError):
    """An explicit request must not replace another active run."""


class _Work(BaseModel):
    progress: SeriesSyncStatus
    diagnostics: SyncDiagnostics = Field(default_factory=SyncDiagnostics)
    owner: str
    created: datetime
    parents: dict[str, str]
    linked: bool
    # Keep the full identity guard even when the operator only added one provider.
    scope: tuple[str, ...] | None = None
    catalog_scope: tuple[str, ...] | None = None
    started: bool = False
    revision: int = 0
    variants_checked: bool = False
    previous: MetadataValues | None = None
    cursor: int = 0
    last: int = 0
    waits: int = 0
    due: datetime | None = None
    wait_provider: str | None = None
    waiting_for_locg: bool = False
    targets: list[series_lookup.LookupTarget] = Field(default_factory=list)
    pending: list[series_lookup.LookupTarget] = Field(default_factory=list)
    deferred: list[series_lookup.DeferredRead] = Field(default_factory=list)
    locg_reviews: list[PendingMatch] = Field(default_factory=list)

    def model_post_init(self, context: object) -> None:
        # Old runs persisted a generic retry warning even after a successful resume.
        # Remove that warning, but never change an operator's pause on load.
        if _LEGACY_PAUSE in self.progress.notices:
            self.progress.notices.remove(_LEGACY_PAUSE)

    def pause_outage(self, provider: str, reason: str) -> None:
        self.progress.paused = True
        self.progress.pause_error = (
            f"{provider}: {reason} after {_MAX_RETRIES} retries. "
            "Check provider status, then resume in Background Activity."
        )

    def schedule(self, wait: ProviderWaitError) -> None:
        self.progress.wait_reason = f"{wait.provider} {wait.reason}"
        self.waiting_for_locg = wait.provider == "LOCG"
        self.wait_provider = wait.provider
        self.due = datetime.now(UTC) + timedelta(seconds=wait.delay(self.waits))
        if wait.outage:
            self.waits += 1
            if self.waits > _MAX_RETRIES:
                self.pause_outage(wait.provider, wait.reason)
                self.waits = 0

    def includes(self, namespace: str) -> bool:
        return namespace in self.parents and (self.scope is None or namespace in self.scope)

    def deadline(self, reader: LocgDiscovery | None) -> datetime | None:
        return None if self.waiting_for_locg and reader is None else self.due

    def notice(self, message: str) -> None:
        if message not in self.progress.notices:
            self.progress.notices.append(message)

    def finish_scan(self) -> None:
        if not self.deferred:
            self.progress.phase = "files"
            return
        first = min(self.deferred, key=lambda item: item.due)
        if first.due <= datetime.now(UTC):
            return
        self.due = first.due
        self.wait_provider = first.label
        self.waiting_for_locg = first.source == "locg"
        self.progress.wait_reason = f"{first.label} {first.reason}"

    def postpone(
        self,
        iid: int,
        number: str,
        source: str,
        key: series_lookup.LinkKey,
        due: datetime,
        reason: str,
        attempts: int,
    ) -> None:
        # Share the deadline, not the failure count. Siblings haven't made a request.
        for pending in self.deferred:
            if pending.source == source and pending.due < due:
                pending.due = due
                pending.reason = reason
        self.deferred.append(
            series_lookup.DeferredRead(
                issue_id=iid,
                number=number,
                source=source,
                link=key,
                due=due,
                reason=reason,
                attempts=attempts,
            )
        )

    def record(self, iid: int, problems: list[LookupFailure]) -> None:
        state = self.progress
        if state.retrying:
            self.diagnostics.retry_failures.extend(problems)
            state.failures = [
                item for item in state.failures if item.issue_id != iid or not item.retryable
            ]
        already_counted = bool(problems) and any(item.issue_id == iid for item in state.failures)
        state.failures.extend(problems)
        if state.retrying:
            by_issue = {item.issue_id: item.number for item in state.failures}
            state.review = len(by_issue)
            state.examples = list(by_issue.values())[:5]
        elif problems and not already_counted:
            state.review += 1
            if len(state.examples) < 5:
                state.examples.append(problems[0].number)


def _rows() -> Select[Entry]:
    return select(Entry).where(Entry.provider_name == "library", Entry.cache_kind == _KIND)


async def _row(db: AsyncSession, sid: int, *, lock: bool = False) -> Entry | None:
    if lock and db.get_bind().dialect.name == "sqlite":
        # SQLite ignores FOR UPDATE. Reserve the writer before comparing revisions.
        await db.execute(update(Entry).where(false()).values(cache_key=Entry.cache_key))
    stmt = _rows().where(Entry.cache_key == str(sid)).execution_options(populate_existing=True)
    return await db.scalar(stmt.with_for_update() if lock else stmt)


def _save(row: Entry, work: _Work) -> None:
    progress = work.progress
    work.revision += 1
    progress.waiting = work.due is not None
    progress.can_retry = bool(work.targets) and progress.phase == "finished"
    row.request = {"active": not progress.paused and progress.phase not in _END}
    row.payload = work.model_dump(mode="json", exclude_none=True)
    row.fetched_at = datetime.now(UTC)
    # A paused job is not an expired provider response. Only completed runs age out.
    row.expires_at = (
        row.fetched_at + timedelta(days=30)
        if progress.phase in _END
        else datetime(9999, 1, 1, tzinfo=UTC)
    )


async def _checkpoint(db: AsyncSession, row: Entry, work: _Work) -> None:
    prior = (row.payload or {}).get("progress", {})
    previous_matches = None
    if prior.get("phase") == "catalog" and prior.get("run_id") == work.progress.run_id:
        previous_matches = {
            match_key(item) for item in SeriesSyncStatus.model_validate(prior).matches
        }
    _save(row, work)
    db.add(row)
    await project_sync(
        db,
        int(row.cache_key),
        work.progress,
        work.owner,
        started=work.started,
        resume_at=work.due,
        wait_provider=work.wait_provider,
        diagnostics=work.diagnostics,
        previous_matches=previous_matches,
        deferred={item.issue_id for item in work.deferred},
    )


async def guard_issue_unlink(
    db: AsyncSession, sid: int, iid: int, *, removed: tuple[ExternalIdentityRef, ...] = ()
) -> None:
    """Do not race a running sync or leave a retry referring to the detached link."""
    from pullbox.services.issue_unlink_library import UnlinkBlockedError
    from pullbox.services.series_metadata_links import SOURCE_LABELS

    row = await _row(db, sid, lock=bool(removed))
    if not row or row.expires_at <= datetime.now(UTC):
        return
    work = _Work.model_validate(row.payload)
    if work.progress.phase not in _END:
        raise UnlinkBlockedError("Finish or cancel the series metadata refresh before unlinking.")
    if not removed:
        return
    namespaces = {r.namespace.value for r in removed}
    labels = {
        label for source, label in SOURCE_LABELS.items() if source.identity_namespace in namespaces
    }
    if "locg" in namespaces:
        labels.add("LOCG")
    changed = False
    for targets in (work.pending, work.targets):
        for target in targets:
            if target.issue_id == iid:
                prior = target.sources
                target.sources = {
                    k: v
                    for k, v in target.sources.items()
                    if series_lookup.namespace(k) not in namespaces
                }
                changed |= target.sources != prior
        targets[:] = [t for t in targets if t.issue_id != iid or t.sources]
    progress = work.progress
    previous = len(progress.matches)
    progress.matches = [
        item
        for item in progress.matches
        if item.issue_id != iid or item.namespace not in namespaces
    ]
    changed |= previous != len(progress.matches)
    original = progress.failures
    progress.failures = [
        f for f in progress.failures if f.issue_id != iid or f.provider not in labels
    ]
    if progress.failures != original:
        if not any(f.issue_id == iid for f in progress.failures):
            progress.review = max(progress.review - 1, 0)
            numbers = {f.number for f in original if f.issue_id == iid}
            progress.examples = [n for n in progress.examples if n not in numbers]
        changed = True
    if changed:
        progress.can_retry = bool(work.targets) and progress.phase == "finished"
        row.payload = work.model_dump(mode="json", exclude_none=True)


async def verified_parents(db: AsyncSession, sid: int) -> dict[str, str]:
    from pullbox.services.locg_editions import linked_edition

    parents = {
        str(ns): key
        for ns, key in await db.execute(
            select(
                SeriesExternalIdentity.identity_namespace, SeriesExternalIdentity.external_id
            ).where(
                SeriesExternalIdentity.series_id == sid,
                SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
            )
        )
    }

    if "locg" not in parents and (edition := await linked_edition(db, sid)):
        parents["locg"] = f"edition:{edition.external_id}:{edition.event_id}"
    return parents


async def _bounds(db: AsyncSession, sid: int, work: _Work) -> None:
    count, last = (
        await db.execute(
            select(func.count(Issue.id), func.max(Issue.id)).where(Issue.series_id == sid)
        )
    ).one()
    work.last = last or 0
    work.progress.total = count


async def enqueue(
    db: AsyncSession,
    sid: int,
    username: str,
    *,
    linked: bool,
    before: RefreshEntityState | None,
    include_catalog: bool = False,
    prior_parents: dict[str, str] | None = None,
) -> SeriesSyncStatus:
    """Save the follow-up in the link/refresh transaction; never contact a provider here."""
    await db.flush()
    created = await db.scalar(select(Series.created_at).where(Series.id == sid).with_for_update())
    if not created:
        raise NotFoundError("Series", sid)
    row = await _row(db, sid, lock=True)
    if row is None:
        row = Entry(provider_name="library", cache_kind=_KIND, cache_key=str(sid))
    elif row.expires_at > datetime.now(UTC):
        prior = _Work.model_validate(row.payload)
        if prior.progress.phase not in _END and prior.created == created:
            raise SyncBusyError("Metadata synchronization is already running for this series.")
    parents = await verified_parents(db, sid)
    scope = None
    if prior_parents is not None:
        scope = tuple(sorted(k for k, v in parents.items() if prior_parents.get(k) != v))
        if not scope:
            raise SyncBusyError("No new provider link to synchronize. Reload this series.")
    work = _Work(
        progress=SeriesSyncStatus(
            run_id=uuid4().hex, phase="catalog" if linked or include_catalog else "issues"
        ),
        created=created,
        parents=parents,
        scope=scope,
        owner=username,
        linked=linked,
        previous=before.values if before else None,
    )
    work.diagnostics.trace = trace_fields(work.progress.run_id)
    await _bounds(db, sid, work)
    await _checkpoint(db, row, work)
    return work.progress


async def _read_status(
    db: AsyncSession, sid: int, expected_run_id: str | None = None
) -> tuple[Entry, _Work] | None:
    row = await _row(db, sid)
    if not row or row.expires_at <= datetime.now(UTC):
        return None
    work = _Work.model_validate(row.payload)
    if expected_run_id is not None and work.progress.run_id != expected_run_id:
        return None
    if work.created != await db.scalar(select(Series.created_at).where(Series.id == sid)):
        return None
    return row, work


async def history_status(
    db: AsyncSession, sid: int, run_id: str
) -> tuple[SeriesSyncStatus, SeriesSyncStatus] | None:
    """Keep the evidence from this exact run separate from currently valid actions."""
    loaded = await _read_status(db, sid, run_id)
    if not loaded:
        return None
    row, work = loaded
    recorded = work.progress.model_copy(deep=True)
    await _previous_run(db, sid, row, work)
    return recorded, work.progress


async def status(
    db: AsyncSession, sid: int, *, queue: SeriesSyncQueue | None = None
) -> SeriesSyncStatus | None:
    loaded = await _read_status(db, sid)
    if not loaded:
        return None
    row, work = loaded
    await _previous_run(db, sid, row, work)
    state = work.progress
    if (
        state.phase == "issues"
        and not state.paused
        and queue is not None
        and queue.spacing_until(state.run_id) is not None
    ):
        # Short in-flight waits are not durable pauses. Don't write to the
        # checkpoint here: a concurrent change would discard the worker's result.
        state.waiting = True
        state.wait_reason = "Waiting for LOCG request spacing"
    return work.progress


async def _previous_run(db: AsyncSession, sid: int, row: Entry, work: _Work) -> None:
    # Project legacy results on read without modifying the saved checkpoint.
    state = work.progress
    if state.phase == "finished":
        await reconcile_notices(db, sid, work.parents, state, work.locg_reviews)
    if (
        state.phase != "finished"
        or "failures" in row.payload["progress"]
        or not state.review
        or "locg" not in work.parents
        or not locg_enabled()
        or work.parents != await verified_parents(db, sid)
    ):
        return
    work.targets = await series_lookup.legacy_targets(
        db, sid, work.parents["locg"], state, row.fetched_at
    )
    state.failures = [
        LookupFailure(
            issue_id=item.issue_id,
            number=item.number,
            provider="LOCG",
            code="legacy",
            message="No saved issue details. The earlier refresh did not record the reason.",
            retryable=True,
        )
        for item in work.targets
    ]
    state.can_retry = bool(work.targets)


async def control(
    db: AsyncSession, sid: int, run_id: str, action: Literal["pause", "resume", "cancel", "retry"]
) -> SeriesSyncStatus:
    row = await _row(db, sid, lock=True)
    if not row or row.expires_at <= datetime.now(UTC):
        raise ValueError("This synchronization has expired. Refresh metadata to start again.")
    work = _Work.model_validate(row.payload)
    if (
        work.progress.run_id != run_id
        or (action != "retry" and work.progress.phase in _END)
        or work.created != await db.scalar(select(Series.created_at).where(Series.id == sid))
    ):
        raise ValueError("Synchronization changed. Reload this series.")
    work.progress.paused = action == "pause"
    if action != "pause":
        work.progress.pause_error = None
    if action == "retry":
        await _previous_run(db, sid, row, work)
        if (
            work.progress.phase != "finished"
            or not work.targets
            or work.parents != await verified_parents(db, sid)
        ):
            raise ValueError("No failed lookups to retry for these links. Reload this series.")
        work.pending, work.targets = work.targets, []
        work.progress.run_id = uuid4().hex
        work.diagnostics = SyncDiagnostics(
            retry_of=run_id, trace=trace_fields(work.progress.run_id)
        )
        work.started = False
        work.progress.retrying = True
        work.progress.phase = "issues"
        work.progress.done = 0
        work.progress.total = len(work.pending)
        work.progress.files_queued = False
        work.progress.covers_queued = 0
        work.progress.catalog_updated = False
        work.progress.locg_linked_count = 0
        work.progress.sidecar_outcome = None
        work.progress.sidecar_counts = None
        work.waits = 0
        work.due = None
        committed_event(
            db,
            logger,
            "series_lookup_retry_queued",
            job_id=work.progress.run_id,
            outcome="queued",
            series_id=sid,
            run_id=work.progress.run_id,
            prior_run_id=run_id,
            issues=len(work.pending),
        )
    elif action == "resume":
        if not work.due or work.due <= datetime.now(UTC):
            work.due = None
            work.wait_provider = None
            work.progress.wait_reason = None
    elif action == "cancel":
        work.progress.phase = "cancelled"
        work.deferred.clear()
        work.due = None
    await _checkpoint(db, row, work)
    return work.progress


async def restore_jobs(factory: Factory) -> None:
    """Adopt unfinished checkpoints from earlier versions without replaying past runs."""
    async with factory() as db:
        ids = list(
            await db.scalars(
                _rows()
                .with_only_columns(Entry.cache_key)
                .where(
                    Entry.expires_at > datetime.now(UTC),
                    or_(
                        Entry.request["active"].as_boolean().is_(True),
                        Entry.payload["progress"]["paused"].as_boolean().is_(True),
                    ),
                )
            )
        )
    for key in ids:
        async with factory.begin() as db:
            sid = int(key)
            row = await _row(db, sid, lock=True)
            if row is None:
                continue
            work = _Work.model_validate(row.payload)
            if (
                work.progress.phase in _END
                or await db.get(UtilityJob, work.progress.run_id) is not None
            ):
                continue
            if work.created == await db.scalar(select(Series.created_at).where(Series.id == sid)):
                await _checkpoint(db, row, work)


class SeriesSyncQueue:
    def __init__(
        self,
        factory: Factory,
        manager: JobQueueManager,
        artwork: CoverQueue,
        locg: LocgDiscovery | None,
    ):
        self.factory = factory
        self.manager = manager
        self.artwork = artwork
        self.locg = locg
        self.changed = asyncio.Event()
        self.task: asyncio.Task[None] | None = None
        self._lookups: dict[str, DetailTiming] = {}

    def spacing_until(self, run_id: str) -> datetime | None:
        timing = self._lookups.get(run_id)
        return timing.spacing_until if timing else None

    @property
    def _reader(self) -> LocgDiscovery | None:
        return self.locg if locg_enabled() else None

    def start(self) -> None:
        self.changed.set()
        self.task = asyncio.create_task(self._run(), name="series-provider-sync")

    async def close(self) -> None:
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def _run(self) -> None:
        async with asyncio.TaskGroup() as group:
            await self._schedule(group)

    async def _worker(self, sid: int) -> None:
        try:
            await self.manager.foreground.checkpoint()
            with background_sync():
                await self.step(sid)
        except Exception as exc:
            logger.warning("series_sync_interrupted", series_id=sid, error=type(exc).__name__)
            await asyncio.sleep(10)
        finally:
            self.changed.set()

    async def _schedule(self, group: asyncio.TaskGroup) -> None:
        running: dict[int, asyncio.Task[None]] = {}
        restored = False
        while True:
            self.changed.clear()
            running = {sid: task for sid, task in running.items() if not task.done()}
            if len(running) == _SERIES_SLOTS:
                await self.changed.wait()
                continue
            try:
                if not restored:
                    await restore_jobs(self.factory)
                    restored = True
                delay = None
                async with self.factory() as db:
                    now = datetime.now(UTC)
                    ready: list[int] = []
                    rows = await db.scalars(
                        _rows()
                        .where(
                            Entry.expires_at > now, Entry.request["active"].as_boolean().is_(True)
                        )
                        .order_by(Entry.fetched_at)
                    )
                    for row in rows:
                        sid = int(row.cache_key)
                        if sid in running:
                            continue
                        due = _Work.model_validate(row.payload).deadline(self._reader)
                        if not due or due <= now:
                            ready.append(sid)
                            if len(ready) + len(running) == _SERIES_SLOTS:
                                break
                            continue
                        delay = min(delay or float("inf"), (due - now).total_seconds())
                # Never share a session between workers or wait for a whole batch.
                for sid in ready:
                    running[sid] = group.create_task(self._worker(sid), name=f"series-sync-{sid}")
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.changed.wait(), timeout=delay)
            except Exception as exc:
                logger.warning("series_sync_interrupted", error=type(exc).__name__)
                await asyncio.sleep(10)

    async def step(self, sid: int) -> None:
        async with AsyncExitStack() as scope, self.factory() as db:
            row = await _row(db, sid, lock=True)
            if not row or not row.request.get("active") or row.expires_at <= datetime.now(UTC):
                return
            checkpoint = row.payload
            work = _Work.model_validate(checkpoint)
            scope.enter_context(job_scope(work.progress.run_id, work.diagnostics.trace))
            due = work.deadline(self._reader)
            if due and due > datetime.now(UTC):
                return
            if not work.started:
                work.started = True
                await _checkpoint(db, row, work)
                checkpoint = row.payload
                await db.commit()
            else:
                # Release the checkpoint lock before provider I/O. The final
                # comparison also detects pause followed by resume mid-request.
                await db.rollback()
            if work.waiting_for_locg and self._reader is None:
                work.waits = 0
            work.waiting_for_locg = False
            work.due = None
            work.wait_provider = None
            progress = work.progress
            progress.wait_reason = None
            phase = progress.phase
            try:
                if work.created != await db.scalar(
                    select(Series.created_at).where(Series.id == sid)
                ) or work.parents != await verified_parents(db, sid):
                    raise ValueError("Series changed")
                if work.includes("locg") and self._reader is None:
                    work.notice(
                        "LOCG is disabled. Its lookups were skipped. Saved links are unchanged."
                    )
                if phase == "catalog":
                    await self._catalog(db, sid, work)
                elif phase == "issues":
                    await self._issue(db, sid, work)
                elif phase == "files":
                    if (
                        work.includes("gcd")
                        and not work.variants_checked
                        and not progress.retrying
                        and get_settings().metadata_gcd_api_v2_enabled
                    ):
                        if not await gcd_variants.collect_series_variants(
                            db, sid, work.parents["gcd"]
                        ):
                            work.notice(
                                "GCD variants could not be verified. Existing covers were kept."
                            )
                        work.variants_checked = True
                    else:
                        await self._files(db, sid, work)
                if not work.due:
                    work.waits = 0
            except (LocgPausedError, ProviderWaitError) as exc_wait:
                await db.rollback()
                wait = (
                    ProviderWaitError.from_locg(exc_wait)
                    if isinstance(exc_wait, LocgPausedError)
                    else exc_wait
                )
                work.schedule(wait)
            except Exception as exc:
                await db.rollback()
                logger.warning(
                    "series_sync_stopped",
                    series_id=sid,
                    run_id=progress.run_id,
                    phase=phase,
                    error=type(exc).__name__,
                )
                progress.phase = "failed"
                work.diagnostics.stop_phase = phase
                work.diagnostics.error_type = type(exc).__name__
                work.notice(
                    "Synchronization stopped. Check provider links and Metadata settings, "
                    "then refresh metadata."
                )
            # A cancellation or replacement during network I/O wins over this
            # entire step, including its still-uncommitted library changes.
            row = await _row(db, sid, lock=True)
            if not row or row.payload != checkpoint:
                await db.rollback()
                return
            await _checkpoint(db, row, work)
            await db.commit()
        if phase == "catalog" and progress.phase == "issues":
            async with AsyncExitStack() as sidecars, self.factory() as db:
                sidecars.enter_context(job_scope(progress.run_id, work.diagnostics.trace))
                await refresh_existing_catalog_activity(db, sid)
                if work.previous:
                    result = await sync_refreshed_series_sidecars(
                        db, sid, previous_values=work.previous
                    )
                    if result:
                        row = await _row(db, sid, lock=True)
                        if row:
                            current = _Work.model_validate(row.payload)
                            if (
                                current.progress.run_id == progress.run_id
                                and current.progress.phase not in _END
                            ):
                                current.progress.sidecar_outcome = result.outcome
                                current.progress.sidecar_counts = result.counts
                                await _checkpoint(db, row, current)
                                await db.commit()
        if progress.files_queued:
            await self.manager.dispatch_next()

    async def _catalog(self, db: AsyncSession, sid: int, work: _Work) -> None:
        scope = work.catalog_scope or work.scope
        if self._reader is None and set(scope or work.parents) == {"locg"}:
            await _bounds(db, sid, work)
            work.progress.phase = "issues"
            return
        waits: dict[str, ProviderWaitError] = {}
        try:
            result = await refresh_series_catalog_from_sources(
                db,
                sid,
                link_metron_ids=True,
                defer_unverified=True,
                locg=self._reader if work.includes("locg") else None,
                cache_first=work.linked,
                only_providers=frozenset(scope) if scope is not None else None,
                stepwise=True,
                catalog_waits=waits,
            )
        except CatalogPendingError as pending:
            work.waiting_for_locg = True
            checked = pending.progress["checked"]
            total = pending.progress["total"]
            count = f"{checked} of {total}" if total else str(checked)
            work.progress.wait_reason = f"LOCG: {count} catalog entries checked, including variants"
            work.due = datetime.now(UTC) + timedelta(
                seconds=int(str(pending.progress["wait_seconds"]))
            )
            return
        except SeriesRefreshError as exc:
            await db.rollback()
            if exc.retry_after_seconds:
                raise ProviderWaitError(
                    exc.retry_after_seconds, "Series catalog", reason="request timeout", outage=True
                ) from exc
            work.diagnostics.catalog.update(
                {SOURCE_LABELS[o.source]: o.status.value for o in exc.outcomes}
            )
            work.notice(" ".join((str(exc), *exc.notices)))
            if not work.linked:
                work.progress.phase = "failed"
                return
        else:
            work.diagnostics.catalog.update(
                {SOURCE_LABELS[o.source]: o.status.value for o in result.outcomes}
            )
            for message in result.notices:
                work.notice(message)
            # Retries may cover only one provider. Keep the other catalogs' candidates.
            work.progress.matches = [
                item for item in work.progress.matches if scope and item.namespace not in scope
            ] + list(result.matches)
            if scope is None or "locg" in scope:
                work.locg_reviews.clear()
            work.progress.catalog_updated = True
            work.progress.locg_linked_count += result.locg_linked_count
            work.parents = await verified_parents(db, sid)
            if waits:
                # Keep successful catalogs committed. Retry only the missing providers,
                # then use the original issue scope when all catalogs are ready.
                work.catalog_scope = tuple(sorted({series_lookup.namespace(s) for s in waits}))
                work.schedule(max(waits.values(), key=lambda wait: wait.seconds))
                return
        await _bounds(db, sid, work)
        work.progress.phase = "issues"

    async def _issue(self, db: AsyncSession, sid: int, work: _Work) -> None:
        progress = work.progress
        target = work.pending[progress.done] if progress.retrying else None
        delayed = None
        if work.deferred and work.cursor == work.last:
            # Probe a failed lookup before untouched siblings sharing its deadline.
            delayed = min(work.deferred, key=lambda item: (item.due, -item.attempts))
            work.deferred.remove(delayed)
            target = delayed.target()
        stmt = select(Issue.id, Issue.issue_number_text, Issue.issue_number).where(
            Issue.series_id == sid
        )
        if target:
            stmt = stmt.where(Issue.id == target.issue_id)
        else:
            stmt = stmt.where(Issue.id > work.cursor, Issue.id <= work.last).order_by(Issue.id)
        item = (await db.execute(stmt.limit(1))).first()
        if item is None and target is None:
            work.cursor = work.last
            work.finish_scan()
            return
        # Pre-text designations have only the numeric column. Compare the same
        # effective number as the editor, not the string "None".
        current_number = (
            item.issue_number_text or format_issue_number(item.issue_number) if item else None
        )
        if target:
            iid, number = target.issue_id, target.number
        else:
            assert item is not None and current_number is not None
            iid, number = item.id, current_number
        verified = await series_lookup.links(db, iid, work.parents)
        only_sources = frozenset(target.sources) if target else None
        held = {}
        if not target and (work.scope is not None or work.deferred):
            verified = {ns: key for ns, key in verified.items() if work.includes(ns)}
            now = datetime.now(UTC)
            held = {
                entry.source: entry
                for entry in work.deferred
                if entry.due > now
                and series_lookup.namespace(entry.source) in verified
                and (entry.source != "locg" or self._reader is not None)
            }
            allowed = frozenset(
                source.value for source in MetadataSource if source.identity_namespace in verified
            ) | ({"locg"} if "locg" in verified and self._reader is not None else set())
            only_sources = allowed.difference(held)
        log = logger.bind(
            series_id=sid, issue_id=iid, run_id=progress.run_id, retry=progress.retrying
        )
        started = monotonic()
        timing = DetailTiming()
        access_deferred = False
        problems: list[LookupFailure] = []
        waits: dict[str, ProviderWaitError] = {}

        def review(code: str, message: str) -> None:
            problems.append(
                LookupFailure(
                    issue_id=iid, number=number, provider="Pullbox", code=code, message=message
                )
            )

        if target and (current_number is None or not target.matches(current_number, verified)):
            review(
                "changed_link", "The issue or its provider link changed. Review the current links."
            )
        elif not verified and work.scope == ("locg",):
            problems.append(
                LookupFailure(
                    issue_id=iid,
                    number=number,
                    provider="LOCG",
                    code="no_link",
                    message="No verified LOCG match. Use Link provider on the issue.",
                )
            )
        elif not verified:
            review("no_link", "No verified issue link. Use Link provider on the issue.")
        elif target and "locg" in target.sources and self._reader is None:
            if not delayed:
                review("disabled", "LOCG is disabled. Check Metadata settings.")
        elif held and not only_sources:
            pass  # No eligible source until the shared cooldown expires.
        elif set(verified) != {"locg"} or self._reader is not None:
            self._lookups[progress.run_id] = timing
            try:
                with structlog.contextvars.bound_contextvars(
                    series_id=sid, issue_id=iid, run_id=progress.run_id
                ):
                    result = await refresh_issue_from_sources(
                        db,
                        iid,
                        gcd_api_enabled=get_settings().metadata_gcd_api_v2_enabled,
                        locg=self._reader if work.includes("locg") else None,
                        cache_first=work.linked or progress.retrying,
                        series_sync=True,
                        only_sources=only_sources,
                        scoped_link=not progress.retrying and only_sources is not None,
                        locg_timing=timing,
                        defer=None if progress.retrying else waits,
                    )
                work.diagnostics.record_sources(result.source_results)
                if timing.operation:
                    work.diagnostics.count(
                        "LOCG", timing.failure or ("deferred" if result.locg_deferral else "ok")
                    )
                for source, blocked in waits.items():
                    key = verified.get(series_lookup.namespace(source))
                    if not key:
                        review(
                            "changed_link", "The provider link changed. Review the current links."
                        )
                        continue
                    attempts = delayed.attempts if delayed else 0
                    retry_at = datetime.now(UTC) + timedelta(seconds=blocked.delay(attempts))
                    if blocked.outage:
                        attempts += 1
                        if attempts > _MAX_RETRIES:
                            work.pause_outage(blocked.provider, blocked.reason)
                            attempts = 0
                    work.postpone(iid, number, source, key, retry_at, blocked.reason, attempts)
                    log.info(
                        "series_lookup_deferred",
                        provider=source,
                        reason=blocked.reason,
                        failed_attempts=attempts,
                        retry_at=retry_at.isoformat(),
                    )
                if result.notices:
                    problems, retry = series_lookup.failures(result, number, timing, verified)
                    if retry.sources:
                        work.targets.append(retry)
                if result.locg_deferral:
                    access_deferred = True
                    progress.locg_access = result.locg_deferral
                    log.warning(
                        "series_lookup_access_deferred",
                        provider="LOCG",
                        reason=result.locg_deferral,
                        http_status=timing.status,
                        rate_wait_ms=round(timing.wait * 1000),
                    )
            except (ProviderWaitError, LocgPausedError) as wait:
                log.info(
                    "series_lookup_wait",
                    provider=wait.provider if isinstance(wait, ProviderWaitError) else "LOCG",
                    wait_seconds=int(wait.seconds),
                    attempt=work.waits + 1,
                    http_status=timing.status,
                    rate_wait_ms=round(timing.wait * 1000),
                )
                raise
            except (ValueError, NotFoundError) as exc:
                await db.rollback()
                held.clear()
                log = log.bind(error=type(exc).__name__)
                if isinstance(exc, IssueRefreshConflictError):
                    review(exc.code, str(exc))
                elif isinstance(exc, NotFoundError):
                    review("not_found", "The library issue is no longer available.")
                elif isinstance(exc.__cause__, TimeoutError):
                    review("timeout", "The provider refresh timed out. Try again later.")
                else:
                    review(
                        "validation",
                        "The issue or provider data could not be verified. Review the issue links.",
                    )
            finally:
                self._lookups.pop(progress.run_id, None)
        for source, hold in held.items():
            work.postpone(
                iid,
                number,
                source,
                verified[series_lookup.namespace(source)],
                hold.due,
                hold.reason,
                0,
            )
        work.record(iid, problems)
        elapsed = monotonic() - started
        log = log.bind(
            elapsed_ms=round(elapsed * 1000),
            rate_wait_ms=round(timing.wait * 1000),
            locg_lookup_ms=round((timing.elapsed - timing.wait) * 1000),
            locg_operation=timing.operation,
        )
        for problem in problems:
            log.warning(
                "series_lookup_failed",
                provider=problem.provider,
                reason=problem.code,
                retryable=problem.retryable,
                http_status=timing.status if problem.provider == "LOCG" else None,
            )
        if not problems and not waits and not access_deferred and (target or timing.operation):
            log.info("series_lookup_complete", http_status=timing.status)
        if not delayed:
            work.cursor = iid
        if not any(item.issue_id == iid for item in work.deferred):
            progress.done += 1
        if progress.retrying:
            if progress.done == progress.total:
                progress.phase = "finished"
                work.pending.clear()
        elif work.cursor == work.last:
            work.finish_scan()

    async def _files(self, db: AsyncSession, sid: int, work: _Work) -> None:
        await db.rollback()
        try:
            work.progress.covers_queued = await self.artwork.queue_added(sid)
        except (OSError, ValueError):
            work.notice("Some covers could not be checked. Use Rebuild cover cache.")
        if work.previous and (after := await before_sync(db, sid)):
            work.progress.files_queued = await queue_series_sync(
                db,
                self.manager,
                work.owner,
                replace(after, values=work.previous),
                after,
                check_existing=True,
                sync_run_id=work.progress.run_id,
            )
        work.progress.phase = "finished"
