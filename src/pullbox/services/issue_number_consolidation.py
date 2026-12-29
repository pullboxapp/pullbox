"""Read old issue numbers without dropping a competing label or a protected blank."""

from typing import Literal

import structlog
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.models import Issue
from pullbox.models.metadata_baseline import IssueMetadataBaseline
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
from pullbox.services.metadata_baselines import (
    MetadataBaselineConflictError,
    MetadataBaselineWrite,
    load_metadata_baseline,
    save_metadata_baselines,
)
from pullbox.services.metadata_writer_identity import metadata_write_scope

logger = structlog.get_logger(__name__)


def can_transfer(label: str | None) -> bool:
    # Older manual labels weren't checked for identifiers protected by the XML editor.
    try:
        return MetadataValues(alternative_number=label).alternative_number == label
    except ValueError:
        return False


def pending(values: MetadataValues, previous: MetadataSnapshot | None) -> bool:
    return values.legacy_number is not None or bool(
        previous and any(o.field == "legacy_number" and o.user_override for o in previous.origins)
    )


def consolidate(
    values: MetadataValues,
    previous: MetadataSnapshot | None,
    choice: Literal["alternative", "legacy"] | None = None,
) -> tuple[MetadataValues, MetadataSnapshot | None]:
    """Project the same result before, during and after the startup backfill."""
    if not pending(values, previous):
        return values, previous
    origins = {o.field: o for o in previous.origins} if previous else {}
    alt = origins.get("alternative_number")
    old = origins.get("legacy_number")
    current, legacy = values.alternative_number, values.legacy_number
    if choice is None:
        if not can_transfer(legacy):
            return values, previous
        # Compare printed labels, not numeric identities: 007 and 7 can be distinct.
        if current != legacy and (current is not None or (alt and alt.user_override)):
            return values, previous
        choice = "alternative" if current == legacy else "legacy"
    use_old = choice == "legacy"
    label, origin = (legacy, old) if use_old else (current, alt)
    if not can_transfer(label):
        raise ValueError("This legacy number cannot be used as an alternative issue number.")
    updates = {"alternative_number": label, "legacy_number": None}
    result = values.model_copy(update=updates)
    if previous is None:
        return result, None
    if current == legacy and old and old.user_override and not (alt and alt.user_override):
        from pullbox.services.metadata_editor_origins import retained_source

        origin = old.model_copy(update={"copied_from": retained_source(alt) or old.copied_from})
    origins.pop("legacy_number", None)
    origins.pop("alternative_number", None)
    if origin:
        origins["alternative_number"] = origin.model_copy(update={"field": "alternative_number"})
    return result, previous.model_copy(
        update={
            "values": previous.values.model_copy(update=updates),
            "origins": tuple(origins.values()),
        }
    )


async def _transfer(session: AsyncSession, issue_id: int) -> bool:
    async with metadata_write_scope(session):
        issue = await session.get(Issue, issue_id, with_for_update=True)
        if not issue:
            return False
        stored = await load_metadata_baseline(session, MetadataEntityKind.ISSUE, issue_id)
        numbers = MetadataValues(
            alternative_number=issue.alternative_number, legacy_number=issue.legacy_number
        )
        result, snapshot = consolidate(numbers, stored.snapshot if stored else None)
        if result is numbers:
            return False
        issue.alternative_number = result.alternative_number
        issue.legacy_number = None
        if stored and snapshot:
            await save_metadata_baselines(
                session,
                [MetadataBaselineWrite(issue_id, snapshot, stored.revision)],
                workflow="reconcile",
            )
        return True


async def backfill(factory: async_sessionmaker[AsyncSession]) -> int:
    """Only revisit old values and locks. No provider calls or archive writes."""
    after = total = 0
    while True:
        async with factory() as session:
            ids = (
                await session.scalars(
                    select(Issue.id)
                    .outerjoin(IssueMetadataBaseline, IssueMetadataBaseline.issue_id == Issue.id)
                    .where(
                        Issue.id > after,
                        or_(
                            Issue.legacy_number.is_not(None),
                            IssueMetadataBaseline.snapshot_json.contains(
                                '"legacy_number"', autoescape=True
                            ),
                        ),
                    )
                    .order_by(Issue.id)
                    .limit(100)
                )
            ).all()
        if not ids:
            return total
        for issue_id in ids:
            try:
                async with factory.begin() as session:
                    changed = await _transfer(session, issue_id)
                total += int(changed)
            except MetadataBaselineConflictError:
                logger.warning("issue_number_backfill_conflict", issue_id=issue_id)
        after = ids[-1]
