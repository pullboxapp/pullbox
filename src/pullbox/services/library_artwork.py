"""Persistent, per-series artwork fills. Only identifiers and fingerprints survive restart."""

from __future__ import annotations

import asyncio
import hashlib
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import structlog
from sqlalchemy import Select, select

from pullbox.config import get_settings
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.models import Issue, IssueCoverListing, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.locg import CatalogPreviewError
from pullbox.providers.metadata.locg_artwork import artwork_target
from pullbox.services import (
    artwork_repair,
    character_artwork,
    cover_files,
    cover_resolver,
    cover_sources,
    creator_artwork,
    portrait_cache,
    variant_artwork,
)
from pullbox.services.artwork_jobs import project_artwork, stop_artwork
from pullbox.services.character_artwork import PORTRAIT_BASE
from pullbox.services.locg_budget import ArtworkDeferredError, ArtworkLedger
from pullbox.services.provider_artwork import issue_cover_stem
from pullbox.utilities.job_queue_scheduling import ForegroundActivity

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.cover_sources import Choice, Factory, LocgFetch

logger = structlog.get_logger(__name__)
_KIND = "library-artwork-v1"
# Negative queue keys below the character range are never passed to SQL.
CREATOR_BASE = -(1 << 64)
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
    variant_issue_id: int | None = field(default=None, repr=False)
    bindings: frozenset[str] = field(default_factory=frozenset, repr=False)
    skipped: bool = field(default=False, repr=False)
    local_problem: str = field(default="", repr=False)
    local_source: Choice | None = field(default=None, repr=False)
    thumbnail: str | None = field(default=None, repr=False)

    @property
    def path(self) -> Path:
        return self.folder / f"{self.stem}.jpg"

    @property
    def issue_id(self) -> int:
        # Negative queue keys are reserved for variant listings and portraits.
        return self.variant_issue_id or self.iid

    @property
    def token(self) -> str:
        if self.thumbnail is not None:
            return hashlib.sha256(repr((self, self.thumbnail)).encode()).hexdigest()
        return hashlib.sha256(repr(self).encode()).hexdigest()

    @property
    def eligible(self) -> bool:
        return self.reason in {"Reconnect", "Rebuild thumbnail"} or (
            self.reason in {"Missing", "Thumbnail only", "Damaged"} and bool(self.sources)
        )

    @property
    def locg_only(self) -> bool:
        return (
            self.reason != "Reconnect"
            and bool(self.sources)
            and all(s.provider == "locg" for s in self.sources)
        )


@dataclass(frozen=True)
class Plan:
    sid: int
    title: str
    items: tuple[Item, ...]
    locg: bool = False
    online: bool | None = None
    include_skipped: bool = True
    excluded_skipped: int = 0

    @property
    def repairs(self) -> list[Item]:
        return [i for i in self.items if i.eligible]

    @property
    def token(self) -> str:
        approval = [(i.token, sorted(i.bindings)) for i in self.repairs]
        return hashlib.sha256(
            repr((self.online, self.include_skipped, approval)).encode()
        ).hexdigest()

    @property
    def online_counts(self) -> dict[str, int]:
        return dict(
            Counter(
                label
                for item in self.repairs
                for label in sorted({s.label for s in item.sources if s.provider != "comic"})
            )
        )

    @property
    def fallback_count(self) -> int:
        return sum(
            len(item.sources) > 1 and item.sources[0].provider == "comic" for item in self.repairs
        )

    @property
    def online_first(self) -> int:
        return sum(bool(i.sources) and i.sources[0].provider != "comic" for i in self.repairs)

    @property
    def unavailable(self) -> int:
        return sum(
            not i.eligible and i.reason not in {"Ready", "Local cover", "Identical copies"}
            for i in self.items
        )


def _grid_item(item: Item) -> Item:
    if item.reason != "Ready":
        return item
    reason, state = cover_files.grid_status(
        item.path, item.folder / "thumbnails" / item.path.name, portrait=item.iid < PORTRAIT_BASE
    )
    if reason == "Ready":
        return item
    return replace(item, reason=reason, thumbnail=state, sources=())


