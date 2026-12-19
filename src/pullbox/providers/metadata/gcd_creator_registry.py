"""Resolve GCD name keys to active people in bounded, dump-local batches."""

from __future__ import annotations

from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import column, func, select, table

from pullbox.core.featured_names import resource_id
from pullbox.providers.metadata.gcd_local_credits import CREDIT_COLUMNS, ROLE, ROLE_WORDS
from pullbox.providers.metadata.gcd_local_database import GcdDatabaseError, optional_profile, rows
from pullbox.schemas.creator import CreatorEvidence, Scope, billing

if TYPE_CHECKING:
    import sqlite3

    from pullbox.schemas.metadata_sources import IndexedContent

_ISSUE = table("gcd_issue_credit", *map(column, (*CREDIT_COLUMNS, "issue_id", "credited_as")))
_NAMES = table("gcd_creator_name_detail", *map(column, ("id", "name", "deleted", "creator_id")))
_PEOPLE = table("gcd_creator", *map(column, ("id", "gcd_official_name", "deleted")))


def _scope(label: str) -> Scope:
    kind = label.casefold()
    if kind in {"comic story", "text story", "story", "prose"}:
        return "story"
    if kind in {"cover", "cover reprint (on interior page)"}:
        return "cover"
    return "preview" if kind in {"preview", "story excerpt"} else "supplement"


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

    def add(
        person: object,
        name: object,
        role: object,
        scope: Scope,
        content: str | None,
        credit_id: object,
        name_id: object,
        role_id: object,
    ) -> None:
        if not isinstance(role, str) or not all(
            resource_id(v) for v in (person, credit_id, name_id, role_id)
        ):
            return
        roles = (
            role.split(" and ")
            if role.casefold() in {"pencils and inks", "script and art"}
            else [role]
        )
        for part in roles:
            for item in billing(person, name, part, scope=scope, role_id=role_id, content=content):
                result.append(
                    item.model_copy(
                        update={
                            "role": ROLE_WORDS.get(item.role, item.role),
                            "name_id": str(name_id),
                            "credit_id": str(credit_id),
                        }
                    )
                )

    for entry in entries or ():
        for item in entry.credits:
            if item.uncertain is False and item.creator_external_id:
                add(
                    item.creator_external_id,
                    item.credited_as or item.creator_name,
                    item.credit_name or item.role,
                    _scope(entry.content_type),
                    entry.external_id,
                    item.external_id,
                    item.name_external_id,
                    item.role_external_id,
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
            .limit(129)
        )
        found = rows(db, query)
        if len(found) <= 128:
            for person, name, alias, custom, role, credit, key, kind in found:
                add(person, alias or name, custom or role, "issue", None, credit, key, kind)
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
