"""Bounded GCD story appearances, independent of the issue's featured names."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any

from sqlalchemy import column, func, select, table

from pullbox.providers.metadata.gcd_character_links import with_character_links
from pullbox.providers.metadata.gcd_content_attribution import _bounded
from pullbox.providers.metadata.gcd_local_database import optional_profile, rows
from pullbox.schemas.metadata_sources import MAX_CONTENT_VALUES, IndexedAppearance, IndexedContent

if TYPE_CHECKING:
    import sqlite3

    from sqlalchemy.sql import Select
    from sqlalchemy.sql.selectable import TableClause

_MAX_ROWS = 2048
_FLAGS = ("is_flashback", "is_origin", "is_death")
_LINK = ("id", "story_id", "universe_id", "deleted", "notes")
_ENTITY = ("id", "deleted", "disambiguation")
_NAME = ("id", "deleted", "name")
_CAST = table("gcd_story_character", *map(column, (*_LINK, "character_id", "role_id", *_FLAGS)))
_PERSON = table("gcd_character", *map(column, _ENTITY))
_ALIAS = table("gcd_character_name_detail", *map(column, (*_NAME, "character_id")))
_ROLE = table("gcd_character_role", column("id"), column("name"))
_TEAMS = table("gcd_group_character", *map(column, (*_LINK, "group_name_id")))
_GROUP = table("gcd_group", *map(column, _ENTITY))
_GROUP_NAME = table("gcd_group_name_detail", *map(column, (*_NAME, "group_id")))
_WORLDS = table("gcd_story_universe", *map(column, ("id", "story_id", "universe_id")))
_UNIVERSE = table("gcd_universe", *map(column, (*_NAME, "designation")))


def _appearances(db: sqlite3.Connection, ids: list[int], kind: str) -> list[sqlite3.Row]:
    query: Select[*tuple[Any, ...]]
    if kind == "universes":
        if not optional_profile(db, (_WORLDS, _UNIVERSE)):
            return []
        link, world = _WORLDS.c, _UNIVERSE.c
        query = select(
            link.story_id,
            link.id,
            world.id.label("resource_id"),
            world.deleted,
            _bounded(world.name).label("name"),
            _bounded(world.designation).label("designation"),
        ).select_from(_WORLDS.outerjoin(_UNIVERSE, link.universe_id == world.id))
    else:
        required: tuple[TableClause, ...]
        if kind == "characters":
            links, names, entities = _CAST, _ALIAS, _PERSON
            reference, entity_key = links.c.character_id, names.c.character_id
            required = (links, names, entities, _ROLE)
        else:
            links, names, entities = _TEAMS, _GROUP_NAME, _GROUP
            reference, entity_key = links.c.group_name_id, names.c.group_id
            required = (links, names, entities)
        if not optional_profile(db, required):
            return []
        link, alias, entity = links.c, names.c, entities.c
        # The link references the credited name, not the canonical entity.
        joined = links.outerjoin(names, reference == alias.id).outerjoin(
            entities, entity_key == entity.id
        )
        query = select(
            link.story_id,
            link.id,
            entity.id.label("resource_id"),
            entity.deleted,
            alias.id.label("name_id"),
            alias.deleted.label("name_deleted"),
            _bounded(alias.name).label("name"),
            _bounded(entity.disambiguation).label("disambiguation"),
            link.universe_id,
            _bounded(link.notes, 4096).label("notes"),
        ).where(func.coalesce(link.deleted, -1) == 0)
        if kind == "characters":
            joined = joined.outerjoin(_ROLE, link.role_id == _ROLE.c.id)
            query = query.add_columns(
                link.role_id, _bounded(_ROLE.c.name).label("role"), *(link[f] for f in _FLAGS)
            )
        query = query.select_from(joined)
    found = rows(
        db,
        query.where(link.story_id.in_(ids)).order_by(link.story_id, link.id).limit(_MAX_ROWS + 1),
    )
    return found if len(found) <= _MAX_ROWS else []


def _appearance(kind: str, row: sqlite3.Row) -> IndexedAppearance:
    data = dict(row)
    if (
        data["deleted"] != 0
        or data.get("name_deleted", 0) != 0
        or not isinstance(data["name"], str)
        or not data["name"].strip()
    ):
        raise ValueError("Missing appearance identity.")
    if data.get("role_id") is not None and not data.get("role"):
        raise ValueError("Missing appearance role.")
    flags = {}
    for key in _FLAGS:
        if key in data:
            if data[key] not in (0, 1):
                raise ValueError("Unknown appearance flag.")
            flags[key] = bool(data[key])
    return IndexedAppearance.model_validate(
        {
            "kind": kind,
            "external_id": str(data["id"]),
            "name": data["name"],
            "resource_external_id": str(data["resource_id"]),
            **{
                key + "_external_id": str(data[key + "_id"])
                for key in ("role", "name", "universe")
                if data.get(key + "_id") is not None
            },
            **{
                key: data[key]
                for key in ("notes", "role", "disambiguation", "designation")
                if data.get(key) not in (None, "")
            },
            **flags,
        }
    )


def with_appearances(
    db: sqlite3.Connection, stories: list[sqlite3.Row], entries: tuple[IndexedContent, ...]
) -> tuple[IndexedContent, ...]:
    ids = [s["id"] for s in stories]
    collected: dict[int, list[IndexedAppearance]] = defaultdict(list)
    # GCD has no story-location link. Never project issue locations onto stories.
    for kind in ("characters", "teams", "universes"):
        try:
            found = _appearances(db, ids, kind)
        except ValueError:
            continue
        grouped: dict[int, list[sqlite3.Row]] = defaultdict(list)
        for row in found:
            grouped[row["story_id"]].append(row)
        for story_id, group in grouped.items():
            if len(group) > MAX_CONTENT_VALUES or len({r["id"] for r in group}) != len(group):
                continue
            try:
                items = [_appearance(kind, r) for r in group]
            except ValueError:
                continue
            collected[story_id].extend(items)
    with_character_links(db, collected)
    result = []
    for row, entry in zip(stories, entries, strict=True):
        literal = dict(row).get("characters")
        result.append(
            entry.model_copy(
                update={
                    "cast_text": literal if isinstance(literal, str) and literal.strip() else None,
                    "appearances": tuple(collected[row["id"]]),
                }
            )
        )
    return tuple(result)
