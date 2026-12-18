"""Optional, bounded GCD contents for an exact single-issue refresh."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import column, func, or_, select, table

from pullbox.providers.metadata.gcd_content_appearances import with_appearances
from pullbox.providers.metadata.gcd_content_attribution import attribution_columns, with_attribution
from pullbox.providers.metadata.gcd_content_references import with_references
from pullbox.providers.metadata.gcd_local_database import optional_profile, rows
from pullbox.schemas.metadata_sources import MAX_INDEXED_CONTENTS, IndexedContent

if TYPE_CHECKING:
    import sqlite3


_TEXT_LIMITS = {
    "title": 255,
    "feature": 255,
    "synopsis": 20000,
    "first_line": 255,
    "job_number": 25,
    "notes": 20000,
}
_STORY = table(
    "gcd_story",
    *map(
        column,
        (
            "id",
            "issue_id",
            "sequence_number",
            "type_id",
            "title_inferred",
            "page_count",
            "page_count_uncertain",
            "deleted",
            *_TEXT_LIMITS,
        ),
    ),
)
_TYPE = table("gcd_story_type", column("id"), column("name"))
_CAST_LINK = table("gcd_story_character", column("story_id"), column("deleted"))


def no_character_links(db: sqlite3.Connection, issue_id: int) -> bool:
    """A missing or rejected optional profile is not evidence of an empty cast."""
    if not optional_profile(db, (_STORY, _CAST_LINK)):
        return False
    story, link = _STORY.c, _CAST_LINK.c
    credited = (
        select(link.story_id)
        .where(link.story_id == story.id, link.deleted.is_distinct_from(1))
        .exists()
    )
    return not rows(
        db,
        select(story.id)
        .where(story.issue_id == issue_id, story.deleted.is_distinct_from(1), credited)
        .limit(1),
    )


def _text(value: object, limit: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit or "\x00" in value:
        raise ValueError("Invalid GCD content text.")
    return value.strip() or None


def _pages(value: object) -> int | None:
    if value is None:
        return None
    if not isinstance(value, (int, float)) or not 0 <= value < 10000000:
        raise ValueError("Invalid GCD content length.")
    scaled = Decimal(str(value)) * 1000
    if scaled != scaled.to_integral_value():
        raise ValueError("Unsupported fractional page count.")
    return int(scaled)


def read_contents(db: sqlite3.Connection, issue_id: int) -> tuple[IndexedContent, ...] | None:
    # Partial dump profiles still support ordinary issue metadata.
    try:
        if not optional_profile(db, (_TYPE, _STORY)):
            return None
        story = _STORY.c
        text_fields = {"content_type": _TYPE.c.name, **{k: story[k] for k in _TEXT_LIMITS}}
        query = (
            select(
                story.id,
                story.sequence_number,
                story.title_inferred,
                story.page_count,
                story.page_count_uncertain,
                *attribution_columns(db),
                # SQLite substr() stops at an embedded NUL; reject rather than store a prefix.
                or_(*(func.instr(value, func.char(0)) > 0 for value in text_fields.values())).label(
                    "invalid_text"
                ),
                *(
                    func.substr(value, 1, _TEXT_LIMITS.get(key, 255) + 1).label(key)
                    for key, value in text_fields.items()
                ),
            )
            .select_from(_STORY.outerjoin(_TYPE, story.type_id == _TYPE.c.id))
            # Keep SQLite on the selective issue index, not the dump-wide deleted index.
            .where(story.issue_id == issue_id, func.coalesce(story.deleted, -1) == 0)
            .order_by(story.sequence_number, story.id)
            .limit(MAX_INDEXED_CONTENTS + 1)
        )
        entries = rows(db, query)
        if not entries or len(entries) > MAX_INDEXED_CONTENTS:
            return None
        # A missing type or duplicate key invalidates the list, not just one row.
        if any(
            len({row[key] for row in entries}) != len(entries) for key in ("id", "sequence_number")
        ):
            return None
        result = []
        for row in entries:
            if row["invalid_text"] or any(
                row[key] not in (0, 1) for key in ("title_inferred", "page_count_uncertain")
            ):
                return None
            result.append(
                IndexedContent.model_validate(
                    {
                        "external_id": str(row["id"]),
                        "sequence_number": row["sequence_number"],
                        "content_type": _text(row["content_type"], 255),
                        "title_inferred": bool(row["title_inferred"]),
                        "page_count_thousandths": _pages(row["page_count"]),
                        "page_count_uncertain": bool(row["page_count_uncertain"]),
                        **{key: _text(row[key], limit) for key, limit in _TEXT_LIMITS.items()},
                    }
                )
            )
        attributed = with_attribution(db, entries, result)
        return with_references(db, issue_id, entries, with_appearances(db, entries, attributed))
    except ValueError:
        return None