def _inspect(
    base: Path,
    series: Series,
    issues: Sequence[Issue],
    sources: dict[int, cover_sources.CoverOptions],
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
                legacy if legacy != folder else None,
                row.cover_path == expected,
                legacy_stem=f"issue_{iid}" if iid else None,
                identify_duplicates=True,
            )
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
                () if reason == "Reconnect" else sources[iid].sources,
                (
                    series.id,
                    series.created_at,
                    series.path,
                    row.created_at,
                    row.cover_path,
                    row.cover_url,
                ),
                bindings=sources[iid].bindings,
                skipped=bool(issue and issue.status == IssueStatus.SKIPPED),
                local_problem=sources[iid].local_problem,
                local_source=next((s for s in sources[iid].sources if s.provider == "comic"), None),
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
    include_variants: bool = False,
    portraits: bool = False,
    creators: bool = False,
) -> Plan:
    query = select(Series).where(Series.id == sid)
    members = select(Issue).where(Issue.series_id == sid).order_by(Issue.issue_number, Issue.id)
    creator_id = CREATOR_BASE - iid if iid is not None and iid < CREATOR_BASE else None
    cid = PORTRAIT_BASE - iid if iid is not None and CREATOR_BASE < iid < PORTRAIT_BASE else None
    variant_id = -iid if iid is not None and PORTRAIT_BASE < iid < 0 else None
    if variant_id:
        members = (
            members.join(IssueExternalIdentity, IssueExternalIdentity.issue_id == Issue.id)
            .join(IssueCoverListing, IssueCoverListing.identity_id == IssueExternalIdentity.id)
            .where(IssueCoverListing.id == variant_id)
        )
    elif iid and iid > 0:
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
    issues = [] if cid or creator_id else list(await db.scalars(members))
    skipped = {i.id for i in issues if i.status == IssueStatus.SKIPPED}
    extras = []
    if include_variants or cid:
        for portrait in await character_artwork.repairs(db, sid, portraits, cid):
            if (
                cid
                and await db.scalar(select(Issue.status).where(Issue.id == portrait.iid))
                == IssueStatus.SKIPPED
            ):
                skipped.add(portrait.iid)
            extras.append(
                Item(
                    PORTRAIT_BASE - portrait.cid,
                    f"Portrait: {portrait.name}",
                    portrait.path.parent,
                    portrait.path.stem,
                    portrait.reason,
                    portrait.stamp,
                    portrait.sources,
                    (portrait.cid, sid, portrait.iid),
                    variant_issue_id=portrait.iid,
                    skipped=portrait.iid in skipped,
                )
            )
    if include_variants or creator_id:
        for creator in await creator_artwork.repairs(db, sid, creators, creator_id):
            extras.append(
                Item(
                    CREATOR_BASE - creator.cid,
                    f"Creator: {creator.name}",
                    creator.path.parent,
                    creator.path.stem,
                    creator.reason,
                    creator.stamp,
                    creator.sources,
                    (creator.cid, sid, creator.iid, creator.owner),
                    variant_issue_id=creator.iid,
                    skipped=creator.skipped,
                )
            )
    if cid or creator_id:
        return Plan(sid, series.title, tuple(extras))
    if include_variants or variant_id:
        numbers = {issue.id: issue.effective_issue_number_text for issue in issues}
        for target in await variant_artwork.repairs(db, sid, locg, variant_id):
            row = target.group.anchor
            extras.append(
                Item(
                    -row.id,
                    f"Issue #{numbers[target.iid]}: {target.name}",
                    target.path.parent,
                    target.path.stem,
                    target.reason,
                    target.stamp,
                    target.sources,
                    (target.iid, series.id, series.created_at, target.group),
                    variant_issue_id=target.iid,
                    skipped=target.iid in skipped,
                )
            )
    if variant_id:
        return Plan(sid, series.title, tuple(extras))
    sources = await cover_sources.choices(db, series, issues, locg, iid=iid)
    base = await cover_resolver.resolve_covers_dir(db)
    if share_representative and issues and iid is not None:
        # Only share an exact, single source. Never try a second provider or a
        # different edition on behalf of a cover the reader did not open.
        representative = sources[issues[0].id].sources
        if len(representative) == 1 and representative == sources[0].sources:
            pair = await asyncio.to_thread(_inspect, base, series, issues, sources, None)
            if len(pair.repairs) == 2:
                return pair
            return Plan(sid, series.title, tuple(i for i in pair.items if i.iid == iid))
    primary = await asyncio.to_thread(_inspect, base, series, issues, sources, iid)
    return replace(primary, items=(*primary.items, *extras), locg=locg)


