"""Bind ordinary managed deletions to the caller's real transaction outcome."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.util.concurrency import await_only

from pullbox.core.exceptions import ValidationError
from pullbox.models.library import LibraryFile
from pullbox.models.library_removal import LibraryRemoval
from pullbox.services.library_mutation_coordination import finish_short_mutation
from pullbox.services.library_removal import (
    RemovalPlan,
    _locked_removal,
    decode_removal,
    record_removal,
    recover_uncommitted_removal,
    restore_payload,
)
from pullbox.services.library_removal_cleanup import complete_removal
from pullbox.services.library_removal_workspaces import prune_workspaces

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from uuid import UUID

    from sqlalchemy import orm

logger = structlog.get_logger(__name__)
_PENDING = "pullbox.library_deletions"


@dataclass
class Pending:
    engine: AsyncEngine
    plans: list[RemovalPlan] = field(default_factory=list)
    rejected: set[UUID] = field(default_factory=set)
    committed: bool = False
    unfinished: int = 0
    file_ids: set[int] = field(default_factory=set)
    callbacks: list[Callable[[AsyncSession], Awaitable[None]]] = field(default_factory=list)


def ephemeral(engine: AsyncEngine) -> bool:
    return engine.dialect.name == "sqlite" and engine.url.database in (None, "", ":memory:")


def pending_deletion(session: AsyncSession) -> Pending:
    engine = session.bind
    if not isinstance(engine, AsyncEngine) or session.in_nested_transaction():
        raise ValidationError("Start deletion in a separate library transaction.")
    pending: Pending = session.info.setdefault(_PENDING, Pending(engine))
    return pending


async def reserve(session: AsyncSession, plans: list[RemovalPlan]) -> None:
    """Commit only recovery evidence. Never commit the request's pending edits."""
    if not plans:
        return
    pending = pending_deletion(session)
    engine = pending.engine
    pending.plans.extend(plans)
    if ephemeral(engine):
        # In-memory SQLite has one connection and no restart boundary. A second
        # session there would inadvertently commit the caller's changes.
        for plan in plans:
            await record_removal(session, plan)
        return
    async with AsyncSession(engine) as journal, journal.begin():
        for plan in plans:
            await record_removal(journal, plan)


async def finish_detached(db: AsyncSession, plan: RemovalPlan) -> None:
    """Only ordinary deletions own automatic disposition; arc jobs keep their own policy."""
    if not plan.library_digest:
        return
    await complete_removal(db, plan.operation_id)
    logger.info(
        "library_deletion_completed",
        operation_id=str(plan.operation_id),
        disposition=plan.disposition,
        path=str(plan.source),
    )


async def resume_detached(db: AsyncSession) -> None:
    last_id = 0
    while True:
        rows = (
            await db.execute(
                select(LibraryRemoval.id, LibraryRemoval.operation_id, LibraryRemoval.plan_json)
                .where(
                    LibraryRemoval.active.is_(True),
                    LibraryRemoval.state == "detached",
                    LibraryRemoval.id > last_id,
                )
                .order_by(LibraryRemoval.id)
                .limit(8)
            )
        ).all()
        await db.commit()
        if not rows:
            return
        for row_id, operation_id, encoded in rows:
            last_id = row_id
            try:
                await finish_detached(db, decode_removal(encoded, operation_id=operation_id))
            except Exception:
                await db.rollback()
                logger.warning(
                    "library_deletion_deferred", operation_id=operation_id, exc_info=True
                )


async def _discard_rejected_preview(db: AsyncSession, plan: RemovalPlan) -> None:
    """Only the reserving request can prove no rename was attempted."""
    async with db.begin():
        row = await _locked_removal(db, plan.operation_id)
        if row is not None and (
            not row.active or row.state != "intended" or row.plan_json != plan.model_dump_json()
        ):
            raise ValidationError("Deletion reservation changed. Review it before retrying.")
        # This checks both private directories by identity and refuses any payload.
        await asyncio.to_thread(prune_workspaces, plan)
        if row is not None:
            row.active, row.state, row.workspace_cleaned = False, "abandoned", True


async def _settle(pending: Pending) -> None:
    async with AsyncSession(pending.engine) as db:
        for plan in reversed(pending.plans):
            try:
                if plan.operation_id in pending.rejected:
                    await _discard_rejected_preview(db, plan)
                    continue
                state = await recover_uncommitted_removal(db, plan.operation_id)
                if state == "detached":
                    await finish_detached(db, plan)
                elif state == "missing":
                    # Either reservation failed before staging or the in-memory
                    # transaction rolled back along with its journal.
                    if ephemeral(pending.engine) and not await asyncio.to_thread(
                        restore_payload, plan
                    ):
                        raise ValidationError("Original location is occupied; kept staged file.")
                    await asyncio.to_thread(prune_workspaces, plan)
                elif state == "review":
                    logger.warning(
                        "library_deletion_review",
                        path=str(plan.source),
                        operation_id=str(plan.operation_id),
                        stage=str(plan.stage),
                    )
            except Exception:
                await db.rollback()
                logger.warning(
                    "library_deletion_deferred",
                    path=str(plan.source),
                    operation_id=str(plan.operation_id),
                    exc_info=True,
                )
        if pending.committed:
            for callback in pending.callbacks:
                try:
                    await callback(db)
                except Exception:
                    logger.warning("series_deletion_followup_failed", exc_info=True)
                finally:
                    await db.rollback()


def _finish(pending: Pending) -> None:
    # SQLAlchemy dispatches ORM events inside the async session's greenlet.
    # Await here rather than leaving work on a task that can outlive the request.
    await_only(finish_short_mutation(asyncio.create_task(_settle(pending))))


@event.listens_for(AsyncSession.sync_session_class, "before_commit")
def require_detachment(session: orm.Session) -> None:
    """Even a caller that catches a staging exception cannot commit half a deletion."""
    pending: Pending | None = session.info.get(_PENDING)
    if not pending or session.in_nested_transaction():
        return
    if pending.unfinished:
        raise ValidationError("Deletion is incomplete. Roll back the request and try again.")
    if pending.file_ids:
        session.flush()
        if session.scalar(
            select(LibraryFile.id).where(LibraryFile.id.in_(pending.file_ids)).limit(1)
        ):
            raise ValidationError("Deletion is incomplete. A managed file is still registered.")


@event.listens_for(AsyncSession.sync_session_class, "after_commit")
def confirm_deletion(session: orm.Session) -> None:
    if not session.in_nested_transaction() and (pending := session.info.get(_PENDING)):
        pending.committed = True


@event.listens_for(AsyncSession.sync_session_class, "after_transaction_end")
def settle_deletions(session: orm.Session, transaction: orm.SessionTransaction) -> None:
    if transaction.parent is None and (pending := session.info.pop(_PENDING, None)):
        _finish(pending)
