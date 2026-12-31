"""Batched library relations shared by issue, owned issue and file exports."""

from collections import defaultdict
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.schemas.metadata_issue_arcs import TrackedChapter
from pullbox.services import subject_relationships
from pullbox.services.metadata_issue_appearances import read_appearances
from pullbox.services.metadata_issue_arc_references import (
    read_arc_references,
    read_tracked_chapters,
)
from pullbox.services.metadata_issue_labels import read_labels, read_title_entries
from pullbox.services.metadata_issue_universes import read_universes
from pullbox.services.relationship_projection import character_memberships, creator_memberships

if TYPE_CHECKING:
    from pullbox.schemas.metadata_credits import MetadataCredit
    from pullbox.services.metadata_baselines import SavedMetadataBaseline

SUBJECT_PROFILES = {
    "team_profiles": "teams",
    "location_profiles": "locations",
    "universe_profiles": "universes",
}


async def issue_lists(
    session: AsyncSession,
    ids: list[int],
    fields: set[str],
    *,
    baselines: "dict[int,SavedMetadataBaseline]|None" = None,
) -> tuple[dict[int, dict[str, Any]], dict[int, list[TrackedChapter]]]:
    selected: dict[int, dict[str, Any]] = defaultdict(dict)
    if fields & {"genres", "keywords"}:
        for (iid, kind), names in (await read_labels(session, ids, series=False)).items():
            if kind in {"genres", "keywords"}:
                selected[iid][kind] = tuple(names)
    if fields & {"reprints", "story_titles"}:
        for (iid, kind), titles in (await read_title_entries(session, ids)).items():
            selected[iid][kind] = tuple(titles)
    if fields & {"teams", "locations"} or (
        "characters" in fields and "character_profiles" not in fields
    ):
        for (iid, kind), appearances in (await read_appearances(session, ids)).items():
            selected[iid][kind] = tuple(row[1] for row in appearances)
    if "character_profiles" in fields:
        casts, _ = await character_memberships(session, ids)
        for iid, cast in casts.items():
            selected[iid]["characters"] = tuple(name for name, _ in cast.saved) or None
            selected[iid]["character_profiles"] = [
                {
                    "name": name,
                    "roles": sorted(cast.roles[pid]) if pid is not None else [],
                    **({"profile_id": pid} if pid is not None else {}),
                }
                for name, pid in cast.saved
            ]
    if profiles := fields & SUBJECT_PROFILES.keys():
        subjects = await subject_relationships.read(session, ids, baselines=baselines)
        for iid, entries in subjects.items():
            for key in profiles:
                selected[iid][key] = [
                    row.model_dump(exclude={"kind", "stale"}, exclude_none=True)
                    for row in entries
                    if row.kind == SUBJECT_PROFILES[key]
                ]
    if "universes" in fields:
        for iid, universes in (await read_universes(session, ids)).items():
            selected[iid]["universes"] = tuple(universes)
    if "creators" in fields:
        memberships, _ = await creator_memberships(session, ids)
        for iid, saved in memberships.items():
            # Don't key by name: two people can share a byline, or one can have several.
            bylines: list[tuple[MetadataCredit, int | None]] = [
                (c, pid) for pid, lines in saved.linked.items() for c in lines
            ]
            bylines.extend((c, None) for c, _ in saved.local)
            bylines.sort(key=lambda pair: pair[0].name)
            selected[iid]["credits"] = tuple(c for c, _ in bylines) or None
            selected[iid]["creators"] = [
                {
                    "name": c.name,
                    "roles": c.role.split(", ") if c.role else [],
                    **({"profile_id": pid} if pid is not None else {}),
                }
                for c, pid in bylines
            ]
    if "story_arcs" in fields:
        for iid, arcs in (await read_arc_references(session, ids)).items():
            selected[iid]["story_arcs"] = tuple(arcs)
    chapters = (
        await read_tracked_chapters(session, ids)
        if fields & {"story_arcs", "arc_memberships"}
        else {}
    )
    return selected, chapters
