"""Resolve exact GCD front-cover credits, never interior reprints or text-only names."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import String, column, func, literal_column, select, table

from pullbox.providers.metadata.gcd_creator_registry import add_credit
from pullbox.providers.metadata.gcd_local_credits import CREDIT_COLUMNS, ROLE
from pullbox.providers.metadata.gcd_local_database import (
    ISSUE,
    GcdDatabaseError,
    optional_profile,
    rows,
)

if TYPE_CHECKING:
    import sqlite3

    from pullbox.schemas.creator import CreatorEvidence

_STORY = table(
    "gcd_story", *map(column, ("id", "issue_id", "type_id", "sequence_number", "deleted"))
)
_CREDIT = table("gcd_story_credit", *map(column, (*CREDIT_COLUMNS, "story_id", "credited_as")))
_NAME = table("gcd_creator_name_detail", *map(column, ("id", "creator_id", "name", "deleted")))
_PERSON = table("gcd_creator", *map(column, ("id", "gcd_official_name", "deleted")))


def read_front_credits(
    db: sqlite3.Connection, identifiers: list[int]
) -> dict[int, tuple[CreatorEvidence, ...]]:
    try:
        if not identifiers or not optional_profile(db, (_STORY, _CREDIT, _NAME, _PERSON, ROLE)):
            return {}
    except GcdDatabaseError:
        # Minimal and older dumps can still supply variant names and codes.
        return {}
    s, c, n, p, r = _STORY.c, _CREDIT.c, _NAME.c, _PERSON.c, ROLE.c
    joined = (
        _CREDIT.join(_NAME, n.id == c.creator_id)
        .join(_PERSON, p.id == n.creator_id)
        .join(ROLE, r.id == c.credit_type_id)
    )
    result: dict[int, list[CreatorEvidence]] = defaultdict(list)
    for batch in batched(identifiers, 200):
        # Type 7 is a cover reproduced *inside* the book. Reject multiple front sequences.
        # The dump lacks statistics. Keep the binary flags off SQLite's index
        # candidates so each query uses its issue or story foreign key.
        fronts = {
            story: owner
            for story, owner in rows(
                db,
                select(func.min(s.id), s.issue_id)
                .where(
                    s.issue_id.in_(batch),
                    func.coalesce(s.type_id, -1) == 6,
                    s.sequence_number == 0,
                    func.coalesce(s.deleted, -1) == 0,
                )
                .group_by(s.issue_id)
                .having(func.count() == 1),
            )
        }
        if not fronts:
            continue
        found = rows(
            db,
            select(
                c.story_id,
                c.id,
                p.id,
                func.substr(p.gcd_official_name, 1, 256),
                func.substr(n.name, 1, 256),
                func.substr(c.credited_as, 1, 256),
                func.substr(c.credit_name, 1, 256),
                r.id,
                func.substr(r.name, 1, 101),
                n.id,
            )
            .select_from(joined)
            .where(
                c.story_id.in_(fronts.keys()),
                func.coalesce(c.deleted, -1) == 0,
                func.coalesce(c.uncertain, -1) == 0,
                func.coalesce(p.deleted, -1) == 0,
                func.coalesce(n.deleted, -1) == 0,
            )
            .order_by(c.id)
            .limit(4097),
        )
        if len(found) > 4096:
            continue
        for story, credit, person, official, name, alias, custom, role_id, role, name_id in found:
            if (
                not isinstance(official, str)
                or not 0 < len(official.strip()) <= 255
                or not official.isprintable()
            ):
                continue
            items: list[CreatorEvidence] = []
            add_credit(
                items,
                person,
                alias or name,
                role,
                "cover",
                str(story),
                credit,
                name_id,
                role_id,
                credit_name=custom,
            )
            result[fronts[story]].extend(
                item.model_copy(update={"name": official.strip()}) for item in items
            )
    return {key: tuple(values) for key, values in result.items() if values}


@dataclass(frozen=True)
class Front:
    barcode: str | None
    isbn: str | None
    credits: tuple[CreatorEvidence, ...]


def confirmed_fronts(
    db: sqlite3.Connection, expected: dict[int, tuple[int, int | None]]
) -> dict[int, Front]:
    """Revalidate each saved listing against the current dump before historical indexing."""
    columns = {r[0] for r in db.execute("SELECT name FROM pragma_table_info('gcd_issue')")}
    fields = [
        literal_column("gcd_issue." + name, type_=String())
        for name in ("isbn", "barcode", "no_isbn", "no_barcode")
        if name in columns
    ]
    accepted: dict[int, tuple[str | None, str | None]] = {}
    i = ISSUE.c
    for group in batched(expected, 200):
        for raw in rows(
            db,
            select(i.id, i.series_id, i.variant_of_id, *fields).where(
                i.id.in_(group), func.coalesce(i.deleted, -1) == 0
            ),
        ):
            row = dict(raw)
            key = row["id"]
            if expected[key] != (row["series_id"], row["variant_of_id"]):
                continue
            barcode = None if row.get("no_barcode") else row.get("barcode")
            isbn = None if row.get("no_isbn") else row.get("isbn")
            accepted[key] = (
                barcode if isinstance(barcode, str) else None,
                isbn if isinstance(isbn, str) else None,
            )
    credits = read_front_credits(db, list(accepted))
    return {key: Front(*pair, credits.get(key, ())) for key, pair in accepted.items()}
