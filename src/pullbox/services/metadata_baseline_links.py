"""Bring saved metadata up to date with verified link additions, never replacements."""

from __future__ import annotations

import json
from collections import defaultdict
from itertools import batched
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import event, func, orm, select
from sqlalchemy.ext.asyncio import AsyncSession, async_session
from sqlalchemy.util.concurrency import await_only

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.models import Base
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.metadata_baselines import (
    MetadataBaselineConflictError,
    MetadataBaselineWrite,
    save_metadata_baselines,
    verified_baseline_identities,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import async_sessionmaker

    from pullbox.core.metadata_identity import ExternalIdentityRef

logger = structlog.get_logger(__name__)
_BATCH = 100
_PENDING = "pullbox.baseline_links"
type Targets = set[tuple[Kind, int]]
type Pending = dict[orm.SessionTransaction, Targets]


def _extend(kind: Kind, raw: str, verified: set[ExternalIdentityRef]) -> MetadataSnapshot | None:
    try:
        saved = MetadataSnapshot.model_validate_json(raw)
        known = set(saved.identities)
        if saved.entity_kind != kind or len(known) != len(saved.identities) or not known < verified:
            return None
        additions = verified - known
        # Keep unrelated observations. Validation rejects a different observed ID
        # in the same namespace rather than silently promoting a disputed link.
        return MetadataSnapshot.model_validate(
            {
                **saved.model_dump(),
                "identities": (
                    *saved.identities,
                    *sorted(additions, key=lambda ref: ref.namespace),
                ),
                "observed_identities": tuple(
                    ref for ref in saved.observed_identities if ref not in additions
                ),
            }
        )
    except ValueError:
        return None


async def _align(db: AsyncSession, kind: Kind, ids: tuple[int, ...], *, startup: bool) -> int:
    table = Base.metadata.tables[f"{kind.value}_metadata_baselines"]
    key = table.c[f"{kind.value}_id"]
    rows = (
        await db.execute(select(key, table.c.revision, table.c.snapshot_json).where(key.in_(ids)))
    ).all()
    if not rows:
        return 0
    verified = await verified_baseline_identities(db, kind, ids)
    writes = [
        MetadataBaselineWrite(local_id, updated, revision)
        for local_id, revision, raw in rows
        if (updated := _extend(kind, raw, verified[local_id])) is not None
    ]
    if writes:
        # The canonical writer locks targets and rechecks both revision and exact ID set.
        await save_metadata_baselines(db, writes, workflow="reconcile" if startup else "link")
    return len(writes)


def queue_link_check(db: AsyncSession, kind: Kind, ids: Iterable[int]) -> None:
    """Wait for any full metadata write in this transaction to use its original revision."""
    targets = {(kind, local_id) for local_id in ids}
    if not targets:
        return
    session = db.sync_session
    tx = session.get_nested_transaction() or session.get_transaction()
    if tx is None:
        raise RuntimeError("A confirmed provider link needs a transaction")
    pending: Pending = session.info.setdefault(_PENDING, {})
    pending.setdefault(tx, set()).update(targets)


@event.listens_for(AsyncSession.sync_session_class, "after_commit")
def _promote(session: orm.Session) -> None:
    pending: Pending | None = session.info.get(_PENDING)
    if pending and (tx := session.get_nested_transaction()) and tx.parent and tx in pending:
        pending.setdefault(tx.parent, set()).update(pending.pop(tx))


@event.listens_for(AsyncSession.sync_session_class, "after_transaction_end")
def _discard(session: orm.Session, tx: orm.SessionTransaction) -> None:
    pending: Pending | None = session.info.get(_PENDING)
    if pending:
        pending.pop(tx, None)
        if not pending:
            session.info.pop(_PENDING, None)


@event.listens_for(AsyncSession.sync_session_class, "before_commit")
def _finish_links(session: orm.Session) -> None:
    pending: Pending | None = session.info.get(_PENDING)
    if not pending or session.in_nested_transaction():
        return
    tx = session.get_transaction()
    db = async_session(session)
    if tx is None or db is None:
        raise RuntimeError("Missing provider link transaction")
    session.flush()
    targets: dict[Kind, list[int]] = defaultdict(list)
    for kind, local_id in pending.get(tx, ()):
        targets[kind].append(local_id)
    for kind in (Kind.STORY_ARC, Kind.SERIES, Kind.ISSUE):
        for batch in batched(sorted(targets[kind]), _BATCH):
            await_only(_align(db, kind, batch, startup=False))


async def backfill(factory: async_sessionmaker[AsyncSession]) -> int:
    """Find historical gaps in bounded pages, with no provider or file work."""
    total = 0
    for kind in Kind:
        table = Base.metadata.tables[f"{kind.value}_metadata_baselines"]
        claims = Base.metadata.tables[f"{kind.value}_external_identities"]
        name = f"{kind.value}_id"
        key = table.c[name]
        count = (
            select(func.count())
            .select_from(claims)
            .where(claims.c[name] == key, claims.c.verification_state == State.VERIFIED)
        )
        if kind == Kind.STORY_ARC:
            count = count.where(
                claims.c.namespace == "story_arc", claims.c.source.in_(list(IdentityNamespace))
            )
        query = (
            select(key, table.c.snapshot_json, count.scalar_subquery()).order_by(key).limit(_BATCH)
        )
        after = 0
        while True:
            async with factory() as db:
                rows = (await db.execute(query.where(key > after))).all()
            if not rows:
                break
            after = rows[-1][0]
            ids = []
            for local_id, raw, available in rows:
                try:
                    if available and len(json.loads(raw)["identities"]) < available:
                        ids.append(local_id)
                except (ValueError, TypeError, KeyError):
                    continue
            if ids:
                try:
                    async with factory.begin() as db:
                        changed = await _align(db, kind, tuple(ids), startup=True)
                except MetadataBaselineConflictError:
                    logger.warning("metadata_baseline_link_recheck_required", kind=kind.value)
                else:
                    total += changed
    if total:
        logger.info("metadata_baseline_links_reconciled", updated=total)
    return total
