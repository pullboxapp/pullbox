"""Persist accepted issue universes as ordered pairs, not formatted labels."""

from itertools import batched

from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import IssueUniverse
from pullbox.schemas.metadata_issue_universes import IssueUniverseEntry
from pullbox.schemas.metadata_snapshot import MetadataSnapshot

type UniversePairs = tuple[IssueUniverseEntry, ...]


def accepted_universes(snapshot: MetadataSnapshot | None) -> UniversePairs:
    if (
        snapshot
        and snapshot.values.universes
        and any(
            origin.field == "universes" and (origin.user_override or origin.provider_managed)
            for origin in snapshot.origins
        )
    ):
        return snapshot.values.universes
    return ()


async def write_universes(session: AsyncSession, changes: dict[int, UniversePairs]) -> None:
    if not changes:
        return
    await session.execute(delete(IssueUniverse).where(IssueUniverse.issue_id.in_(list(changes))))
    rows = (
        dict(issue_id=issue, position=pos, name=entry.name, designation=entry.designation)
        for issue, entries in changes.items()
        for pos, entry in enumerate(entries)
    )
    for chunk in batched(rows, 500):
        await session.execute(
            insert(IssueUniverse).execution_options(render_nulls=True), list(chunk)
        )


async def read_universes(
    session: AsyncSession, issue_ids: list[int]
) -> dict[int, list[IssueUniverseEntry]]:
    results: dict[int, list[IssueUniverseEntry]] = {}
    row = IssueUniverse
    for chunk in batched(issue_ids, 500):
        query = (
            select(row.issue_id, row.position, row.name, row.designation)
            .where(row.issue_id.in_(chunk))
            .order_by(row.issue_id, row.position)
        )
        for issue, position, name, designation in await session.execute(query):
            entries = results.setdefault(issue, [])
            if position != len(entries):
                raise ValueError("Universes changed. Review the issue before saving.")
            entries.append(IssueUniverseEntry(name=name, designation=designation))
    return results
