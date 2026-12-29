"""Value-free metadata change evidence, saved in the caller's database transaction."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

import structlog
from sqlalchemy import delete, insert, select

from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace, MetadataSource
from pullbox.core.operation_logging import committed_event, trace_fields
from pullbox.core.publication import PUBLICATION_FIELDS
from pullbox.models.config import DEFAULT_SYSTEM_CONFIG, SystemConfig
from pullbox.models.metadata_baseline import MetadataChange
from pullbox.schemas.metadata_snapshot import MetadataValues

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.metadata_identity import MetadataEntityKind
    from pullbox.core.metadata_identity_events import IdentityEventRequest
    from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot

logger = structlog.get_logger(__name__)
RETENTION_KEY = "metadata_journal_retention_days"
MAX_DAYS = 365
EXPORT_LIMIT = 200
type Workflow = Literal[
    "baseline",
    "editor",
    "refresh",
    "catalog",
    "add",
    "enrich",
    "reconcile",
    "synchronize",
    "link",
    "unlink",
    "release_override",
]
type Decisions = list[dict[str, object]]


@dataclass(frozen=True, slots=True)
class Change:
    kind: MetadataEntityKind
    local_id: int
    decisions: Decisions
    revision: int | None = None


def provider_decision(
    request: IdentityEventRequest,
    decision: Literal["confirmed", "rejected", "unlinked", "stale", "conflicted"],
) -> dict[str, object]:
    claim = request.evidence.claim
    return {
        "field": "provider_link",
        "provider": claim.identity.namespace.value,
        "decision": decision,
        "evidence": claim.evidence_kind.value,
    }


def _source(origin: FieldOrigin | None) -> str | None:
    if not origin:
        return None
    if origin.pinned_from:
        return origin.copied_from or origin.pinned_from
    if origin.copied_from or origin.source:
        return origin.copied_from or origin.source
    if origin.embedded_documents:
        return "+".join(sorted(origin.embedded_documents))
    if origin.passive_release:
        return "locg_release"
    return origin.derivation or (
        "custom" if origin.user_override or origin.provider_managed else "library"
    )


def _proof(origin: FieldOrigin | None) -> tuple[object, ...]:
    # Observation and upstream timestamps are not changes to the library.
    if not origin:
        return ()
    return (
        _source(origin),
        origin.user_override,
        origin.provider_managed,
        origin.pinned_from,
        origin.story_title_fallback,
        origin.derivation,
        origin.resource_ids,
        origin.rating_count,
        origin.domain,
        origin.publisher_brands,
    )


def field_changes(
    previous: MetadataSnapshot | None,
    current: MetadataSnapshot,
    offers: dict[str, dict[str, int]] | None = None,
    *,
    workflow: Workflow = "baseline",
) -> Decisions:
    old = {o.field: o for o in previous.origins} if previous else {}
    new = {o.field: o for o in current.origins}
    changes: Decisions = []
    for field in MetadataValues.model_fields:
        before, after = old.get(field), new.get(field)
        prior = getattr(previous.values, field) if previous else None
        value = getattr(current.values, field)
        if prior == value and _proof(before) == _proof(after):
            continue
        locked = bool(after and after.user_override)
        was_locked = bool(before and before.user_override)
        empty = value is None or value == () or value == ""
        if previous is None and empty and not locked and after is None:
            continue
        decision = "established" if previous is None else "changed"
        if previous and prior == value:
            decision = "provenance"
            if was_locked != locked:
                decision = "locked" if locked else "unlocked"
        elif previous and empty:
            decision = "cleared"
        elif previous and prior is None:
            decision = "filled"
        reason = "library"
        if after:
            if after.pinned_from:
                reason = "inherited_selection"
            elif after.story_title_fallback:
                reason = "story_title_fallback"
            elif after.embedded_documents:
                reason = "embedded"
            elif after.derivation:
                reason = after.derivation
            elif workflow == "editor" and prior != value and after.copied_from:
                reason = "explicit_selection"
            elif workflow == "editor" and prior != value and _source(after) == "custom":
                reason = "manual_edit"
            elif after.user_override:
                reason = "protected"
            elif after.copied_from and not after.provider_managed:
                reason = "explicit_selection"
            elif after.passive_release:
                reason = "release"
            elif after.managed_source or after.copied_from == "locg":
                reason = "provider"
        row: dict[str, object] = {
            "field": field,
            "previous_source": _source(before),
            "new_source": _source(after),
            "decision": decision,
            "reason": reason,
            "value_changed": prior != value,
            "previous_locked": was_locked,
            "locked": locked,
            "intentionally_cleared": locked and empty,
        }
        if after and after.pinned_from:
            row["inherited_from"] = after.pinned_from
        if offers and (sources := offers.get(field)):
            row["candidates"] = sources
        changes.append(row)
    return changes


async def retention_days(session: AsyncSession) -> int:
    value = await session.scalar(
        select(SystemConfig.value).where(SystemConfig.key == RETENTION_KEY)
    )
    if value is not None:
        try:
            days = int(value)
            if 0 <= days <= MAX_DAYS:
                return days
        except ValueError:
            pass
    return int(DEFAULT_SYSTEM_CONFIG[RETENTION_KEY][0])


async def record_changes(
    session: AsyncSession, workflow: Workflow, changes: Sequence[Change]
) -> None:
    """One insert per batch, never one transaction or one INFO event per field."""
    changed = [item for item in changes if item.decisions]
    if not changed:
        return
    trace = trace_fields()
    retained = bool(await retention_days(session))
    if retained:
        rows: list[dict[str, Any]] = [
            dict(
                series_id=None,
                issue_id=None,
                story_arc_id=None,
                revision=item.revision,
                correlation_id=trace["correlation_id"],
                operation_id=trace["operation_id"],
                parent_operation_id=trace.get("parent_operation_id"),
                workflow=workflow,
                decisions=item.decisions,
            )
            for item in changed
        ]
        for item, row in zip(changed, rows, strict=True):
            row[f"{item.kind.value}_id"] = item.local_id
        await session.execute(
            insert(MetadataChange.metadata.tables[MetadataChange.__tablename__]), rows
        )
    target: dict[str, Any] = (
        {f"{changed[0].kind.value}_id": changed[0].local_id} if len(changed) == 1 else {}
    )
    committed_event(
        session,
        logger,
        "metadata_changes_committed",
        workflow=workflow,
        count=len(changed),
        field_count=sum(len(item.decisions) for item in changed),
        journaled=retained,
        correlation_id=trace["correlation_id"],
        operation_id=trace["operation_id"],
        **target,
    )


async def prune_journal(session: AsyncSession) -> int:
    days = await retention_days(session)
    stmt = delete(MetadataChange)
    if days:
        stmt = stmt.where(MetadataChange.created_at < datetime.now(UTC) - timedelta(days=days))
    result = await session.execute(stmt)
    return int(result.rowcount)  # type: ignore[attr-defined]


async def journal_evidence(session: AsyncSession) -> dict[str, object]:
    """Exclude expired history even between a settings change and scheduled cleanup."""
    days = await retention_days(session)
    entries: list[dict[str, object]] = []
    result: dict[str, object] = {"retention_days": days, "limit": EXPORT_LIMIT, "entries": entries}
    if not days:
        return result
    model = MetadataChange
    query = (
        select(model)
        .where(model.created_at >= datetime.now(UTC) - timedelta(days=days))
        .order_by(model.created_at.desc(), model.id.desc())
        .limit(EXPORT_LIMIT)
    )
    for row in await session.scalars(query):
        entries.append(
            {
                "timestamp": row.created_at.isoformat(),
                "workflow": row.workflow,
                "revision": row.revision,
                "series_id": row.series_id,
                "issue_id": row.issue_id,
                "story_arc_id": row.story_arc_id,
                "correlation_id": row.correlation_id,
                "operation_id": row.operation_id,
                "parent_operation_id": row.parent_operation_id,
                "decisions": [
                    _export_decision(item) for item in row.decisions[:160] if isinstance(item, dict)
                ],
            }
        )
    return result


_PROVIDERS = frozenset({"locg", *MetadataSource})
_SOURCES = frozenset(
    {
        *_PROVIDERS,
        "ComicInfo.xml",
        "MetronInfo.xml",
        "ComicInfo.xml+MetronInfo.xml",
        "series.json",
        "series",
        "stories",
        "locg_release",
        "library",
        "classification",
        "lifecycle",
        "normalization",
        "catalog",
        "custom",
    }
)
_CODES: dict[str, frozenset[str]] = {
    "field": frozenset(
        {*MetadataValues.model_fields, *PUBLICATION_FIELDS.values(), "provider_link"}
    ),
    "previous_source": _SOURCES,
    "new_source": _SOURCES,
    "decision": frozenset(
        {
            "established",
            "filled",
            "cleared",
            "changed",
            "locked",
            "unlocked",
            "provenance",
            "confirmed",
            "rejected",
            "unlinked",
            "stale",
            "conflicted",
        }
    ),
    "reason": frozenset(
        {
            "classification",
            "catalog",
            "normalization",
            "lifecycle",
            "inherited_selection",
            "embedded",
            "explicit_selection",
            "manual_edit",
            "library",
            "story_title_fallback",
            "protected",
            "release",
            "provider",
        }
    ),
    "inherited_from": frozenset({"series", "stories"}),
    "provider": frozenset(IdentityNamespace),
    "evidence": frozenset(IdentityEvidenceKind),
}


def _export_decision(item: dict[str, object]) -> dict[str, object]:
    """Treat stored JSON as untrusted; even nested provider keys must be known."""
    safe: dict[str, object] = {}
    for key, codes in _CODES.items():
        value = item.get(key)
        if isinstance(value, str) and value in codes:
            safe[key] = value
    for key in ("locked", "previous_locked", "intentionally_cleared", "value_changed"):
        if isinstance(item.get(key), bool):
            safe[key] = item[key]
    ranks = item.get("candidates")
    if isinstance(ranks, dict):
        safe["candidates"] = {k: v for k, v in ranks.items() if k in _PROVIDERS and type(v) is int}
    return safe
