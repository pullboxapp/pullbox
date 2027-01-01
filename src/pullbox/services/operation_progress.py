"""Shared revisioned progress projection for background operations."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from pullbox.models.operation_progress import (
    OperationProgress,
    OperationProgressState,
    OperationProgressTone,
    OperationProgressType,
    OperationProgressVisibility,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True, slots=True)
class OperationProgressMeasure:
    """One determinate or indeterminate progress measurement."""

    current: int | None = None
    total: int | None = None
    percent: float | None = None
    unit: str | None = None


@dataclass(frozen=True, slots=True)
class OperationItemProgress:
    """Current item nested beneath an operation's overall progress."""

    key: str
    label: str
    phase: str
    message: str = ""
    measure: OperationProgressMeasure = field(default_factory=OperationProgressMeasure)


@dataclass(frozen=True, slots=True)
class OperationProgressUpdate:
    """Complete latest-state update for one operation projection row."""

    operation_type: OperationProgressType
    operation_key: str
    revision: int | None
    state: OperationProgressState
    phase: str
    title: str
    message: str = ""
    source_label: str | None = None
    detail_url: str | None = None
    group_key: str | None = None
    visibility: OperationProgressVisibility = OperationProgressVisibility.PROMINENT
    tone: OperationProgressTone = OperationProgressTone.INFO
    attention_required: bool = False
    overall: OperationProgressMeasure = field(default_factory=OperationProgressMeasure)
    item: OperationItemProgress | None = None
    rate: float | None = None
    rate_unit: str | None = None
    eta_seconds: int | None = None
    detail_snapshot: dict[str, object] = field(default_factory=dict)
    started_at: datetime | None = None
    event_at: datetime | None = None
    work_clock: Literal["track", "recover"] | None = None


def work_elapsed_ms(op: OperationProgress, now: datetime | None = None) -> int | None:
    """Read checkpointed active time; only a live running interval advances the clock."""
    elapsed = op.detail_snapshot.get("elapsed_ms")
    if type(elapsed) is not int or elapsed < 0:
        return None
    if now is not None and op.state == OperationProgressState.RUNNING:
        elapsed += max(0, round((now - op.last_event_at).total_seconds() * 1000))
    return elapsed


def _with_work_clock(
    update: OperationProgressUpdate, previous: OperationProgress | None, now: datetime
) -> OperationProgressUpdate:
    # After an interruption, the last checkpoint is the last known active instant.
    until = None if update.work_clock == "recover" else now
    elapsed = (work_elapsed_ms(previous, until) or 0) if previous else 0
    done, total = update.overall.current or 0, update.overall.total or 0
    eta = None
    if (
        update.state == OperationProgressState.RUNNING
        and update.phase == "running"
        and elapsed >= 2000
        and 0 < done < total
    ):
        estimate = round(elapsed * (total - done) / (1000 * done))
        eta = min(2**31 - 1, max(1, estimate))
    return replace(
        update, detail_snapshot={**update.detail_snapshot, "elapsed_ms": elapsed}, eta_seconds=eta
    )


@dataclass(frozen=True, slots=True)
class OperationProgressPublishResult:
    """Result of applying one revisioned projection update."""

    operation: OperationProgress
    accepted: bool


@dataclass(frozen=True, slots=True)
class _NormalizedMeasure:
    current: int | None
    total: int | None
    percent: float | None
    unit: str | None
    indeterminate: bool


def _clamp_percent(value: float) -> float:
    return round(min(max(float(value), 0.0), 100.0), 1)


def _normalize_measure(measure: OperationProgressMeasure) -> _NormalizedMeasure:
    current = max(int(measure.current), 0) if measure.current is not None else None
    total = max(int(measure.total), 0) if measure.total is not None else None
    if total == 0:
        total = None

    percent = measure.percent
    if percent is None and current is not None and total is not None:
        percent = (min(current, total) / total) * 100
    normalized_percent = _clamp_percent(percent) if percent is not None else None
    return _NormalizedMeasure(
        current=current,
        total=total,
        percent=normalized_percent,
        unit=measure.unit,
        indeterminate=normalized_percent is None,
    )


def _operation_progress_insert(session: AsyncSession) -> Any:
    dialect_name = session.get_bind().dialect.name
    if dialect_name == "sqlite":
        return sqlite_insert(OperationProgress)
    if dialect_name == "postgresql":
        return postgresql_insert(OperationProgress)
    raise RuntimeError(f"Unsupported operation-progress database dialect: {dialect_name}")


