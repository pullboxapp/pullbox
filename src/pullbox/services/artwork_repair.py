"""Decide if changed artwork work can continue within the original repair scope."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict

from pullbox.services.artwork_jobs import record_repair

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.provider_cache import MetadataProviderCacheEntry
    from pullbox.services.library_artwork import Item

MAX_REPLANS = 3


class Guard(TypedDict):
    target: str
    file: str
    bindings: list[str]
    approved: list[str] | None
    providers: str
    locg: bool
    attempts: int
    include_skipped: NotRequired[bool]
    comic: NotRequired[str | None]
    thumbnail: NotRequired[bool]
    publication: NotRequired[str]


@dataclass(frozen=True)
class Decision:
    action: Literal["fetch", "replan", "skipped", "satisfied", "saved"]
    message: str
    item: Item | None = None


class ChangedDuringFetchError(Exception):
    def __init__(self, decision: Decision) -> None:
        self.decision = decision
        super().__init__(decision.message)


def _digest(value: object) -> str:
    return hashlib.sha256(repr(value).encode()).hexdigest()


def _target(item: Item) -> str:
    # A primary cover's managed path and source URL are not the owner.
    owner = item.identity[:4] if item.iid >= 0 else item.identity
    return _digest((item.iid, item.variant_issue_id, item.folder, item.stem, item.label, owner))


def _file(item: Item) -> str:
    path = item.identity[4] if item.iid >= 0 else None
    if item.thumbnail is not None:
        return _digest((item.reason, item.stamp, path, item.thumbnail))
    return _digest((item.reason, item.stamp, path))


def publication(item: Item, proof: str) -> str:
    return _digest((item.identity, sorted(item.bindings), item.local_source, proof))


def _providers(item: Item) -> str:
    return ", ".join(dict.fromkeys(s.label for s in item.sources)) or "Local file"


def guard(item: Item, *, automatic: bool, locg: bool, include_skipped: bool = True) -> Guard:
    return {
        "target": _target(item),
        "file": _file(item),
        "bindings": sorted(item.bindings),
        "approved": None if automatic else [_digest(source) for source in item.sources],
        "providers": _providers(item),
        "locg": locg,
        "attempts": 0,
        "include_skipped": include_skipped,
        "thumbnail": item.thumbnail is not None,
        "comic": next((_digest(s) for s in item.sources if s.provider == "comic"), None),
    }


def evaluate(item: Item | None, token: str, scope: Guard | None) -> Decision:
    if not item:
        return Decision("skipped", "The artwork target is no longer available. Preview again.")
    if scope is None:
        # Old checkpoints have no independent ownership proof. Retain their exact
        # token check, including the original restriction on enabling LOCG later.
        if item.token != token:
            item = replace(item, sources=tuple(s for s in item.sources if s.provider != "locg"))
        if item.token != token or not item.eligible:
            return Decision("skipped", "The legacy repair plan changed. Preview again.")
        return Decision("fetch", "", item)

    if item.skipped and not scope.get("include_skipped", True):
        return Decision("skipped", "The issue is now skipped and outside this rebuild.")
    if _target(item) != scope["target"]:
        return Decision("skipped", "The identity or destination changed. Preview again.")
    if not item.bindings.issuperset(scope["bindings"]):
        return Decision("skipped", "A verified provider link changed. Preview again.")
    if item.reason == "Ready":
        return Decision("satisfied", "The managed cover is already current.")
    if item.reason == "Reconnect" and scope.get("publication"):
        # Only the managed output recorded by this still-pending job is eligible.
        if publication(item, item.stamp.rpartition(":")[2]) == scope["publication"]:
            return Decision("fetch", "Resume the verified cover write.", item)
        return Decision("skipped", "The interrupted cover write changed. Preview again.")
    if item.reason in {"Protected", "Local cover"} or _file(item) != scope["file"]:
        return Decision("skipped", "The file changed or is protected. Preview again.")
    if scope.get("comic") and not any(
        s.provider == "comic" and _digest(s) == scope["comic"] for s in item.sources
    ):
        return Decision(
            "skipped", "The registered comic changed. Check the file and preview again."
        )

    approved = scope["approved"]
    sources = tuple(
        s
        for s in item.sources
        if (scope["locg"] or s.provider != "locg")
        and (scope.get("include_skipped", True) or not s.from_skipped)
        and (approved is None or _digest(s) in approved)
    )
    item = replace(item, sources=sources)
    if not item.eligible:
        return Decision(
            "skipped", "No eligible artwork source remains. Check availability and preview again."
        )
    if item.token == token:
        return Decision("fetch", "", item)
    if scope["attempts"] >= MAX_REPLANS:
        return Decision(
            "skipped", "Artwork replan limit reached. Preview again when sources are stable."
        )
    before, after = scope["providers"], _providers(item)
    reason = (
        f"Artwork sources changed from {before} to {after}."
        if before != after
        else f"Artwork source details changed for {after}."
    )
    return Decision("replan", reason, item)


def checkpoint(
    db: AsyncSession, job: MetadataProviderCacheEntry, iid: int, decision: Decision
) -> None:
    """Update the locked checkpoint without replacing the run or counting a replan as work."""
    state = job.payload
    guards = dict(state.get("guards", {}))
    scope: Guard | None = guards.pop(str(iid), None)
    attempts = scope["attempts"] if scope else 0
    waiting = set(state.get("waiting", []))
    waiting.discard(iid)
    locg_only = set(state.get("locg_only", []))
    locg_only.discard(iid)
    action, message = decision.action, decision.message
    if action == "replan":
        item = decision.item
        assert item and scope
        attempts += 1
        guards[str(iid)] = {
            **scope,
            "attempts": attempts,
            "bindings": sorted(item.bindings),
            "providers": _providers(item),
        }
        pending = [[iid, item.token] if row[0] == iid else row for row in state["pending"]]
        if item.locg_only:
            locg_only.add(iid)
        message = f"{message} Replan {attempts} of {MAX_REPLANS}."
    else:
        assert action != "fetch"
        pending = [row for row in state["pending"] if row[0] != iid]
        state = {**state, action: state.get(action, 0) + 1}
        if action == "skipped":
            state["failures"] = [*state.get("failures", []), iid]
            state["skip_reasons"] = {**state.get("skip_reasons", {}), str(iid): message}
    if action != "saved":
        record_repair(
            db,
            state["job_id"],
            int(job.cache_key),
            iid,
            action,
            message,
            attempts,
            trace=state.get("trace", {}),
        )
    job.payload = {
        **state,
        "pending": pending,
        "guards": guards,
        "locg_only": sorted(locg_only),
        "waiting": sorted(waiting),
    }
    job.request = {
        "active": bool(pending) and not state.get("paused"),
        "waiting_only": len(waiting) == len(pending),
    }
