"""Preserve incomplete lists and avoid linking or creating library issues and arcs."""

from collections import defaultdict
from itertools import batched

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import ContentArcReference, ContentReprint
from pullbox.schemas.metadata_sources import IndexedContent, IndexedReprint


async def _save_arcs(
    session: AsyncSession, entries: dict[int, IndexedContent], *, missing_only: bool
) -> None:
    wanted = {key: e.arc_references for key, e in entries.items() if e.arc_references}
    if not wanted:
        return
    existing: dict[int, dict[str, ContentArcReference]] = defaultdict(dict)
    for saved in await session.scalars(
        select(ContentArcReference).where(ContentArcReference.content_id.in_(wanted.keys()))
    ):
        existing[saved.content_id][saved.arc_external_id] = saved
    additions = []
    for key, arcs in wanted.items():
        prior = existing[key]
        incoming = {a.arc_external_id: a for a in arcs}
        if len(incoming) != len(arcs) or not prior.keys() <= incoming.keys():
            continue
        for arc_id, arc in incoming.items():
            current = prior.get(arc_id)
            if current is None:
                additions.append(dict(content_id=key, **arc.model_dump()))
            elif not missing_only:
                current.name = arc.name
                if arc.disambiguation is not None:
                    current.disambiguation = arc.disambiguation
    for batch in batched(additions, 500):
        await session.execute(
            insert(ContentArcReference).execution_options(render_nulls=True), list(batch)
        )


def _same_endpoint(saved: ContentReprint, link: IndexedReprint) -> bool:
    return (
        saved.direction == link.direction
        and saved.related_issue_external_id == link.related_issue_external_id
        and (
            saved.related_story_external_id is None
            or saved.related_story_external_id == link.related_story_external_id
        )
    )


async def save_content_references(
    session: AsyncSession, entries: dict[int, IndexedContent], *, missing_only: bool = False
) -> None:
    await _save_arcs(session, entries, missing_only=missing_only)
    wanted = {key: e.reprints for key, e in entries.items() if e.reprints}
    if not wanted:
        return
    existing: dict[int, dict[str, ContentReprint]] = defaultdict(dict)
    for saved in await session.scalars(
        select(ContentReprint).where(ContentReprint.content_id.in_(wanted.keys()))
    ):
        existing[saved.content_id][saved.external_id] = saved
    additions = []
    for key, reprints in wanted.items():
        prior = existing[key]
        if len({r.external_id for r in reprints}) != len(reprints):
            continue
        # An incomplete origin list is not evidence against the destinations.
        for direction in ("origin", "destination"):
            incoming = {r.external_id: r for r in reprints if r.direction == direction}
            if not incoming or any(
                r.direction == direction and r.external_id not in incoming for r in prior.values()
            ):
                continue
            if any(
                rid in prior and not _same_endpoint(prior[rid], link)
                for rid, link in incoming.items()
            ):
                continue
            for rid, link in incoming.items():
                current = prior.get(rid)
                if current is None:
                    additions.append(dict(content_id=key, **link.model_dump()))
                elif not missing_only:
                    if link.notes is not None:
                        current.notes = link.notes
                    if link.related_story_external_id is not None:
                        current.related_story_external_id = link.related_story_external_id
    for batch in batched(additions, 500):
        await session.execute(
            insert(ContentReprint).execution_options(render_nulls=True), list(batch)
        )
