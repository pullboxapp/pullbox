"""Read explicit GCD story links without following them into other catalogs."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Literal

from sqlalchemy import column, select, table

from pullbox.providers.metadata.gcd_content_attribution import _bounded
from pullbox.providers.metadata.gcd_local_arcs import MEMBER, STORY
from pullbox.providers.metadata.gcd_local_database import ISSUE, optional_profile, rows
from pullbox.schemas.metadata_sources import (
    MAX_CONTENT_VALUES,
    IndexedArcReference,
    IndexedContent,
    IndexedReprint,
)

if TYPE_CHECKING:
    import sqlite3

_MAX_LINKS = 2048
_ARC = table("gcd_story_arc", *map(column, ("id", "name", "disambiguation", "deleted")))
_REPRINT = table(
    "gcd_reprint",
    *map(column, ("id", "origin_id", "target_id", "origin_issue_id", "target_issue_id", "notes")),
)


def _groups(found: list[sqlite3.Row]) -> dict[int, list[sqlite3.Row]]:
    if len(found) > _MAX_LINKS:
        return {}
    grouped: dict[int, list[sqlite3.Row]] = defaultdict(list)
    for row in found:
        grouped[row["story_id"]].append(row)
    return {
        key: group
        for key, group in grouped.items()
        if len(group) <= MAX_CONTENT_VALUES and len({r["id"] for r in group}) == len(group)
    }


def _arcs(db: sqlite3.Connection, ids: list[int]) -> dict[int, tuple[IndexedArcReference, ...]]:
    if not optional_profile(db, (MEMBER, _ARC)):
        return {}
    m, a = MEMBER.c, _ARC.c
    query = (
        select(
            m.story_id,
            a.id,
            a.deleted,
            _bounded(a.name).label("name"),
            _bounded(a.disambiguation).label("disambiguation"),
        )
        .select_from(MEMBER.outerjoin(_ARC, m.storyarc_id == a.id))
        .where(m.story_id.in_(ids))
        .limit(_MAX_LINKS + 1)
    )
    result = {}
    for key, group in _groups(rows(db, query)).items():
        if any(
            r["deleted"] != 0 or not isinstance(r["name"], str) or not r["name"].strip()
            for r in group
        ):
            continue
        try:
            result[key] = tuple(
                IndexedArcReference(
                    arc_external_id=str(r["id"]),
                    name=r["name"],
                    disambiguation=None if r["disambiguation"] == "" else r["disambiguation"],
                )
                for r in group
            )
        except ValueError:
            continue
    return result


def _reprints(
    db: sqlite3.Connection,
    issue_id: int,
    ids: list[int],
    direction: Literal["origin", "destination"],
) -> dict[int, tuple[IndexedReprint, ...]]:
    r, i, s = _REPRINT.c, ISSUE.c, STORY.c
    # Match the indexed endpoint by story ID, never by issue ID alone.
    if direction == "origin":
        owner, parent, other, other_issue = (
            r.target_id,
            r.target_issue_id,
            r.origin_id,
            r.origin_issue_id,
        )
    else:
        owner, parent, other, other_issue = (
            r.origin_id,
            r.origin_issue_id,
            r.target_id,
            r.target_issue_id,
        )
    query = (
        select(
            owner.label("story_id"),
            parent.label("parent"),
            r.id,
            i.id.label("other_issue"),
            i.deleted.label("deleted"),
            other.label("other"),
            s.issue_id.label("story_parent"),
            s.deleted.label("story_deleted"),
            _bounded(r.notes, 4096).label("notes"),
        )
        .select_from(_REPRINT.outerjoin(ISSUE, other_issue == i.id).outerjoin(STORY, other == s.id))
        .where(owner.in_(ids))
        .limit(_MAX_LINKS + 1)
    )
    result = {}
    for key, group in _groups(rows(db, query)).items():
        # An issue-only destination is legitimate. A named but missing story is not.
        if any(
            row["parent"] != issue_id
            or row["deleted"] != 0
            or (
                row["other"] is not None
                and (
                    row["other"] == key
                    or row["story_deleted"] != 0
                    or row["story_parent"] != row["other_issue"]
                )
            )
            for row in group
        ):
            continue
        try:
            result[key] = tuple(
                IndexedReprint(
                    external_id=str(row["id"]),
                    direction=direction,
                    related_issue_external_id=str(row["other_issue"]),
                    related_story_external_id=str(row["other"])
                    if row["other"] is not None
                    else None,
                    notes=None if row["notes"] == "" else row["notes"],
                )
                for row in group
            )
        except ValueError:
            continue
    return result


def with_references(
    db: sqlite3.Connection,
    issue_id: int,
    stories: list[sqlite3.Row],
    entries: tuple[IndexedContent, ...],
) -> tuple[IndexedContent, ...]:
    ids = [row["id"] for row in stories]
    try:
        arcs = _arcs(db, ids)
    except ValueError:
        arcs = {}
    origins: dict[int, tuple[IndexedReprint, ...]] = {}
    destinations: dict[int, tuple[IndexedReprint, ...]] = {}
    try:
        if optional_profile(db, (_REPRINT,)):
            origins = _reprints(db, issue_id, ids, "origin")
            destinations = _reprints(db, issue_id, ids, "destination")
    except ValueError:
        pass
    result = []
    for row, entry in zip(stories, entries, strict=True):
        key = row["id"]
        literal = dict(row).get("reprint_notes")
        result.append(
            entry.model_copy(
                update={
                    "arc_references": arcs.get(key, ()),
                    "reprints": origins.get(key, ()) + destinations.get(key, ()),
                    "reprint_notes": literal
                    if isinstance(literal, str) and literal.strip()
                    else None,
                }
            )
        )
    return tuple(result)
