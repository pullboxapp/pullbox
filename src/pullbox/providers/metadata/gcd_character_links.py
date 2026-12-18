"""Optional, bounded character and team relationships from the same GCD snapshot."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from sqlalchemy import column, func, select, table

from pullbox.providers.metadata.gcd_content_attribution import _bounded
from pullbox.providers.metadata.gcd_local_database import optional_profile, rows
from pullbox.schemas.metadata_sources import (
    MAX_CONTENT_VALUES,
    CharacterRelationRead,
    CharacterTeamRead,
    IndexedAppearance,
)

if TYPE_CHECKING:
    import sqlite3

_PERSON = table("gcd_character", *map(column, ("id", "name", "disambiguation", "deleted")))
_EDGE = table(
    "gcd_character_relation",
    *map(column, ("id", "from_character_id", "to_character_id", "relation_type_id", "notes")),
)
_TYPE = table("gcd_character_relation_type", *map(column, ("id", "type", "reverse_type")))
_TEAM = table("gcd_group", *map(column, ("id", "name", "deleted")))
_LINK = table("gcd_story_character_group", *map(column, ("storycharacter_id", "group_id")))
_CREDIT = table("gcd_story_character", column("id"), column("group_universe_id"))
_LIMIT = 2048


def _relations(db: sqlite3.Connection, ids: set[int]) -> dict[str, list[CharacterRelationRead]]:
    result: dict[str, list[CharacterRelationRead]] = defaultdict(list)
    if not optional_profile(db, (_PERSON, _EDGE, _TYPE)):
        return result
    p, e, t = _PERSON.c, _EDGE.c, _TYPE.c
    for reverse in (False, True):
        source, target = (
            (e.to_character_id, e.from_character_id)
            if reverse
            else (e.from_character_id, e.to_character_id)
        )
        query = (
            select(
                source,
                e.id,
                t.id,
                _bounded(t.reverse_type if reverse else t.type),
                p.id,
                _bounded(p.name),
                _bounded(p.disambiguation),
                _bounded(e.notes, 4096),
            )
            .select_from(
                _EDGE.join(_TYPE, t.id == e.relation_type_id).join(_PERSON, p.id == target)
            )
            .where(source.in_(ids), target != source, func.coalesce(p.deleted, -1) == 0)
            .limit(_LIMIT + 1)
        )
        found = rows(db, query)
        if len(found) > _LIMIT:
            return {}
        for origin, key, typ, kind, person, name, disambiguation, notes in found:
            if not kind or not name:
                continue
            result[str(origin)].append(
                CharacterRelationRead(
                    relation_id=str(key),
                    type_id=str(typ),
                    reverse=reverse,
                    kind=kind,
                    external_id=str(person),
                    name=name,
                    disambiguation=disambiguation or None,
                    notes=notes or None,
                )
            )
    return result


def _teams(db: sqlite3.Connection, ids: set[int]) -> dict[str, list[CharacterTeamRead]]:
    result: dict[str, list[CharacterTeamRead]] = defaultdict(list)
    if not optional_profile(db, (_LINK, _TEAM, _CREDIT)):
        return result
    a, g, link = _CREDIT.c, _TEAM.c, _LINK.c
    query = (
        select(a.id, g.id, _bounded(g.name), a.group_universe_id)
        .select_from(
            _LINK.join(_CREDIT, a.id == link.storycharacter_id).join(_TEAM, g.id == link.group_id)
        )
        .where(link.storycharacter_id.in_(ids), func.coalesce(g.deleted, -1) == 0)
        .limit(_LIMIT + 1)
    )
    found = rows(db, query)
    if len(found) > _LIMIT:
        return {}
    for appearance, team, name, world in found:
        result[str(appearance)].append(
            CharacterTeamRead(
                external_id=str(team),
                name=name,
                universe_id=str(world) if world is not None else None,
            )
        )
    return result


def with_character_links(
    db: sqlite3.Connection, collected: dict[int, list[IndexedAppearance]]
) -> None:
    cast = [a for roster in collected.values() for a in roster if a.kind == "characters"]
    if not cast:
        return
    ids = {int(a.resource_external_id) for a in cast}
    names: dict[str, str] = {}
    try:
        if optional_profile(db, (_PERSON,)):
            p = _PERSON.c
            names = {
                str(k): v
                for k, v in rows(db, select(p.id, _bounded(p.name)).where(p.id.in_(ids)))
                if isinstance(v, str) and v.strip()
            }
    except ValueError:
        pass
    try:
        relations = _relations(db, ids)
    except ValueError:
        relations = {}
    try:
        teams = _teams(db, {int(a.external_id) for a in cast})
    except ValueError:
        teams = {}
    for roster in collected.values():
        for index, item in enumerate(roster):
            if item.kind != "characters":
                continue
            character = item.resource_external_id
            links = relations.get(character, [])
            groups = teams.get(item.external_id, [])
            roster[index] = item.model_copy(
                update={
                    "canonical_name": names.get(character),
                    "relations": tuple(links) if len(links) <= MAX_CONTENT_VALUES else (),
                    "teams": tuple(groups) if len(groups) <= MAX_CONTENT_VALUES else (),
                }
            )
