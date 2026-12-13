"""Issue-detail suggestions from GCD's active stories, never from related issues."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import column, func, not_, select, table

from pullbox.core.featured_names import (
    MAX_NAMES,
    FeaturedNames,
    ResourceIds,
    cast_names,
    resource_id,
)
from pullbox.providers.metadata.gcd_local_credits import CORE_STORY_TYPES, STORY
from pullbox.providers.metadata.gcd_local_database import optional_profile, rows

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterable


def _plain_names(texts: Iterable[object]) -> Iterable[str]:
    # Older records mix simple names with annotations and bracketed team rosters.
    # Never split inside a roster or strip a qualifier to invent a shorter name.
    for text in texts:
        if not isinstance(text, str) or len(text) > 4096:
            continue
        start = depth = 0
        for i, char in enumerate(text + ";"):
            if char in "[(":
                depth += 1
            elif char in "])":
                if not depth:
                    break
                depth -= 1
            elif char == ";" and depth == 0:
                part = text[start:i]
                if not any(c in part for c in "[]()<>?\n\r"):
                    yield part
                start = i + 1


def api_cast(stories: object) -> FeaturedNames:
    if not isinstance(stories, list):
        return ()
    texts = (
        story.get("characters")
        for story in stories[:MAX_NAMES]
        if isinstance(story, dict)
        and (
            story.get("type") is None
            or (isinstance(story["type"], dict) and story["type"].get("id") in CORE_STORY_TYPES)
        )
    )
    return cast_names((), (), _plain_names(texts))


def local_cast(
    db: sqlite3.Connection, issue_id: int
) -> tuple[FeaturedNames, dict[str, ResourceIds]]:
    if not optional_profile(db, (STORY,)):
        return (), {}
    # Materialize only this issue's story IDs before joining the large appearance tables.
    has_text = any(
        r[0] == "characters" for r in db.execute("SELECT name FROM pragma_table_info('gcd_story')")
    )
    query = (
        select(STORY.c.id)
        .where(
            STORY.c.issue_id == issue_id,
            not_(STORY.c.deleted),
            func.coalesce(STORY.c.type_id, -1).in_(CORE_STORY_TYPES),
        )
        .order_by(STORY.c.id)
        .limit(MAX_NAMES)
    )
    if has_text:
        query = query.add_columns(func.substr(column("characters"), 1, 4097))
    records = rows(db, query)
    if not records:
        return (), {}
    story_ids = [row[0] for row in records]

    def names(link: str, reference: str, key: str) -> list[tuple[str, str | None]]:
        appearances = table(link, *map(column, ("story_id", key, "deleted")))
        labels = table(reference, *map(column, ("id", "name", "deleted")))
        if not optional_profile(db, (appearances, labels)):
            return []
        statement = (
            select(func.substr(labels.c.name, 1, 256), labels.c.id)
            .select_from(appearances.join(labels, labels.c.id == appearances.c[key]))
            .where(
                appearances.c.story_id.in_(story_ids),
                not_(appearances.c.deleted),
                not_(labels.c.deleted),
            )
            .order_by(appearances.c.story_id, labels.c.id)
            .limit(MAX_NAMES * 2)
        )
        return [(r[0], resource_id(r[1])) for r in rows(db, statement) if isinstance(r[0], str)]

    characters = names("gcd_story_character", "gcd_character_name_detail", "character_id")
    teams = names("gcd_group_character", "gcd_group_name_detail", "group_name_id")
    cast = cast_names(
        (name for name, _ in characters),
        (name for name, _ in teams),
        _plain_names(row[1] for row in records) if has_text else (),
    )
    # These are typed GCD name-detail keys. Repeated story credits can refer
    # to one row, but two different keys with the same spelling are ambiguous.
    ids: dict[str, ResourceIds] = {}
    for kind, entries in (("character", characters), ("team", teams)):
        if len(entries) == MAX_NAMES * 2:
            continue
        by_name: dict[str, set[str | None]] = {}
        for name, key in entries:
            by_name.setdefault(name.strip().casefold(), set()).add(key)
        matches = (by_name[name.casefold()] for group, name in cast if group == kind)
        selected = tuple(next(iter(keys)) if len(keys) == 1 else None for keys in matches)
        if any(selected):
            ids[kind + "s"] = selected
    return cast, ids
