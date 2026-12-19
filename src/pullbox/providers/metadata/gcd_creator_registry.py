"""Resolve GCD name keys to active people in bounded, dump-local batches."""

from __future__ import annotations

from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import column, func, select, table

from pullbox.core.featured_names import resource_id
from pullbox.core.html_sanitizer import sanitize_rich_html
from pullbox.providers.metadata.gcd_local_credits import (
    CREDIT_COLUMNS,
    ROLE,
    ROLE_WORDS,
    STORY,
    STORY_CREDIT,
    page_assignment,
)
from pullbox.providers.metadata.gcd_local_database import GcdDatabaseError, optional_profile, rows
from pullbox.schemas.creator import CreatorDetails, CreatorEvidence, Scope, billing
from pullbox.schemas.metadata_credits import MAX_CREDITS

if TYPE_CHECKING:
    import sqlite3

    from pullbox.schemas.metadata_sources import IndexedContent

_ISSUE = table("gcd_issue_credit", *map(column, (*CREDIT_COLUMNS, "issue_id", "credited_as")))
_NAMES = table("gcd_creator_name_detail", *map(column, ("id", "name", "deleted", "creator_id")))
_PEOPLE = table("gcd_creator", *map(column, ("id", "gcd_official_name", "deleted")))
_DETAILS = table("gcd_creator", *map(column, ("id", "gcd_official_name", "deleted", "bio")))


def no_creator_links(db: sqlite3.Connection, issue_id: int) -> bool:
    """Only remember truly empty billing, not filtered, uncertain or invalid credits."""
    if not optional_profile(db, (_ISSUE, ROLE, STORY, STORY_CREDIT, _PEOPLE, _NAMES)):
        return False
    issue, story, credit = _ISSUE.c, STORY.c, STORY_CREDIT.c
    direct = select(issue.id).where(issue.issue_id == issue_id, issue.deleted.is_distinct_from(1))
    if rows(db, direct.limit(1)):
        return False
    credited = select(credit.id).where(
        credit.story_id == story.id, credit.deleted.is_distinct_from(1)
    )
    stories = select(story.id).where(
        story.issue_id == issue_id, story.deleted.is_distinct_from(1), credited.exists()
    )
    return not rows(db, stories.limit(1))


def read_creator_profile(db: sqlite3.Connection, key: int) -> CreatorDetails | None:
    if not 0 < key <= 2**63 - 1 or not optional_profile(db, (_DETAILS, _NAMES)):
        return None
    p, n = _DETAILS.c, _NAMES.c
    found = rows(
        db,
        select(p.id, func.substr(p.gcd_official_name, 1, 256), func.substr(p.bio, 1, 20001))
        .where(p.id == key, p.deleted == 0)
        .limit(2),
    )
    if len(found) != 1:
        return None
    identifier, name, bio = found[0]
    if not isinstance(name, str) or not name.strip() or not name.isprintable():
        return None
    alternatives = rows(
        db,
        select(func.substr(n.name, 1, 256))
        .where(n.creator_id == key, n.deleted == 0)
        .order_by(n.id)
        .limit(130),
    )
    aliases = []
    seen = {name.strip().casefold()}
    for (value,) in alternatives:
        if (
            not isinstance(value, str)
            or not value.isprintable()
            or not 0 < len(value.strip()) <= 255
        ):
            continue
        alias = value.strip()
        if alias.casefold() not in seen:
            aliases.append(alias)
            seen.add(alias.casefold())
    return CreatorDetails(
        external_id=str(identifier),
        name=name.strip(),
        aliases=aliases,
        biography=sanitize_rich_html(bio) if isinstance(bio, str) and bio.strip() else None,
        resource_url=f"https://www.comics.org/creator/{identifier}/",
    )


def credit_scope(label: str) -> Scope:
    kind = label.casefold()
    if kind in {"comic story", "text story", "story", "prose"}:
        return "story"
    if kind in {"cover", "cover reprint (on interior page)"}:
        return "cover"
    return "preview" if kind in {"preview", "story excerpt"} else "supplement"


