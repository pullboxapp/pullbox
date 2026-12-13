"""Persist descriptive arc tags independently of tracked reading lists."""

from itertools import batched

from sqlalchemy import delete, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import IssueArcReference
from pullbox.schemas.metadata_issue_arcs import IssueArcEntry
from pullbox.schemas.metadata_snapshot import MetadataSnapshot

type ArcReferences = tuple[IssueArcEntry, ...]


def accepted_arc_references(snapshot: MetadataSnapshot | None) -> ArcReferences:
    if (
        snapshot
        and snapshot.values.story_arcs
        and any(
            origin.field == "story_arcs" and (origin.user_override or origin.provider_managed)
            for origin in snapshot.origins
        )
    ):
        return snapshot.values.story_arcs
    return ()


async def write_arc_references(session: AsyncSession, changes: dict[int, ArcReferences]) -> None:
    for ids in batched(changes, 500):
        await session.execute(delete(IssueArcReference).where(IssueArcReference.issue_id.in_(ids)))
    rows = (
        dict(issue_id=issue_id, position=i, name=pair.name, arc_position=pair.position)
        for issue_id, pairs in changes.items()
        for i, pair in enumerate(pairs)
    )
    for chunk in batched(rows, 500):
        await session.execute(insert(IssueArcReference), list(chunk))


async def read_arc_references(
    session: AsyncSession, issue_ids: list[int]
) -> dict[int, list[IssueArcEntry]]:
    results: dict[int, list[IssueArcEntry]] = {}
    row = IssueArcReference
    for chunk in batched(issue_ids, 500):
        query = (
            select(row.issue_id, row.position, row.name, row.arc_position)
            .where(row.issue_id.in_(chunk))
            .order_by(row.issue_id, row.position)
        )
        for issue_id, position, name, arc_position in await session.execute(query):
            entries = results.setdefault(issue_id, [])
            if position != len(entries):
                raise ValueError("Embedded story arcs changed. Review the issue before saving.")
            entries.append(IssueArcEntry(name=name, position=arc_position))
    return results