async def publish_operation_progress(
    session: AsyncSession,
    update: OperationProgressUpdate,
) -> OperationProgressPublishResult:
    """Apply one newest-wins update to the durable progress projection."""
    identity_statement = (
        select(OperationProgress)
        .where(
            OperationProgress.operation_type == update.operation_type,
            OperationProgress.operation_key == update.operation_key,
        )
        .with_for_update()
    )
    existing = (await session.execute(identity_statement)).scalar_one_or_none()
    now = update.event_at or datetime.now(UTC)
    created = False
    if existing is None:
        insert_statement = (
            _operation_progress_insert(session)
            .values(
                operation_type=update.operation_type,
                operation_key=update.operation_key,
                state=update.state,
                phase=update.phase,
                title=update.title,
                revision=0,
                last_event_at=now,
            )
            .on_conflict_do_nothing(
                index_elements=[
                    OperationProgress.operation_type,
                    OperationProgress.operation_key,
                ]
            )
            .returning(OperationProgress.id)
        )
        created = (await session.execute(insert_statement)).scalar_one_or_none() is not None
        existing = (await session.execute(identity_statement)).scalar_one_or_none()
        if existing is None:  # pragma: no cover - conflict implies a canonical row
            raise RuntimeError("Operation progress insert returned no canonical row.")
    if not created and update.event_at is not None and update.event_at < existing.last_event_at:
        return OperationProgressPublishResult(operation=existing, accepted=False)
    revision = update.revision
    if revision is None:
        revision = existing.revision + 1
    if revision < 0:
        raise ValueError("Operation progress revision cannot be negative.")
    if not created and revision <= existing.revision:
        return OperationProgressPublishResult(operation=existing, accepted=False)

    previous_attention_required = existing.attention_required if not created else False
    previous_state = existing.state if not created else None
    previous_phase = existing.phase if not created else None
    previous_message = existing.message if not created else None
    if update.work_clock:
        update = _with_work_clock(update, None if created else existing, now)
    previous_detail_snapshot = existing.detail_snapshot if not created else None
    previous_acknowledged_at = existing.acknowledged_at if not created else None
    overall = _normalize_measure(update.overall)
    item = _normalize_measure(update.item.measure) if update.item is not None else None

    previous_overall_percent = existing.overall_percent if not created else None
    restarts_after_terminal = bool(
        previous_state is not None and previous_state.is_terminal and not update.state.is_terminal
    )
    if (
        previous_overall_percent is not None
        and overall.percent is not None
        and overall.percent < previous_overall_percent
        and not update.state.is_terminal
        and not restarts_after_terminal
    ):
        overall = _NormalizedMeasure(
            current=(
                max(existing.overall_current or 0, overall.current)
                if overall.current is not None
                else existing.overall_current
            ),
            total=overall.total or existing.overall_total,
            percent=previous_overall_percent,
            unit=overall.unit or existing.overall_unit,
            indeterminate=False,
        )

    same_item_phase = bool(
        update.item is not None
        and existing.item_key == update.item.key
        and existing.item_phase == update.item.phase
    )
    if (
        same_item_phase
        and existing.item_percent is not None
        and item is not None
        and item.percent is not None
        and item.percent < existing.item_percent
    ):
        item = _NormalizedMeasure(
            current=(
                max(existing.item_current or 0, item.current)
                if item.current is not None
                else existing.item_current
            ),
            total=item.total or existing.item_total,
            percent=existing.item_percent,
            unit=item.unit or existing.item_unit,
            indeterminate=False,
        )

    # A utility may finish with unprocessed items. Keep its actual counters.
    if update.state is OperationProgressState.COMPLETED and not (
        update.operation_type is OperationProgressType.UTILITY
        and overall.total is not None
        and update.detail_snapshot.get("job_type")
    ):
        overall = _NormalizedMeasure(
            current=overall.total if overall.total is not None else overall.current,
            total=overall.total,
            percent=100.0,
            unit=overall.unit,
            indeterminate=False,
        )

    existing.group_key = update.group_key
    existing.state = update.state
    existing.phase = update.phase
    existing.title = update.title
    existing.message = update.message
    existing.source_label = update.source_label
    existing.detail_url = update.detail_url
    existing.visibility = update.visibility
    existing.tone = update.tone
    existing.attention_required = update.attention_required
    materially_new_attention = bool(
        update.attention_required
        and previous_acknowledged_at is not None
        and (
            not previous_attention_required
            or previous_state != update.state
            or previous_phase != update.phase
            or previous_message != update.message
            or previous_detail_snapshot != update.detail_snapshot
        )
    )
    if not update.attention_required or materially_new_attention:
        existing.acknowledged_at = None
    existing.revision = revision
    existing.overall_current = overall.current
    existing.overall_total = overall.total
    existing.overall_percent = overall.percent
    existing.overall_unit = overall.unit
    existing.overall_indeterminate = overall.indeterminate
    existing.rate = max(float(update.rate), 0.0) if update.rate is not None else None
    existing.rate_unit = update.rate_unit
    existing.eta_seconds = (
        max(int(update.eta_seconds), 0) if update.eta_seconds is not None else None
    )
    existing.detail_snapshot = dict(update.detail_snapshot)
    existing.started_at = update.started_at or existing.started_at or now
    if not update.state.is_terminal:
        existing.completed_at = None
    elif previous_state != update.state or existing.completed_at is None:
        # A repeated terminal observation is not a new completion for the activity popover.
        existing.completed_at = now
    existing.last_event_at = now

    if update.item is None:
        existing.item_key = None
        existing.item_label = None
        existing.item_phase = None
        existing.item_message = None
        existing.item_current = None
        existing.item_total = None
        existing.item_percent = None
        existing.item_unit = None
        existing.item_indeterminate = True
    else:
        assert item is not None
        existing.item_key = update.item.key
        existing.item_label = update.item.label
        existing.item_phase = update.item.phase
        existing.item_message = update.item.message
        existing.item_current = item.current
        existing.item_total = item.total
        existing.item_percent = item.percent
        existing.item_unit = item.unit
        existing.item_indeterminate = item.indeterminate

    await session.flush()
    return OperationProgressPublishResult(operation=existing, accepted=True)
