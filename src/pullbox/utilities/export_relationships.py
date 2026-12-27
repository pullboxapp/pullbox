"""Batched library relations shared by issue, owned issue and file exports."""

from collections import defaultdict
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models.creator import Creator, IssueCreator
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.schemas.metadata_issue_arcs import TrackedChapter
from pullbox.services.metadata_issue_appearances import read_appearances
from pullbox.services.metadata_issue_arc_references import (
    read_arc_references,
    read_tracked_chapters,
)
from pullbox.services.metadata_issue_labels import read_labels, read_title_entries
from pullbox.services.metadata_issue_universes import read_universes


async def issue_lists(
    session: AsyncSession, ids: list[int], fields: set[str]
) -> tuple[dict[int, dict[str, Any]], dict[int, list[TrackedChapter]]]:
    selected: dict[int, dict[str, Any]] = defaultdict(dict)
    if fields & {"genres", "keywords"}:
        for (iid, kind), names in (await read_labels(session, ids, series=False)).items():
            if kind in {"genres", "keywords"}:
                selected[iid][kind] = tuple(names)
    if fields & {"reprints", "story_titles"}:
        for (iid, kind), titles in (await read_title_entries(session, ids)).items():
            selected[iid][kind] = tuple(titles)
    if fields & {"characters", "teams", "locations"}:
        for (iid, kind), appearances in (await read_appearances(session, ids)).items():
            selected[iid][kind] = tuple(row[1] for row in appearances)
    if "universes" in fields:
        for iid, universes in (await read_universes(session, ids)).items():
            selected[iid]["universes"] = tuple(universes)
    if "creators" in fields:
        credits: dict[int, list[MetadataCredit]] = defaultdict(list)
        for iid, name, role in await session.execute(
            select(IssueCreator.issue_id, Creator.name, IssueCreator.role)
            .join(Creator, Creator.id == IssueCreator.creator_id)
            .where(IssueCreator.issue_id.in_(ids))
            .order_by(IssueCreator.issue_id, Creator.name, Creator.id)
        ):
            credits[iid].append(MetadataCredit(name=name, role=role))
        for iid, people in credits.items():
            # Keep separate people who share the same display name.
            selected[iid]["credits"] = tuple(people)
    if "story_arcs" in fields:
        for iid, arcs in (await read_arc_references(session, ids)).items():
            selected[iid]["story_arcs"] = tuple(arcs)
    chapters = (
        await read_tracked_chapters(session, ids)
        if fields & {"story_arcs", "arc_memberships"}
        else {}
    )
    return selected, chapters
