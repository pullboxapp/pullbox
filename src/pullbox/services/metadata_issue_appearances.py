"""Ordered issue appearances. Names alone never establish a shared provider identity."""

from itertools import batched

from sqlalchemy import delete, insert, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.featured_names import APPEARANCE_FIELDS
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import IssueAppearance, IssueCharacterDecision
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
        source = origin.copied_from
        if field == "characters" and (kept := origin.retained_cast) and kept.resource_ids:
            by_name = dict(zip(kept.names, kept.resource_ids, strict=True))
            ids = tuple(by_name.get(name) for name in names)
            source = MetadataSource(kept.source)
        accepted[field] = [
            (pos, name, source if key else None, key)
            for pos, (name, key) in enumerate(zip(names, ids, strict=True))
        ]
    return accepted


async def write_appearances(session: AsyncSession, changes: AppearanceLists) -> None:
    for keys in batched(changes, 300):
        # Replacing a list also replaces its row IDs. Carry decisions only
        # across an exact retained label on the same issue, never by position.
        a, d = IssueAppearance, IssueCharacterDecision
        ids = [iid for iid, kind in keys if kind == "characters"]
        retained = {}
        if ids:
            query = (
                select(
                    a.issue_id,
                    a.name,
                    d.decision,
                    d.profile_id,
                    d.evidence_key,
                    d.revision,
                    d.created_at,
                )
                .join(d, d.appearance_id == a.id)
                .where(a.issue_id.in_(ids), a.kind == "characters", a.resource_id.is_(None))
            )
            retained = {(r.issue_id, r.name): r for r in await session.execute(query)}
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
        if retained:
            restored = []
            for aid, iid, name in await session.execute(
                select(a.id, a.issue_id, a.name).where(
                    a.issue_id.in_(ids), a.kind == "characters", a.resource_id.is_(None)
                )
            ):
                if old := retained.get((iid, name)):
                    restored.append(
                        dict(
                            appearance_id=aid,
                            decision=old.decision,
                            profile_id=old.profile_id,
                            evidence_key=old.evidence_key,
                            revision=old.revision + 1,
                            created_at=old.created_at,
                        )
                    )
            if restored:
                await session.execute(insert(d), restored)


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
