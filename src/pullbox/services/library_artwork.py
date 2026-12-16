"""Persistent, per-series artwork fills. Only identifiers and fingerprints survive restart."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import Select, select

from pullbox.config import get_settings
from pullbox.models import Issue, Series
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.services import cover_files, cover_resolver, cover_sources
from pullbox.services.provider_artwork import issue_cover_stem

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.cover_sources import Choice, Factory, LocgFetch

logger = structlog.get_logger(__name__)
_KIND = "library-artwork-v1"
_queues: dict[object, CoverQueue] = {}


def active_queue(bind: object) -> CoverQueue | None:
    return _queues.get(bind)


@dataclass(frozen=True)
class Item:
    iid: int
    label: str
    folder: Path
    stem: str
    reason: str
    stamp: str
    sources: tuple[Choice, ...]
    identity: tuple[object, ...]

    @property
    def token(self) -> str:
        return hashlib.sha256(repr(self).encode()).hexdigest()

    @property
    def eligible(self) -> bool:
        return self.reason in {"Missing", "Thumbnail only", "Damaged", "Reconnect"} and (
            bool(self.sources) or self.reason == "Reconnect"
        )


@dataclass(frozen=True)
class Plan:
    sid: int
    title: str
    items: tuple[Item, ...]

    @property
    def repairs(self) -> list[Item]:
        return [i for i in self.items if i.eligible]

    @property
    def token(self) -> str:
        return hashlib.sha256("".join(i.token for i in self.repairs).encode()).hexdigest()

    @property
    def unavailable(self) -> int:
        return sum(
            not i.eligible and i.reason in {"Missing", "Thumbnail only", "Damaged", "Protected"}
            for i in self.items
        )


def _inspect(
    base: Path,
    series: Series,
    issues: Sequence[Issue],
    sources: dict[int, tuple[Choice, ...]],
    requested: int | None,
) -> Plan:
    folder = base / str(series.id)
    manual = Path(series.path) if series.path else None
    legacy = get_settings().covers_dir / str(series.id)
    result = []
    rows: list[Series | Issue] = [series, *issues]
    for row in rows:
        issue = row if isinstance(row, Issue) else None
        iid = issue.id if issue else 0
        if requested is not None and iid != requested:
            continue
        stem = issue_cover_stem(issue.issue_number, issue.issue_number_text) if issue else "series"
        expected = f"/api/v1/issues/{iid}/cover" if iid else f"/api/v1/series/{series.id}/cover"
        label = f"Issue #{issue.effective_issue_number_text}" if issue else "Series"
        if row.cover_path and row.cover_path != expected:
            reason, stamp = "Local cover", "protected"
        else:
            reason, stamp = cover_files.audit(
                folder,
                stem,
                manual,
                legacy if legacy != folder and not iid else None,
                row.cover_path == expected,
            )
            if (
                iid
                and legacy != folder
                and any((legacy / f"issue_{iid}{ext}").is_file() for ext in cover_files.EXTENSIONS)
            ):
                reason, stamp = "Local cover", "protected"
            if not row.cover_path and reason == "Local cover":
                reason = "Reconnect"
        result.append(
            Item(
                iid,
                label,
                folder,
                stem,
                reason,
                stamp,
                sources[iid],
                (
                    series.id,
                    series.created_at,
                    series.path,
                    row.created_at,
                    row.cover_path,
                    row.cover_url,
                ),
            )
        )
    return Plan(series.id, series.title, tuple(result))


async def _plan(
    db: AsyncSession,
    sid: int,
    locg: bool,
    *,
    iid: int | None = None,
    writing: bool = False,
    share_representative: bool = False,
) -> Plan:
    query = select(Series).where(Series.id == sid)
    members = select(Issue).where(Issue.series_id == sid).order_by(Issue.issue_number, Issue.id)
    if iid:
        if share_representative:
            share_representative = (
                await db.scalar(members.with_only_columns(Issue.id).limit(1)) == iid
            )
        members = members.where(Issue.id == iid)
    elif iid == 0:
        # Only the first issue can supply a representative series cover.
        members = members.limit(1)
    if writing:
        query = query.with_for_update()
        members = members.with_for_update()
    series = await db.scalar(query)
    if not series:
        raise LookupError("Series no longer available")
    issues = list(await db.scalars(members))
    sources = await cover_sources.choices(db, series, issues, locg, iid=iid)
    base = await cover_resolver.resolve_covers_dir(db)
    if share_representative and issues and iid is not None:
        # Only share an exact, single source. Never try a second provider or a
        # different edition on behalf of a cover the reader did not open.
        representative = sources[issues[0].id]
        if len(representative) == 1 and representative == sources[0]:
            pair = await asyncio.to_thread(_inspect, base, series, issues, sources, None)
            if len(pair.repairs) == 2:
                return pair
            return Plan(sid, series.title, tuple(i for i in pair.items if i.iid == iid))
    return await asyncio.to_thread(_inspect, base, series, issues, sources, iid)


def _work(sid: int) -> Select[Entry]:
    return select(Entry).where(
        Entry.provider_name == "artwork", Entry.cache_kind == _KIND, Entry.cache_key == str(sid)
    )


class CoverQueue:
    def __init__(self, factory: Factory, locg: LocgFetch | None = None):
        self.factory = factory
        self.locg = locg
        self._worker: asyncio.Task[None] | None = None
        self._changes = asyncio.Lock()
        self._wake = asyncio.Event()
        self._priority: tuple[int, int] | None = None

    async def preview(self, series_id: int) -> Plan:
        async with self.factory() as db:
            return await _plan(db, series_id, self.locg is not None)

    async def enqueue(self, plan: Plan) -> None:
        if not plan.repairs:
            return
        now = datetime.now(UTC)
        async with self._changes, self.factory.begin() as db:
            work = await db.scalar(_work(plan.sid).with_for_update())
            if work and work.payload.get("pending") and work.expires_at > now:
                # A visible cover can be requested before the SeriesAdded subscriber runs.
                pending = work.payload["pending"]
                seen = {row[0] for row in pending} | set(work.payload.get("failures", []))
                extra = [[i.iid, i.token] for i in plan.repairs if i.iid not in seen]
                if extra:
                    work.payload = {
                        **work.payload,
                        "pending": [*pending, *extra],
                        "total": work.payload["total"] + len(extra),
                    }
                    self._wake.set()
                return
            if not work:
                work = Entry(
                    provider_name="artwork", cache_kind=_KIND, cache_key=str(plan.sid), request={}
                )
                db.add(work)
            work.request = {"active": True}
            work.payload = {
                "pending": [[item.iid, item.token] for item in plan.repairs],
                "total": len(plan.repairs),
                "saved": 0,
                "skipped": 0,
                "cancelled": False,
            }
            work.expires_at = now + timedelta(days=30)
            work.fetched_at = now
        self._wake.set()

    async def queue_added(self, sid: int) -> None:
        await self.enqueue(await self.preview(sid))

    async def queue_series_cover(self, sid: int) -> bool:
        """A routine series refresh/backfill must not schedule an entire catalog."""
        async with self.factory() as db:
            plan = await _plan(db, sid, self.locg is not None, iid=0)
        if not plan.repairs:
            return False
        await self.enqueue(plan)
        return True

    async def ensure(self, sid: int, iid: int) -> bool:
        """Share an existing fill or request just the visible missing row."""
        plan = None
        async with self.factory() as db:
            last = await db.scalar(_work(sid))
            now = datetime.now(UTC)
            if (
                last
                and last.fetched_at > now - timedelta(minutes=15)
                and (last.payload.get("cancelled") or iid in last.payload.get("failures", []))
            ):
                return False
            if (
                not last
                or last.expires_at <= now
                or not any(row[0] == iid for row in last.payload["pending"])
            ):
                plan = await _plan(
                    db, sid, self.locg is not None, iid=iid, share_representative=True
                )
        if plan:
            if not plan.repairs:
                return False
            await self.enqueue(plan)
        self.prioritize(sid, iid)
        try:
            async with asyncio.timeout(12):
                while True:
                    async with self.factory() as db:
                        last = await db.scalar(_work(sid))
                        if not last or not any(r[0] == iid for r in last.payload["pending"]):
                            return bool(last and iid not in last.payload.get("failures", []))
                    await asyncio.sleep(0.35)
        except TimeoutError:
            return False

    async def cancel(self, sid: int) -> None:
        async with self._changes, self.factory.begin() as db:
            work = await db.scalar(_work(sid).with_for_update())
            if work and work.payload.get("pending"):
                work.request = {"active": False}
                work.payload = {**work.payload, "pending": [], "cancelled": True}

    async def status(self, sid: int) -> dict[str, Any] | None:
        async with self.factory() as db:
            work = await db.scalar(_work(sid))
            if not work:
                return None
            return {**work.payload, "pending": len(work.payload["pending"])}

    def prioritize(self, sid: int, iid: int) -> None:
        self._priority = (sid, iid)

    def start(self) -> None:
        _queues[self.factory.kw["bind"]] = self
        self._wake.set()
        self._worker = asyncio.create_task(self._run(), name="library-covers")

    async def close(self) -> None:
        if active_queue(self.factory.kw["bind"]) is self:
            del _queues[self.factory.kw["bind"]]
        if self._worker:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            try:
                await self.drain()
            except Exception as exc:
                logger.warning("artwork_queue_interrupted", error=type(exc).__name__)
                await asyncio.sleep(30)
                self._wake.set()

    async def _next(self) -> tuple[int, int, str] | None:
        async with self.factory() as db:
            stmt = select(Entry).where(
                Entry.provider_name == "artwork",
                Entry.cache_kind == _KIND,
                Entry.expires_at > datetime.now(UTC),
                Entry.request["active"].as_boolean().is_(True),
            )
            job = None
            if self._priority:
                job = await db.scalar(stmt.where(Entry.cache_key == str(self._priority[0])))
            if not job:
                job = await db.scalar(stmt.order_by(Entry.fetched_at).limit(1))
            if not job:
                return None
            sid = int(job.cache_key)
            items = job.payload["pending"]
            pair = items[0]
            if self._priority and self._priority[0] == sid:
                pair = next((entry for entry in items if entry[0] == self._priority[1]), pair)
                self._priority = None
            return sid, int(pair[0]), str(pair[1])

    async def drain(self) -> None:
        previous: tuple[int, Choice, bytes] | None = None
        data: bytes | None
        while work := await self._next():
            sid, iid, token = work
            success = False
            try:
                async with self.factory() as db:
                    current = await _plan(db, sid, self.locg is not None, iid=iid)
                item = next((i for i in current.items if i.iid == iid), None)
                if item and item.token == token and item.eligible:
                    if item.reason == "Reconnect":
                        success = await self._save(sid, item, None)
                    else:
                        for choice in item.sources:
                            if previous and previous[:2] == (sid, choice):
                                data = previous[2]
                            else:
                                data = await cover_sources.fetch(
                                    self.factory, self.locg, choice, iid
                                )
                            if data is not None:
                                previous = (sid, choice, data)
                                success = await self._save(sid, item, data)
                                break
            except Exception as exc:
                logger.warning(
                    "artwork_item_skipped", series_id=sid, issue_id=iid, error=type(exc).__name__
                )
            async with self._changes, self.factory.begin() as db:
                job = await db.scalar(_work(sid).with_for_update())
                if not job or [iid, token] not in job.payload["pending"]:
                    continue
                pending = [v for v in job.payload["pending"] if v != [iid, token]]
                field = "saved" if success else "skipped"
                failed = job.payload.get("failures", [])
                job.payload = {
                    **job.payload,
                    "pending": pending,
                    field: job.payload[field] + 1,
                    "failures": failed if success else [*failed, iid],
                }
                job.request = {"active": bool(pending)}
            await asyncio.sleep(0.2)

    async def _save(self, sid: int, item: Item, data: bytes | None) -> bool:
        async with self._changes, self.factory.begin() as db:
            job = await db.scalar(_work(sid).with_for_update())
            if not job or [item.iid, item.token] not in job.payload["pending"]:
                return False
            current = await _plan(db, sid, self.locg is not None, iid=item.iid, writing=True)
            if item not in current.items:
                return False
            if data is not None:
                await asyncio.to_thread(
                    cover_files.install, item.folder / f"{item.stem}.jpg", data, item.stamp
                )
            if item.iid:
                issue = await db.get(Issue, item.iid)
                if not issue:
                    return False
                issue.cover_path = f"/api/v1/issues/{item.iid}/cover"
            else:
                series = await db.get(Series, sid)
                if not series:
                    return False
                series.cover_path = f"/api/v1/series/{sid}/cover"
                # Replacing series.jpg in place must invalidate immutable browser URLs.
                series.updated_at = datetime.now(UTC)
        return True