def add_credit(
    result: list[CreatorEvidence],
    person: object,
    name: object,
    role: object,
    scope: Scope,
    content: str | None,
    credit_id: object,
    name_id: object,
    role_id: object,
    *,
    credit_name: str | None = None,
) -> None:
    if credit_name is not None and (not isinstance(credit_name, str) or len(credit_name) > 255):
        return
    note = credit_name if page_assignment(credit_name) else None
    if credit_name and not note:
        role = credit_name
    if not isinstance(role, str) or not all(
        resource_id(v) for v in (person, credit_id, name_id, role_id)
    ):
        return
    roles = (
        role.split(" and ") if role.casefold() in {"pencils and inks", "script and art"} else [role]
    )
    for part in roles:
        for item in billing(person, name, part, scope=scope, role_id=role_id, content=content):
            result.append(
                item.model_copy(
                    update={
                        "role": ROLE_WORDS.get(item.role, item.role),
                        "name_id": str(name_id),
                        "credit_id": str(credit_id),
                        "page_assignment": note,
                    }
                )
            )


def read_creator_credits(
    db: sqlite3.Connection, issue_id: int, entries: tuple[IndexedContent, ...] | None
) -> tuple[CreatorEvidence, ...]:
    try:
        supported = optional_profile(db, (_PEOPLE, _NAMES))
        issue_billing = optional_profile(db, (_ISSUE, ROLE))
    except GcdDatabaseError:
        # A partial authority schema must not prevent the existing descriptive read.
        return ()
    if not supported:
        return ()
    result: list[CreatorEvidence] = []

    for entry in entries or ():
        for item in entry.credits:
            if item.uncertain is False and item.creator_external_id:
                add_credit(
                    result,
                    item.creator_external_id,
                    item.credited_as or item.creator_name,
                    item.role,
                    credit_scope(entry.content_type),
                    entry.external_id,
                    item.external_id,
                    item.name_external_id,
                    item.role_external_id,
                    credit_name=item.credit_name,
                )
    if issue_billing:
        c, n, r = _ISSUE.c, _NAMES.c, ROLE.c
        query = (
            select(
                n.creator_id,
                func.substr(n.name, 1, 256),
                func.substr(c.credited_as, 1, 256),
                func.substr(c.credit_name, 1, 101),
                func.substr(r.name, 1, 101),
                c.id,
                n.id,
                r.id,
            )
            .select_from(
                _ISSUE.join(_NAMES, c.creator_id == n.id).join(ROLE, c.credit_type_id == r.id)
            )
            .where(
                c.issue_id == issue_id,
                func.coalesce(c.deleted, -1) == 0,
                func.coalesce(c.uncertain, -1) == 0,
                n.deleted == 0,
            )
            .order_by(c.id)
            .limit(MAX_CREDITS + 1)
        )
        found = rows(db, query)
        if len(found) <= MAX_CREDITS:
            for person, name, alias, custom, role, credit, key, kind in found:
                add_credit(
                    result,
                    person,
                    alias or name,
                    role,
                    "issue",
                    None,
                    credit,
                    key,
                    kind,
                    credit_name=custom,
                )
    if len(result) > 4096:
        return ()
    names: dict[str, str] = {}
    p = _PEOPLE.c
    for batch in batched(sorted({item.person_id for item in result}), 400):
        for key, value in rows(
            db,
            select(p.id, func.substr(p.gcd_official_name, 1, 256)).where(
                p.id.in_(batch), p.deleted == 0
            ),
        ):
            if isinstance(value, str) and 0 < len(value.strip()) <= 255 and value.isprintable():
                names[str(key)] = value.strip()
    return tuple(
        item.model_copy(update={"name": names[item.person_id]})
        for item in result
        if item.person_id in names
    )
