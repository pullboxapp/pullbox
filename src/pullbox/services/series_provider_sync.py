"""Checkpoint explicit, interactive series operations. No scheduled provider discovery."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

import structlog
from pydantic import BaseModel
from sqlalchemy import Select, func, select

from pullbox.config import get_settings
from pullbox.core.exceptions import NotFoundError
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.locg import CatalogPendingError, LocgPausedError
from pullbox.schemas.metadata_snapshot import MetadataValues  # noqa: TC001 - runtime Pydantic model
from pullbox.schemas.series_metadata_links import SeriesSyncStatus
from pullbox.services.metadata_issue_refresh import ProviderWaitError, refresh_issue_from_sources
from pullbox.services.metadata_series_refresh import (
    SeriesRefreshError,
    refresh_series_catalog_from_sources,
)
from pullbox.services.metadata_sync import before_sync, queue_series_sync
from pullbox.services.series_sidecar import sync_refreshed_series_sidecars

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.providers.metadata.locg import LocgDiscovery
    from pullbox.services.cover_sources import Factory
    from pullbox.services.library_artwork import CoverQueue
    from pullbox.services.metadata_series_refresh_state import RefreshEntityState
    from pullbox.utilities.job_queue import JobQueueManager

logger = structlog.get_logger(__name__)
_KIND = "series-provider-sync-v1"
_END = {"finished", "cancelled", "failed"}


class SyncBusyError(ValueError):
    """An explicit request must not replace another active run."""


class _Work(BaseModel):
    progress: SeriesSyncStatus
    owner: str
    created: datetime
    parents: dict[str, str]
    linked: bool
    previous: MetadataValues | None = None
    cursor: int = 0
    last: int = 0
    waits: int = 0
    due: datetime | None = None
    waiting_for_locg: bool = False

    def deadline(self, reader: LocgDiscovery | None) -> datetime | None:
        return None if self.waiting_for_locg and reader is None else self.due

    def notice(self, message: str) -> None:
        if message not in self.progress.notices:
            self.progress.notices.append(message)

    def review(self, number: str) -> None:
        self.progress.review += 1
        if len(self.progress.examples) < 5:
            self.progress.examples.append(number)


def _rows() -> Select[Entry]:
    return select(Entry).where(Entry.provider_name == "library", Entry.cache_kind == _KIND)


async def _row(db: AsyncSession, sid: int, *, lock: bool = False) -> Entry | None:
    stmt = _rows().where(Entry.cache_key == str(sid)).execution_options(populate_existing=True)
    return await db.scalar(stmt.with_for_update() if lock else stmt)


def _save(row: Entry, work: _Work) -> None:
    progress = work.progress
    progress.waiting = work.due is not None
    row.request = {"active": not progress.paused and progress.phase not in _END}
    row.payload = work.model_dump(mode="json", exclude_none=True)
    row.fetched_at = datetime.now(UTC)
    row.expires_at = row.fetched_at + timedelta(days=30)


async def _parents(db: AsyncSession, sid: int) -> dict[str, str]:
    return {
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


async def _bounds(db: AsyncSession, sid: int, work: _Work) -> None:
    count, last = (
        await db.execute(
            select(func.count(Issue.id), func.max(Issue.id)).where(Issue.series_id == sid)
        )
    ).one()
    work.last = last or 0
    work.progress.total = count


async def enqueue(
    db: AsyncSession, sid: int, username: str, *, linked: bool, before: RefreshEntityState | None
) -> None:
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
    work = _Work(
        progress=SeriesSyncStatus(run_id=uuid4().hex, phase="catalog" if linked else "issues"),
        created=created,
        parents=await _parents(db, sid),
        owner=username,
        linked=linked,
        previous=before.values if before else None,
    )
    await _bounds(db, sid, work)
    _save(row, work)
    db.add(row)


async def status(db: AsyncSession, sid: int) -> SeriesSyncStatus | None:
    row = await _row(db, sid)
    if not row or row.expires_at <= datetime.now(UTC):
        return None
    work = _Work.model_validate(row.payload)
    if work.created != await db.scalar(select(Series.created_at).where(Series.id == sid)):
        return None
    return work.progress


async def control(
    db: AsyncSession, sid: int, run_id: str, action: Literal["pause", "resume", "cancel"]
) -> SeriesSyncStatus:
    row = await _row(db, sid, lock=True)
    if not row or row.expires_at <= datetime.now(UTC):
        raise ValueError("This synchronization has expired. Refresh metadata to start again.")
    work = _Work.model_validate(row.payload)
    if (
        work.progress.run_id != run_id
        or work.progress.phase in _END
        or work.created != await db.scalar(select(Series.created_at).where(Series.id == sid))
    ):
        raise ValueError("Synchronization changed. Reload this series.")
    work.progress.paused = action == "pause"
    if action == "cancel":
        work.progress.phase = "cancelled"
        work.due = None
    _save(row, work)
    return work.progress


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
        while True:
            self.changed.clear()
            try:
                delay = None
                async with self.factory() as db:
                    now = datetime.now(UTC)
                    sid = None
                    rows = await db.scalars(
                        _rows()
                        .where(
                            Entry.expires_at > now, Entry.request["active"].as_boolean().is_(True)
                        )
                        .order_by(Entry.fetched_at)
                    )
                    for row in rows:
                        due = _Work.model_validate(row.payload).deadline(self._reader)
                        if not due or due <= now:
                            sid = int(row.cache_key)
                            break
                        delay = min(delay or float("inf"), (due - now).total_seconds())
                if sid is not None:
                    await self.step(sid)
                    continue
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.changed.wait(), timeout=delay)
            except Exception as exc:
                logger.warning("series_sync_interrupted", error=type(exc).__name__)
                await asyncio.sleep(10)

    async def step(self, sid: int) -> None:
        async with self.factory() as db:
            row = await _row(db, sid)
            if not row or not row.request.get("active") or row.expires_at <= datetime.now(UTC):
                return
            checkpoint = row.payload
            work = _Work.model_validate(checkpoint)
            due = work.deadline(self._reader)
            if due and due > datetime.now(UTC):
                return
            if work.waiting_for_locg and self._reader is None:
                work.waits = 0
            work.waiting_for_locg = False
            work.due = None
            progress = work.progress
            phase = progress.phase
            try:
                if work.created != await db.scalar(
                    select(Series.created_at).where(Series.id == sid)
                ) or work.parents != await _parents(db, sid):
                    raise ValueError("Series changed")
                if "locg" in work.parents and self._reader is None:
                    work.notice(
                        "LOCG is disabled. Its lookups were skipped. Saved links are unchanged."
                    )
                if phase == "catalog":
                    await self._catalog(db, sid, work)
                elif phase == "issues":
                    await self._issue(db, sid, work)
                elif phase == "files":
                    await self._files(db, sid, work)
                if not work.due:
                    work.waits = 0
            except (LocgPausedError, ProviderWaitError) as wait:
                await db.rollback()
                work.waits += 1
                if work.waits > 3:
                    progress.paused = True
                    work.notice(
                        "Provider still unavailable. Check Metadata settings before resuming."
                    )
                else:
                    work.waiting_for_locg = isinstance(wait, LocgPausedError)
                    work.due = datetime.now(UTC) + timedelta(seconds=max(1, wait.seconds))
            except Exception as exc:
                await db.rollback()
                logger.warning(
                    "series_sync_stopped", series_id=sid, phase=phase, error=type(exc).__name__
                )
                progress.phase = "failed"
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
            _save(row, work)
            await db.commit()
        if phase == "catalog" and progress.phase == "issues" and work.previous:
            async with self.factory() as db:
                await sync_refreshed_series_sidecars(db, sid, previous_values=work.previous)
        if progress.files_queued:
            await self.manager.dispatch_next()

    async def _catalog(self, db: AsyncSession, sid: int, work: _Work) -> None:
        if self._reader is None and work.parents.keys() == {"locg"}:
            work.progress.phase = "issues"
            return
        try:
            result = await refresh_series_catalog_from_sources(
                db,
                sid,
                link_metron_ids=True,
                defer_unverified=True,
                locg=self._reader,
                cache_first=True,
                stepwise=True,
            )
        except CatalogPendingError as pending:
            work.waiting_for_locg = True
            work.due = datetime.now(UTC) + timedelta(
                seconds=int(str(pending.progress["wait_seconds"]))
            )
            return
        except SeriesRefreshError as exc:
            await db.rollback()
            if exc.retry_after_seconds:
                raise ProviderWaitError(exc.retry_after_seconds) from exc
            work.notice(str(exc))
        else:
            for message in result.notices:
                work.notice(message)
            work.parents = await _parents(db, sid)
        await _bounds(db, sid, work)
        work.progress.phase = "issues"

    async def _issue(self, db: AsyncSession, sid: int, work: _Work) -> None:
        item = (
            await db.execute(
                select(Issue.id, Issue.issue_number_text)
                .where(Issue.series_id == sid, Issue.id > work.cursor, Issue.id <= work.last)
                .order_by(Issue.id)
                .limit(1)
            )
        ).first()
        if not item:
            work.progress.phase = "files"
            return
        iid, number = item
        verified = set(
            await db.scalars(
                select(IssueExternalIdentity.identity_namespace).where(
                    IssueExternalIdentity.issue_id == iid,
                    IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
                    IssueExternalIdentity.identity_namespace.in_(work.parents.keys()),
                )
            )
        )
        if not verified:
            work.review(str(number))
        elif verified != {"locg"} or self._reader is not None:
            try:
                result = await refresh_issue_from_sources(
                    db,
                    iid,
                    gcd_api_enabled=get_settings().metadata_gcd_api_v2_enabled,
                    locg=self._reader,
                    cache_first=work.linked,
                    series_sync=True,
                )
                if result.notices:
                    work.review(str(number))
                if result.locg_deferral == "unreleased":
                    work.progress.locg_unreleased += 1
                    if len(work.progress.locg_examples) < 5:
                        work.progress.locg_examples.append(str(number))
                elif result.locg_deferral:
                    work.progress.locg_access = result.locg_deferral
            except (ValueError, NotFoundError):
                await db.rollback()
                work.review(str(number))
        work.cursor = iid
        work.progress.done += 1
        if work.cursor == work.last:
            work.progress.phase = "files"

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
            )
        work.progress.phase = "finished"
