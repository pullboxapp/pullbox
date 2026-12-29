"""Operation context and post-commit mirrors for database-backed events."""

from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

import structlog
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.log_sanitizer import sanitize_log_mapping

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from sqlalchemy import orm

logger = structlog.get_logger(__name__)
_TRACE_KEYS = (
    "operation_id",
    "parent_operation_id",
    "correlation_id",
    "request_id",
    "trigger_request_id",
    "run_id",
    "task_id",
    "trigger_type",
)
_PENDING = "pullbox.pending_logs"
_MAX_MIRRORS = 2000
Outcome = Literal[
    "started",
    "staged",
    "queued",
    "waiting",
    "committed",
    "completed",
    "partial",
    "failed",
    "cancelling",
    "cancelled",
    "pausing",
    "paused",
    "rolled_back",
]


def trace_fields(
    operation_id: str | None = None, *, source: Mapping[str, object] | None = None
) -> dict[str, str]:
    """Retain the originating correlation ID even when a worker starts a child operation."""
    if source is None:
        source = structlog.contextvars.get_contextvars()
    fields = {
        key: value
        for key in _TRACE_KEYS
        if isinstance(value := source.get(key), str)
        and 0 < len(value) <= 160
        and all(c.isalnum() or c in "-_:." for c in value)
    }
    parent = fields.get("operation_id") or fields.get("run_id") or fields.get("request_id")
    current = operation_id or parent or uuid4().hex
    if parent and current != parent:
        fields["parent_operation_id"] = parent
    fields["operation_id"] = current
    fields.setdefault(
        "correlation_id",
        fields.get("trigger_request_id") or fields.get("request_id") or parent or current,
    )
    return fields


@contextmanager
def job_scope(job_id: str, trace: Mapping[str, object]) -> Iterator[None]:
    """Never inherit the request which happened to drain a different job's queue."""
    ctx = structlog.contextvars
    outer = ctx.get_contextvars()
    ctx.clear_contextvars()
    try:
        ctx.bind_contextvars(**trace_fields(job_id, source=trace), job_id=job_id)
        yield
    finally:
        ctx.clear_contextvars()
        ctx.bind_contextvars(**outer)


@dataclass(slots=True)
class _Batch:
    trace: dict[str, str]
    mirrors: list[Callable[[], None]]
    omitted: int = 0


def mirror_after_commit(
    session: AsyncSession, trace: dict[str, str], emit: Callable[[], None]
) -> None:
    """Queue immutable, sanitized evidence only. Never open or commit a transaction."""
    sync = getattr(session, "sync_session", None)
    if not isinstance(sync, AsyncSession.sync_session_class):
        return
    tx = sync.get_nested_transaction() or sync.get_transaction()
    if tx is None:
        return
    pending: dict[orm.SessionTransaction, _Batch] = sync.info.setdefault(_PENDING, {})
    batch = pending.setdefault(tx, _Batch(trace, []))
    if len(batch.mirrors) < _MAX_MIRRORS:
        batch.mirrors.append(emit)
    else:
        batch.omitted += 1


def _take(session: orm.Session, tx: orm.SessionTransaction | None) -> _Batch | None:
    pending: dict[orm.SessionTransaction, _Batch] | None = session.info.get(_PENDING)
    if not pending or tx is None:
        return None
    batch = pending.pop(tx, None)
    if not pending:
        session.info.pop(_PENDING, None)
    return batch


@event.listens_for(AsyncSession.sync_session_class, "after_commit")
def _confirmed(session: orm.Session) -> None:
    tx = session.get_nested_transaction() or session.get_transaction()
    batch = _take(session, tx)
    if not batch or tx is None:
        return
    # Releasing a savepoint is not durable. Promote only to its immediate parent.
    if tx.nested and tx.parent is not None:
        pending: dict[orm.SessionTransaction, _Batch] = session.info.setdefault(_PENDING, {})
        parent = pending.setdefault(tx.parent, _Batch(batch.trace, []))
        available = _MAX_MIRRORS - len(parent.mirrors)
        parent.mirrors.extend(batch.mirrors[:available])
        parent.omitted += batch.omitted + max(0, len(batch.mirrors) - available)
        return
    errors = 0
    for emit in batch.mirrors:
        try:
            emit()
        except Exception:
            # The commit already succeeded. A broken sink must not trigger a retry.
            errors += 1
    if errors or batch.omitted:
        with suppress(Exception):
            logger.warning(
                "log_mirror_incomplete",
                **batch.trace,
                database_result="committed",
                failed=errors,
                omitted=batch.omitted,
            )


@event.listens_for(AsyncSession.sync_session_class, "after_transaction_end")
def _discarded(session: orm.Session, tx: orm.SessionTransaction) -> None:
    # Includes explicit rollback, failed flush and close without commit.
    batch = _take(session, tx)
    if batch:
        with suppress(Exception):
            logger.info(
                "operation_rolled_back",
                **batch.trace,
                database_result="rolled_back",
                outcome="rolled_back",
                savepoint=tx.nested,
                discarded_events=len(batch.mirrors) + batch.omitted,
            )


def committed_event(
    session: AsyncSession,
    sink: Any,
    name: str,
    *,
    outcome: Outcome = "committed",
    level: Literal["info", "warning", "error"] = "info",
    **fields: Any,
) -> None:
    """Report the business outcome separately from successful database persistence."""
    trace = trace_fields(fields.get("operation_id") or fields.get("job_id"))
    payload = {
        **sanitize_log_mapping(fields),
        **trace,
        "database_result": "committed",
        "outcome": outcome,
    }
    mirror_after_commit(session, trace, lambda: getattr(sink, level)(name, **payload))
