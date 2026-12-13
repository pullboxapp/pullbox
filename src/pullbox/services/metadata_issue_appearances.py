"""Ordered issue appearances. Names alone never establish a shared provider identity."""

from itertools import batched

from sqlalchemy import delete, insert, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.featured_names import APPEARANCE_FIELDS
from pullbox.models import IssueAppearance
from pullbox.schemas.metadata_snapshot import MetadataSnapshot

type Appearance = tuple[int, str, str | None, str | None]
type AppearanceLists = dict[tuple[int, str], list[Appearance]]


def accepted_appearances(snapshot: MetadataSnapshot | None) -> dict[str, list[Appearance]]:
    accepted: dict[str, list[Appearance]] = {}
    if not snapshot:
        return accepted
    for origin in snapshot.origins:
        field = origin.field
        if field not in APPEARANCE_FIELDS or not (origin.user_override or origin.provider_managed):
            continue
        names = getattr(snapshot.values, field)
        if not names:
            continue
        ids = origin.resource_ids or (None,) * len(names)
        accepted[field] = [
            (pos, name, origin.copied_from if key else None, key)
            for pos, (name, key) in enumerate(zip(names, ids, strict=True))
        ]
    return accepted


async def write_appearances(session: AsyncSession, changes: AppearanceLists) -> None:
    for keys in batched(changes, 300):
        await session.execute(
            delete(IssueAppearance).where(
                tuple_(IssueAppearance.issue_id, IssueAppearance.kind).in_(keys)
            )
        )
        rows = [
            dict(
                issue_id=issue, kind=field, position=pos, name=name, source=source, resource_id=key
            )
            for issue, field in keys
            for pos, name, source, key in changes[issue, field]
        ]
        if rows:
            await session.execute(insert(IssueAppearance), rows)


async def read_appearances(session: AsyncSession, issue_ids: list[int]) -> AppearanceLists:
    result: AppearanceLists = {}
    row = IssueAppearance
    for chunk in batched(issue_ids, 500):
        query = (
            select(row.issue_id, row.kind, row.position, row.name, row.source, row.resource_id)
            .where(row.issue_id.in_(chunk))
            .order_by(row.issue_id, row.kind, row.position)
        )
        for issue, field, pos, name, source, key in await session.execute(query):
            result.setdefault((issue, field), []).append((pos, name, source, key))
    return result
