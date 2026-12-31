"""Bind accepted issue rows and individual story evidence in the writer's transaction."""

from itertools import batched

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import IssueAppearance, IssueUniverse, LibrarySubject, SubjectMembership
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.subject_index_v1 import Saved, Worlds, index_subjects


def world_refs(snapshot: MetadataSnapshot | None) -> dict[int, tuple[str, str]]:
    if not snapshot:
        return {}
    for origin in snapshot.origins:
        if origin.field == "universes":
            source = origin.retained_world_source or origin.copied_from
            if source:
                return {p: (str(source), rid) for p, rid in enumerate(origin.resource_ids) if rid}
    return {}


async def local_subjects(
    session: AsyncSession, issues: set[int], native_worlds: set[tuple[int, int]]
) -> Saved:
    # Carry local and manually confirmed links by exact issue label, not position.
    # Native IDs must instead be supplied by the new baseline.
    result: Saved = {}
    a, u, s, m = IssueAppearance, IssueUniverse, LibrarySubject, SubjectMembership
    for ids in batched(issues, 400):
        for i, k, n, sid in await session.execute(
            select(a.issue_id, a.kind, a.name, m.subject_id)
            .join(m, m.appearance_id == a.id)
            .join(s, s.id == m.subject_id)
            .where(a.issue_id.in_(ids), a.resource_id.is_(None), s.kind == a.kind)
        ):
            result[i, k, n, None] = sid
        for i, n, z, pos, sid in await session.execute(
            select(u.issue_id, u.name, u.designation, u.position, m.subject_id)
            .join(m, m.universe_id == u.id)
            .join(s, s.id == m.subject_id)
            .where(u.issue_id.in_(ids), s.kind == "universes")
        ):
            if (i, pos) not in native_worlds:
                result[i, "universes", n, z] = sid
    return result


async def index_issues(
    session: AsyncSession, issues: set[int], retained: Saved, worlds: Worlds
) -> None:
    for ids in batched(issues, 200):
        await (await session.connection()).run_sync(
            index_subjects, ids, content=False, retained=retained, worlds=worlds
        )


async def index_content(session: AsyncSession, issue: int) -> None:
    await (await session.connection()).run_sync(index_subjects, (issue,))