def _work(sid: int) -> Select[Entry]:
    return select(Entry).where(
        Entry.provider_name == "artwork", Entry.cache_kind == _KIND, Entry.cache_key == str(sid)
    )


class CoverQueue:
    def __init__(
        self,
        factory: Factory,
        locg: LocgFetch | None = None,
        *,
        portrait_fetch: LocgFetch | None = None,
        creator_portrait_fetch: LocgFetch | None = None,
        foreground: ForegroundActivity | None = None,
    ):
        self.foreground = foreground or ForegroundActivity()
        self.portrait_fetch = portrait_fetch
        self.creator_portrait_fetch = creator_portrait_fetch
        self.factory = factory
        self.locg = locg
        self._worker: asyncio.Task[None] | None = None
        self._changes = asyncio.Lock()
        self._wake = asyncio.Event()
        self._priority: tuple[int, int] | None = None
        self._next_expiry: datetime | None = None

    async def preview(self, series_id: int) -> Plan:
        async with self.factory() as db:
            return await _plan(
                db,
                series_id,
                self.locg is not None and locg_enabled(),
                include_variants=True,
                portraits=self.portrait_fetch is not None,
                creators=self.creator_portrait_fetch is not None,
            )

    async def rebuild_preview(
        self, series_id: int, *, online: bool = False, include_skipped: bool = False
    ) -> Plan:
        """Scope the manual utility without changing automatic or on-demand fills."""
        plan = await self.preview(series_id)
        items = []
        for item in plan.items:
            if item.skipped and not include_skipped:
                continue
            allowed = tuple(s for s in item.sources if include_skipped or not s.from_skipped)
            sources = allowed if online else tuple(s for s in allowed if s.provider == "comic")
            reason = item.reason
            if reason in {"Missing", "Thumbnail only", "Damaged"} and not sources:
                if item.local_problem:
                    reason = item.local_problem
                elif allowed:
                    reason = "Online only"
                elif item.sources:
                    reason = "Skipped issue cover"
            items.append(replace(item, sources=sources, reason=reason))
        return replace(
            plan,
            items=await asyncio.to_thread(lambda: tuple(map(_grid_item, items))),
            online=online,
            locg=online and plan.locg,
            include_skipped=include_skipped,
            excluded_skipped=len(plan.items) - len(items),
        )

    async def enqueue(self, plan: Plan, *, automatic: bool = False) -> bool:
        if not plan.repairs:
            return False
        now = datetime.now(UTC)
        locg_only = [i.iid for i in plan.repairs if i.locg_only]
        # Capture the original scope, not a setting toggled after the preview.
        guards = {
            str(i.iid): artwork_repair.guard(
                i,
                automatic=automatic and plan.online is None,
                include_skipped=plan.include_skipped,
                locg=plan.locg or any(s.provider == "locg" for s in i.sources),
            )
            for i in plan.repairs
        }
        async with self._changes, self.factory.begin() as db:
            work = await db.scalar(_work(plan.sid).with_for_update())
            if work and work.payload.get("pending") and work.expires_at > now:
                # Never merge a refresh or a second preview into an approved rebuild.
                if plan.online is not None or work.payload.get("manual_rebuild"):
                    return False
                # A visible cover can be requested before the SeriesAdded subscriber runs.
                pending = work.payload["pending"]
                queued = dict(pending)
                seen = set(queued) | set(work.payload.get("failures", []))
                extra = [[i.iid, i.token] for i in plan.repairs if i.iid not in seen]
                # Revisit just the parked targets with a usable alternative. The
                # worker still revalidates the plan and honors the provider hold.
                waiting = set(work.payload.get("waiting", []))
                wake = set()
                for item in plan.repairs:
                    if item.iid not in waiting or item.token == queued[item.iid]:
                        continue
                    scope = work.payload.get("guards", {}).get(str(item.iid))
                    changed = artwork_repair.evaluate(item, queued[item.iid], scope)
                    if changed.action == "replan" and changed.item and not changed.item.locg_only:
                        wake.add(item.iid)
                if extra or wake:
                    work.request = {"active": not work.payload.get("paused")}
                    work.payload = {
                        **work.payload,
                        "pending": [*pending, *extra],
                        "waiting": sorted(waiting - wake),
                        "guards": {
                            **work.payload.get("guards", {}),
                            **{str(iid): guards[str(iid)] for iid, _ in extra},
                        },
                        "locg_only": [
                            *(iid for iid in work.payload.get("locg_only", []) if iid not in wake),
                            *(iid for iid in locg_only if iid not in seen),
                        ],
                        "total": work.payload["total"] + len(extra),
                    }
                    await project_artwork(db, work)
                    self._wake.set()
                return True
            if work and work.payload.get("pending"):
                await stop_artwork(db, work, expired=True)
            if not work:
                work = Entry(
                    provider_name="artwork", cache_kind=_KIND, cache_key=str(plan.sid), request={}
                )
                db.add(work)
            work.request = {"active": True}
            work.payload = {
                "pending": [[item.iid, item.token] for item in plan.repairs],
                "manual_rebuild": plan.online is not None,
                "online": plan.online is not False,
                "include_skipped": plan.include_skipped,
                "guards": guards,
                "locg_only": locg_only,
                "total": len(plan.repairs),
                "saved": 0,
                "skipped": 0,
                "cancelled": False,
            }
            work.expires_at = now + timedelta(days=30)
            if not self._next_expiry or work.expires_at < self._next_expiry:
                self._next_expiry = work.expires_at
            work.fetched_at = now
            await project_artwork(db, work)
        self._wake.set()
        return True

    async def queue_added(self, sid: int) -> int:
        async with self.factory() as db:
            plan = await _plan(db, sid, self.locg is not None and locg_enabled())
        return len(plan.repairs) if await self.enqueue(plan, automatic=True) else 0

    async def queue_series_cover(self, sid: int) -> bool:
        """A routine series refresh/backfill must not schedule an entire catalog."""
        async with self.factory() as db:
            plan = await _plan(db, sid, self.locg is not None and locg_enabled(), iid=0)
        return await self.enqueue(plan, automatic=True)

    async def ensure(self, sid: int, iid: int) -> bool:
        """Share an existing fill or request just the visible missing row."""
        plan = None
        last = await self._checkpoint(sid)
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
            async with self.factory() as db:
                plan = await _plan(
                    db,
                    sid,
                    self.locg is not None and locg_enabled(),
                    iid=iid,
                    share_representative=True,
                )
        if plan and not await self.enqueue(plan):
            return False
        self.prioritize(sid, iid)
        try:
            async with asyncio.timeout(12):
                while True:
                    last = await self._checkpoint(sid)
                    if last and (
                        last.payload.get("paused") or iid in last.payload.get("waiting", [])
                    ):
                        return False
                    if not last or not any(r[0] == iid for r in last.payload["pending"]):
                        return bool(
                            last
                            and not last.payload["cancelled"]
                            and iid not in last.payload.get("failures", [])
                        )
                    await asyncio.sleep(0.35)
        except TimeoutError:
            return False

    async def cancel(self, sid: int) -> None:
        await self.control(sid, None, "cancel")

    async def control(
        self, sid: int, job_id: str | None, action: Literal["pause", "resume", "cancel"]
    ) -> str:
        async with self._changes, self.factory.begin() as db:
            work = await db.scalar(_work(sid).with_for_update())
            if (
                not work
                or not work.payload.get("pending")
                or (job_id is not None and work.payload.get("job_id") != job_id)
            ):
                if job_id is None and action == "cancel":
                    return "cancelled"
                raise ValueError("Artwork job changed. Reload the queue.")
            expired = work.expires_at <= datetime.now(UTC)
            if action == "cancel" or expired:
                await stop_artwork(db, work, expired=expired)
                status = "cancelled"
            else:
                paused = action == "pause"
                work.request = {**work.request, "active": not paused}
                work.payload = {**work.payload, "paused": paused}
                status = (
                    "paused"
                    if paused
                    else "running"
                    if work.payload.get("started") or work.request.get("waiting_only")
                    else "queued"
                )
                await project_artwork(db, work)
        self.wake()
        return status

    async def restore_jobs(self) -> None:
        """Adopt pending pre-upgrade checkpoints without replaying completed runs."""
        async with self._changes, self.factory.begin() as db:
            self._next_expiry = None
            now = datetime.now(UTC)
            rows = await db.scalars(
                select(Entry)
                .where(
                    Entry.provider_name == "artwork",
                    Entry.cache_kind == _KIND,
                    Entry.request["active"].as_boolean().is_(True)
                    | Entry.payload["paused"].as_boolean().is_(True),
                )
                .with_for_update()
            )
            for work in rows:
                if work.payload.get("pending"):
                    if work.expires_at <= now:
                        await stop_artwork(db, work, expired=True)
                        continue
                    if not self._next_expiry or work.expires_at < self._next_expiry:
                        self._next_expiry = work.expires_at
                    await project_artwork(db, work)

    async def _checkpoint(self, sid: int) -> Entry | None:
        # Do not expose a flushed cover update before its job projection commits.
        async with self._changes, self.factory() as db:
            return await db.scalar(_work(sid))

    async def status(self, sid: int) -> dict[str, Any] | None:
        work = await self._checkpoint(sid)
        if not work:
            return None
        return {
            **{key: value for key, value in work.payload.items() if key != "trace"},
            "pending": len(work.payload["pending"]),
            "waiting": len(work.payload.get("waiting", [])),
        }

    def wake(self) -> None:
        self._wake.set()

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
        delay = None
        restored = False
        while True:
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=delay)
            self._wake.clear()
            try:
                if not restored or (self._next_expiry and self._next_expiry <= datetime.now(UTC)):
                    await self.restore_jobs()
                    restored = True
                # Already parked items have tried their alternatives. A restart or
                # another series being added must not replay them during an access hold.
                gate = None
                if self.locg:
                    try:
                        usage = await ArtworkLedger(self.factory).diagnostics()
                        gate = usage.gate()
                    except CatalogPreviewError:
                        gate = ArtworkDeferredError("history")
                    if gate is None or gate.reason in {"access", "cooldown", "artwork_403"}:
                        await self._sync_parked_jobs(gate)
                wait = await self.drain(gate)
                delay = None
                if wait is not None:
                    if wait.until:
                        delay = max(0.25, (wait.until - datetime.now(UTC)).total_seconds())
                    elif wait.reason in {"proxy", "history"}:
                        # Recheck local configuration, not the network.
                        delay = 60.0
                if self._next_expiry:
                    expiry = max(0.25, (self._next_expiry - datetime.now(UTC)).total_seconds())
                    delay = min(expiry, delay) if delay is not None else expiry
            except Exception as exc:
                logger.warning("artwork_queue_interrupted", error=type(exc).__name__)
                delay = 30.0

    async def _sync_parked_jobs(self, gate: ArtworkDeferredError | None) -> None:
        """A confirmed hold can become a timed wait without dispatching a single cover."""
        reason = gate.reason if gate else None
        retry_at = gate.until.isoformat() if gate and gate.until else None
        async with self._changes, self.factory.begin() as db:
            rows = await db.scalars(
                select(Entry)
                .where(
                    Entry.provider_name == "artwork",
                    Entry.cache_kind == _KIND,
                    Entry.request["active"].as_boolean().is_(True),
                    Entry.request["waiting_only"].as_boolean().is_(True),
                    Entry.payload["wait_reason"]
                    .as_string()
                    .in_(("access", "cooldown", "artwork_403")),
                )
                .with_for_update()
            )
            for work in rows:
                data = work.payload
                if data.get("wait_reason") == reason and data.get("retry_at") == retry_at:
                    continue
                if not gate:
                    work.request = {"active": True}
                    data = {**data, "waiting": [], "started": False}
                work.payload = {**data, "wait_reason": reason, "retry_at": retry_at}
                await project_artwork(db, work)

    async def _next(
        self, *, paused: bool
    ) -> tuple[int, int, str, str, artwork_repair.Guard | None] | None:
        await self.foreground.checkpoint()
        async with self._changes, self.factory.begin() as db:
            stmt = select(Entry).where(
                Entry.provider_name == "artwork",
                Entry.cache_kind == _KIND,
                Entry.expires_at > datetime.now(UTC),
                Entry.request["active"].as_boolean().is_(True),
            )
            if paused:
                stmt = stmt.where(Entry.request["waiting_only"].as_boolean().is_not(True))
            job = None
            if self._priority:
                job = await db.scalar(stmt.where(Entry.cache_key == str(self._priority[0])))
            if not job:
                job = await db.scalar(stmt.order_by(Entry.fetched_at).limit(1))
            if not job:
                return None
            sid = int(job.cache_key)
            items = job.payload["pending"]
            if paused:
                waiting = set(job.payload.get("waiting", []))
                items = [entry for entry in items if entry[0] not in waiting]
            pair = items[0]
            if self._priority and self._priority[0] == sid:
                pair = next((entry for entry in items if entry[0] == self._priority[1]), pair)
                self._priority = None
            if not job.payload.get("started") or job.request.get("waiting_only"):
                job.payload = {**job.payload, "started": True}
                job.request = {"active": True}
                await project_artwork(db, job)
            scope = job.payload.get("guards", {}).get(str(pair[0]))
            return sid, int(pair[0]), str(pair[1]), str(job.payload["job_id"]), scope

    async def drain(self, wait: ArtworkDeferredError | None = None) -> ArtworkDeferredError | None:
        previous: tuple[int, Choice, bytes] | None = None
        data: bytes | None
        while work := await self._next(
            paused=wait is not None
            or (
                self.locg is None
                and self.portrait_fetch is None
                and self.creator_portrait_fetch is None
            )
        ):
            sid, iid, token, run, scope = work
            success = False
            deferred = False
            target = None
            locg = self.locg is not None and (scope is None or scope["locg"])
            try:
                async with self.factory() as db:
                    current = await _plan(
                        db,
                        sid,
                        locg,
                        iid=iid,
                        portraits=self.portrait_fetch is not None,
                        creators=self.creator_portrait_fetch is not None,
                    )
                item = next((i for i in current.items if i.iid == iid), None)
                if item and scope and scope.get("thumbnail"):
                    item = await asyncio.to_thread(_grid_item, item)
                decision = artwork_repair.evaluate(item, token, scope)
                if decision.action == "fetch":
                    item = decision.item
                    assert item
                    target = artwork_target.set((sid, item.issue_id or None))
                    if item.reason in {"Reconnect", "Rebuild thumbnail"}:
                        success = await self._save(sid, item, None, run, pending_token=token)
                    elif iid < PORTRAIT_BASE:
                        choice = item.sources[0]
                        if wait is not None and choice.provider == "locg":
                            raise ArtworkDeferredError(wait.reason, wait.until)
                        bind = self.factory.kw["bind"]
                        if iid < CREATOR_BASE:
                            guard = creator_artwork.lock(bind, item.stem)
                            fetch = self.creator_portrait_fetch
                        else:
                            guard = character_artwork.lock(bind, PORTRAIT_BASE - iid)
                            fetch = self.portrait_fetch
                        async with guard:
                            async with self.factory() as db:
                                latest = await _plan(
                                    db,
                                    sid,
                                    False,
                                    iid=iid,
                                    portraits=self.portrait_fetch is not None,
                                    creators=self.creator_portrait_fetch is not None,
                                )
                            if item in latest.repairs:
                                data = await portrait_cache.download(fetch, choice)
                                if data:
                                    success = await self._save(sid, item, data, run)
                    elif iid < 0:
                        async with self.factory() as db:
                            variant = await variant_artwork.download(
                                db, self.locg if wait is None else None, item.sources
                            )
                        if variant:
                            success = await self._save(
                                sid, item, variant[0], run, source=variant[1]
                            )
                        elif wait is not None and any(s.provider == "locg" for s in item.sources):
                            raise ArtworkDeferredError(wait.reason, wait.until)
                    else:
                        blocked = None
                        for choice in item.sources:
                            if choice.provider == "locg" and (wait or not locg_enabled()):
                                blocked = wait or ArtworkDeferredError("disabled")
                                continue
                            if previous and previous[:2] == (sid, choice):
                                data = previous[2]
                            else:
                                try:
                                    data = await cover_sources.fetch(
                                        self.factory, self.locg, choice, iid
                                    )
                                except ArtworkDeferredError as exc:
                                    blocked = wait = ArtworkDeferredError(exc.reason, exc.until)
                                    continue
                            if data is not None:
                                success = await self._save(
                                    sid, item, data, run, source=choice.provider
                                )
                                if success:
                                    previous = (sid, choice, data)
                                break
                        else:
                            if blocked:
                                raise blocked
                    decision = (
                        artwork_repair.Decision("saved", "")
                        if success
                        else artwork_repair.Decision(
                            "skipped", "No source supplied usable artwork."
                        )
                    )
            except cover_sources.ComicChangedError:
                previous = None
                decision = artwork_repair.Decision(
                    "skipped",
                    "The comic changed or its checksum did not match. "
                    "Run Integrity Check before rebuilding.",
                )
            except artwork_repair.ChangedDuringFetchError as changed:
                previous = None
                decision = changed.decision
            except ArtworkDeferredError as exc:
                wait = ArtworkDeferredError(exc.reason, exc.until)
                deferred = True
            except Exception as exc:
                decision = artwork_repair.Decision(
                    "skipped", "Could not verify or save the artwork. Preview again."
                )
                logger.warning(
                    "artwork_item_skipped",
                    series_id=sid,
                    issue_id=iid,
                    job_id=run,
                    error=type(exc).__name__,
                )
            finally:
                if target is not None:
                    artwork_target.reset(target)
            async with self._changes, self.factory.begin() as db:
                job = await db.scalar(_work(sid).with_for_update())
                if (
                    not job
                    or job.payload.get("job_id") != run
                    or job.expires_at <= datetime.now(UTC)
                    or [iid, token] not in job.payload["pending"]
                ):
                    continue
                if deferred and wait:
                    waiting = set(job.payload.get("waiting", []))
                    # A shared pause applies to the rest of this provider's covers.
                    # Keep mixed-source rows runnable to try their other choices.
                    waiting.update(job.payload.get("locg_only", []))
                    waiting.add(iid)
                    held = [row[0] for row in job.payload["pending"] if row[0] in waiting]
                    job.payload = {
                        **job.payload,
                        "waiting": held,
                        "wait_reason": wait.reason,
                        "retry_at": wait.until.isoformat() if wait.until else None,
                    }
                    job.request = {
                        "active": not job.payload.get("paused"),
                        "waiting_only": len(held) == len(job.payload["pending"]),
                    }
                    await project_artwork(db, job)
                    continue
                artwork_repair.checkpoint(db, job, iid, decision)
                await project_artwork(db, job)
            await asyncio.sleep(0.2)
        return wait

    async def _prepare_install(self, sid: int, item: Item, data: bytes, run: str) -> None:
        # Commit the intended bytes before the filesystem and database can diverge.
        proof = await asyncio.to_thread(cover_files.image_proof, item.path, data)
        async with self._changes, self.factory.begin() as db:
            job = await db.scalar(_work(sid).with_for_update())
            if (
                not job
                or job.payload.get("job_id") != run
                or [item.iid, item.token] not in job.payload["pending"]
            ):
                return
            guards = dict(job.payload.get("guards", {}))
            key = str(item.iid)
            if key in guards:
                guards[key] = {
                    **guards[key],
                    "publication": artwork_repair.publication(item, proof),
                }
                job.payload = {**job.payload, "guards": guards}

    async def _save(
        self,
        sid: int,
        item: Item,
        data: bytes | None,
        run: str,
        *,
        source: str | None = None,
        pending_token: str | None = None,
    ) -> bool:
        if data is not None and item.iid >= 0 and item.reason == "Missing" and not item.identity[4]:
            await self._prepare_install(sid, item, data, run)
        async with self._changes, self.factory.begin() as db:
            job = await db.scalar(_work(sid).with_for_update())
            if (
                not job
                or job.payload.get("job_id") != run
                or job.expires_at <= datetime.now(UTC)
                or [item.iid, pending_token or item.token] not in job.payload["pending"]
            ):
                return False
            scope = job.payload.get("guards", {}).get(str(item.iid))
            current = await _plan(
                db,
                sid,
                self.locg is not None
                and (scope["locg"] if scope else any(s.provider == "locg" for s in item.sources)),
                iid=item.iid,
                writing=True,
                portraits=self.portrait_fetch is not None,
                creators=self.creator_portrait_fetch is not None,
            )
            latest = next((i for i in current.items if i.iid == item.iid), None)
            if latest and scope and scope.get("thumbnail"):
                latest = await asyncio.to_thread(_grid_item, latest)
            decision = artwork_repair.evaluate(latest, item.token, scope)
            if decision.action != "fetch":
                raise artwork_repair.ChangedDuringFetchError(decision)
            if not decision.item or not decision.item.bindings.issuperset(item.bindings):
                raise artwork_repair.ChangedDuringFetchError(
                    artwork_repair.Decision("skipped", "A provider link changed. Preview again.")
                )
            if item.thumbnail is not None:
                await asyncio.to_thread(
                    cover_files.rebuild_grid,
                    item.path,
                    item.stamp,
                    item.thumbnail,
                    portrait=item.iid < PORTRAIT_BASE,
                )
                return True
            if data is not None:
                await asyncio.to_thread(
                    cover_files.install,
                    item.path,
                    data,
                    item.stamp,
                    portrait=item.iid < PORTRAIT_BASE,
                    source=source,
                )
            if item.iid < 0:
                return True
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
