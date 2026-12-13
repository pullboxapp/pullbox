"""Bounded Story credits and labels for already verified GCD Local issue contents."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any

from sqlalchemy import case, column, func, select, table

from pullbox.providers.metadata.gcd_local_credits import CREDIT_COLUMNS, ROLE_WORDS
from pullbox.providers.metadata.gcd_local_database import optional_profile, rows
from pullbox.providers.metadata.gcd_publication_details import _ASSIGNMENT, _TAG, _TYPE
from pullbox.schemas.metadata_sources import (
    MAX_CONTENT_VALUES,
    ContentAttribution,
    ContentKeyword,
    IndexedContent,
)

if TYPE_CHECKING:
    import sqlite3

    from sqlalchemy.sql import ColumnElement

_MAX_ROWS = 2048
_FLAGS = ("uncertain", "is_signed", "is_credited", "is_sourced")
_TEXT = ("credit_name", "credited_as", "signed_as", "sourced_by")
_CREDIT = table(
    "gcd_story_credit",
    *map(column, (*CREDIT_COLUMNS, "story_id", "signature_id", *_FLAGS[1:], *_TEXT[1:])),
)
_NAME = table("gcd_creator_name_detail", *map(column, ("id", "creator_id", "name", "deleted")))
_ROLE = table("gcd_credit_type", *map(column, ("id", "name", "sort_code")))


def _bounded(value: ColumnElement[Any], limit: int = 255) -> ColumnElement[Any]:
    # Do not clip names or accept a prefix cut short by an embedded NUL.
    return case(
        ((func.length(value) > limit) | (func.instr(value, func.char(0)) > 0), 0), else_=value
    )


def attribution_columns(db: sqlite3.Connection) -> list[ColumnElement[Any]]:
    available = {r[0] for r in db.execute("SELECT name FROM pragma_table_info('gcd_story')")}
    return [
        _bounded(column(key), 255 if key == "genre" else 4096).label(key)
        for key in ("genre", "characters", "reprint_notes", *ROLE_WORDS)
        if key in available
    ]


def _credits(db: sqlite3.Connection, ids: list[int]) -> dict[int, list[sqlite3.Row]] | None:
    if not optional_profile(db, (_CREDIT, _NAME, _ROLE)):
        return None
    c, n, r = _CREDIT.c, _NAME.c, _ROLE.c
    # The name-detail key is NOT the creator ID. Retain both, even for homonyms.
    query = (
        select(
            c.story_id,
            c.id,
            c.creator_id.label("name_id"),
            n.creator_id,
            n.deleted,
            _bounded(n.name).label("creator_name"),
            r.id.label("role_id"),
            _bounded(r.name, 100).label("role"),
            c.signature_id,
            *(c[key] for key in _FLAGS),
            *(_bounded(c[key]).label(key) for key in _TEXT),
        )
        .select_from(
            _CREDIT.outerjoin(_NAME, c.creator_id == n.id).outerjoin(
                _ROLE, c.credit_type_id == r.id
            )
        )
        .where(c.story_id.in_(ids), func.coalesce(c.deleted, -1) == 0)
        .order_by(c.story_id, r.sort_code, c.id)
    )
    return _group(rows(db, query.limit(_MAX_ROWS + 1)))


def _keywords(db: sqlite3.Connection, ids: list[int]) -> dict[int, list[sqlite3.Row]] | None:
    if not optional_profile(db, (_TYPE, _ASSIGNMENT, _TAG)):
        return None
    model, item, tag = _TYPE.c, _ASSIGNMENT.c, _TAG.c
    query = (
        select(item.object_id, tag.id, _bounded(tag.name).label("name"))
        .select_from(
            _TYPE.join(_ASSIGNMENT, model.id == item.content_type_id).outerjoin(
                _TAG, tag.id == item.tag_id
            )
        )
        .where(model.app_label == "gcd", model.model == "story", item.object_id.in_(ids))
        .order_by(item.object_id, item.id)
    )
    return _group(rows(db, query.limit(_MAX_ROWS + 1)))


def _group(found: list[sqlite3.Row]) -> dict[int, list[sqlite3.Row]] | None:
    if len(found) > _MAX_ROWS:
        return None
    grouped: dict[int, list[sqlite3.Row]] = defaultdict(list)
    for row in found:
        grouped[row[0]].append(row)
    return grouped


def _credit(row: sqlite3.Row) -> ContentAttribution:
    if row["deleted"] != 0 or any(row[key] not in (0, 1) for key in _FLAGS):
        raise ValueError("Incomplete GCD credit.")
    return ContentAttribution.model_validate(
        {
            "external_id": str(row["id"]),
            "role_external_id": str(row["role_id"]),
            "name_external_id": str(row["name_id"]),
            "creator_external_id": str(row["creator_id"]),
            "role": row["role"],
            "creator_name": row["creator_name"],
            "signature_external_id": str(row["signature_id"])
            if row["signature_id"] is not None
            else None,
            **{key: bool(row[key]) for key in _FLAGS},
            **{key: None if row[key] == "" else row[key] for key in _TEXT},
        }
    )


def _story_credits(story: sqlite3.Row, found: list[sqlite3.Row]) -> tuple[ContentAttribution, ...]:
    try:
        result = [_credit(row) for row in found]
        if len({c.external_id for c in result}) != len(result):
            return ()
        columns = set(story.keys())
        for role in ROLE_WORDS:
            if role in columns and story[role] not in (None, ""):
                result.append(ContentAttribution(role=role, literal_text=story[role]))
        return tuple(result) if len(result) <= MAX_CONTENT_VALUES else ()
    except ValueError:
        return ()


def _story_keywords(found: list[sqlite3.Row]) -> tuple[ContentKeyword, ...]:
    try:
        keys = tuple(ContentKeyword(external_id=str(row["id"]), name=row["name"]) for row in found)
    except ValueError:
        return ()
    if len(keys) > MAX_CONTENT_VALUES or len({k.external_id for k in keys}) != len(keys):
        return ()
    if any(not k.name.isprintable() or k.name.strip() != k.name for k in keys):
        return ()
    if len({k.name.casefold() for k in keys}) != len(keys):
        return ()
    return keys


def _genres(row: sqlite3.Row) -> tuple[str, ...]:
    value = dict(row).get("genre")
    if not isinstance(value, str) or not value.isprintable():
        return ()
    names = tuple(name.strip() for name in value.split(";"))
    if (
        not all(names)
        or len(names) > MAX_CONTENT_VALUES
        or len({n.casefold() for n in names}) != len(names)
    ):
        return ()
    return names


def with_attribution(
    db: sqlite3.Connection, stories: list[sqlite3.Row], entries: list[IndexedContent]
) -> tuple[IndexedContent, ...]:
    ids = [row["id"] for row in stories]
    try:
        credits = _credits(db, ids)
    except ValueError:
        credits = None
    try:
        keywords = _keywords(db, ids)
    except ValueError:
        keywords = None
    return tuple(
        entry.model_copy(
            update={
                "genres": _genres(row),
                "credits": _story_credits(row, credits.get(row["id"], []) if credits else []),
                "keywords": _story_keywords(keywords.get(row["id"], [])) if keywords else (),
            }
        )
        for row, entry in zip(stories, entries, strict=True)
    )
