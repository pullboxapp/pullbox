"""Explicit GCD publication evidence, kept separate for series and issues."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING, Literal

from sqlalchemy import case, column, func, literal_column, select, table, true

from pullbox.core.countries import country_code
from pullbox.core.issue_notes import safe_notes_prose
from pullbox.core.issue_publication_date import parse_publication_date
from pullbox.core.publisher_relationships import PAIRS, CatalogPublisher
from pullbox.providers.metadata.gcd_local_database import (
    ISSUE,
    PUBLISHER,
    SERIES,
    optional_profile,
    rows,
)

if TYPE_CHECKING:
    import sqlite3

    from pullbox.core.publisher_names import PublisherNames
    from pullbox.schemas.metadata_sources import ProviderIssueRead, ProviderSeriesRead

_PUBLISHER = table("gcd_indicia_publisher", column("id"), column("name"), column("deleted"))
_BRAND = table("gcd_brand", column("id"), column("name"), column("deleted"))
_EMBLEM = table("gcd_issue_brand_emblem", column("id"), column("issue_id"), column("brand_id"))
_GROUP_LINK = table("gcd_brand_emblem_group", column("brand_id"), column("brandgroup_id"))
_GROUP = table("gcd_brand_group", *map(column, ("id", "name", "parent_id", "deleted")))
_TYPE = table("django_content_type", column("id"), column("app_label"), column("model"))
_ASSIGNMENT = table(
    "taggit_taggeditem",
    column("id"),
    column("tag_id"),
    column("object_id"),
    column("content_type_id"),
)
_TAG = table("taggit_tag", column("id"), column("name"))
_COUNTRY = table("stddata_country", column("id"), column("code"))
_PUBLICATION = table("gcd_series_publication_type", column("id"), column("name"))
_PHYSICAL = ("color", "dimensions", "paper_stock", "binding")


def set_store_date(issue: ProviderIssueRead, raw: str | None, uncertain: object) -> None:
    """Keep partial GCD on-sale dates as evidence, not fabricated calendar days."""
    if uncertain not in (None, 0):
        issue.gcd_store_date_unverified = True
        return
    if not raw:
        return
    if not re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}){0,2}", raw):
        issue.gcd_store_date_unverified = True
        return
    try:
        value = raw.removesuffix("-00").removesuffix("-00")
        if len(value) == 10:
            issue.store_date = date.fromisoformat(value)
        else:
            issue.gcd_store_date_partial = parse_publication_date(value).iso
    except ValueError:
        issue.gcd_store_date_unverified = True


def series_publishers(db: sqlite3.Connection, ids: set[int]) -> dict[int, CatalogPublisher]:
    """Check every base issue for one unambiguous, publisher-owned brand group."""
    s, p, i = SERIES.c, PUBLISHER.c, ISSUE.c
    uncertain = any(
        r[0] == "year_began_uncertain"
        for r in db.execute("SELECT name FROM pragma_table_info('gcd_series')")
    )
    query = (
        select(s.id, s.name, s.year_began, p.id, p.name)
        .select_from(SERIES.join(PUBLISHER, p.id == s.publisher_id))
        .where(s.id.in_(ids), s.deleted == 0, s.is_comics_publication == 1, p.deleted == 0)
    )
    if uncertain:
        query = query.add_columns(literal_column("gcd_series.year_began_uncertain"))
    found = {
        r[0]: CatalogPublisher(r[1], r[2] if uncertain and r[5] == 0 else None, r[3], r[4])
        for r in rows(db, query)
        if r[1] and r[4]
    }
    parents = {gid for _, gid in PAIRS}
    candidates = [sid for sid, fact in found.items() if fact.publisher_id in parents]
    if not candidates or not optional_profile(db, (_EMBLEM, _BRAND, _GROUP_LINK, _GROUP)):
        return found
    if not any(
        r[0] == "no_brand" for r in db.execute("SELECT name FROM pragma_table_info('gcd_issue')")
    ):
        return found
    e, b, link, g = _EMBLEM.c, _BRAND.c, _GROUP_LINK.c, _GROUP.c
    # Outer joins retain missing evidence and mixed labels rather than
    # accidentally verifying only the subset of issues with an emblem.
    groups = rows(
        db,
        select(
            i.series_id,
            literal_column("gcd_issue.no_brand"),
            g.id,
            g.name,
            g.parent_id,
            b.id,
            b.name,
        )
        .select_from(
            ISSUE.outerjoin(_EMBLEM, e.issue_id == i.id)
            .outerjoin(_BRAND, (b.id == e.brand_id) & (b.deleted == 0))
            .outerjoin(_GROUP_LINK, link.brand_id == b.id)
            .outerjoin(_GROUP, (g.id == link.brandgroup_id) & (g.deleted == 0))
        )
        # SQLite dumps without statistics otherwise favor scanning almost
        # every active or non-variant issue over the series ID index.
        .where(
            i.series_id.in_(candidates),
            func.likely(i.deleted == 0),
            func.likely(i.variant_of_id.is_(None)),
        )
        .distinct()
        .limit(1001),
    )
    if len(groups) > 1000:
        return found
    # Several distinct emblems can belong to the same group. A single missing
    # or conflicting group still disqualifies the entire series.
    verified: dict[int, tuple[int, str]] = {}
    emblems: dict[int, set[tuple[int, str]]] = {}
    invalid: set[int] = set()
    for sid, no_brand, group_id, name, parent, emblem_id, emblem in groups:
        fact = found[sid]
        group = (group_id, name)
        if (
            no_brand != 0
            or not group_id
            or not name
            or parent != fact.publisher_id
            or not emblem_id
            or not emblem
            or verified.get(sid, group) != group
        ):
            invalid.add(sid)
            continue
        verified[sid] = group
        emblems.setdefault(sid, set()).add((emblem_id, emblem))
    for sid, group in verified.items():
        if sid not in invalid:
            found[sid] = replace(found[sid], group=group, emblems=tuple(sorted(emblems[sid])))
    return found


def verified_cover_brand(
    db: sqlite3.Connection,
    series_id: str,
    issue_id: str,
    brand: str,
    publisher: str,
    names: PublisherNames,
) -> bool:
    """Require the exact issue's emblem group, not a substring of its artwork label."""
    if not optional_profile(db, (_EMBLEM, _BRAND, _GROUP_LINK, _GROUP)):
        return False
    i, s, p = ISSUE.c, SERIES.c, PUBLISHER.c
    e, b, link, group = _EMBLEM.c, _BRAND.c, _GROUP_LINK.c, _GROUP.c
    columns = {r[0] for r in db.execute("SELECT name FROM pragma_table_info('gcd_issue')")}
    found = rows(
        db,
        select(group.parent_id, p.id, p.name)
        .select_from(
            ISSUE.join(SERIES, s.id == i.series_id)
            .join(PUBLISHER, p.id == s.publisher_id)
            .join(_EMBLEM, e.issue_id == i.id)
            .join(_BRAND, b.id == e.brand_id)
            .join(_GROUP_LINK, link.brand_id == b.id)
            .join(_GROUP, group.id == link.brandgroup_id)
        )
        .where(
            i.id == issue_id,
            s.id == series_id,
            group.name == brand,
            i.deleted == 0,
            s.deleted == 0,
            p.deleted == 0,
            b.deleted == 0,
            group.deleted == 0,
            column("no_brand") == 0 if "no_brand" in columns else true(),
        )
        .limit(2),
    )
    if len(found) != 1:
        return False
    parent_id, publisher_id, catalog_name = found[0]
    # Only the spelling can vary. An imprint is not a second name for its parent.
    return bool(
        parent_id == publisher_id
        and isinstance(catalog_name, str)
        and catalog_name.strip()
        and not names.split(catalog_name)[1]
        and not names.split(publisher)[1]
        and names.same(catalog_name, publisher)
    )


def _name(value: object) -> str | None:
    if (
        isinstance(value, str)
        and 0 < len(value) <= 255
        and value.isprintable()
        and value == value.strip()
    ):
        return value
    return None


def series_choices(row: dict[str, object]) -> dict[str, str | bool]:
    choices: dict[str, str | bool] = {}
    for key in _PHYSICAL:
        if label := _name(row.get(key)):
            choices[key] = label
    if country := country_code(row.get("country")):
        choices["country"] = country
    notes = row.get("notes")
    if isinstance(notes, str) and notes.strip() and len(notes) <= 20000:
        choices["publication_notes"] = notes.replace("\r\n", "\n").replace("\r", "\n")
    for key, field in (("year_began", "year_start"), ("year_ended", "year_end")):
        flag = row.get(key + "_uncertain")
        if row.get(key) and type(flag) in (int, bool) and flag in (0, 1):
            choices[field + "_uncertain"] = bool(flag)
    return choices


def publication_label(value: object) -> str | None:
    return _name(value.get("name") if isinstance(value, dict) else value)


def local_series_choices(
    db: sqlite3.Connection, row: sqlite3.Row, profile: ProviderSeriesRead
) -> dict[str, str | bool]:
    # Optional dump columns must not change the minimum supported search schema.
    available = {c[0] for c in db.execute("SELECT name FROM pragma_table_info('gcd_series')")}
    query = select(SERIES.c.id).where(SERIES.c.id == row["id"])
    if "publishing_format" in available:
        query = query.add_columns(
            func.substr(column("publishing_format"), 1, 256).label("publishing_format")
        )
    if "publication_type_id" in available and optional_profile(db, (_PUBLICATION,)):
        publication = (
            select(func.substr(_PUBLICATION.c.name, 1, 256))
            .where(_PUBLICATION.c.id == column("publication_type_id"))
            .limit(1)
            .scalar_subquery()
        )
        query = query.add_columns(publication.label("publication_type"))
    for key in (*_PHYSICAL, "year_began_uncertain", "year_ended_uncertain"):
        if key in available:
            query = query.add_columns(
                func.substr(column(key), 1, 256).label(key) if key in _PHYSICAL else column(key)
            )
    if "country_id" in available and optional_profile(db, (_COUNTRY,)):
        country = (
            select(_COUNTRY.c.code)
            .where(_COUNTRY.c.id == column("country_id"))
            .limit(1)
            .scalar_subquery()
        )
        query = query.add_columns(country.label("country"))
    extra = rows(db, query)
    if not extra:
        return {}
    facts = {**dict(row), **dict(extra[0])}
    profile.publishing_format = publication_label(facts.get("publishing_format"))
    profile.publication_type = publication_label(facts.get("publication_type"))
    return series_choices(facts)


def _distinct_names(names: list[object]) -> tuple[str, ...] | None:
    if not 0 < len(names) <= 128:
        return None
    labels = tuple(label for name in names if (label := _name(name)))
    # Never suggest a partial or ambiguous list as a replacement.
    if len({label.casefold() for label in labels}) != len(names):
        return None
    return labels


def _reference(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    identifier = value.get("id")
    if type(identifier) is not int or identifier <= 0:
        return None
    return _name(value.get("name"))


def _issue_text(profile: ProviderIssueRead, row: dict[str, object]) -> None:
    raw = row.get("notes")
    if isinstance(raw, str):
        notes = raw.replace("\r\n", "\n").replace("\r", "\n").strip()
        if notes and safe_notes_prose(notes):
            profile.notes_choice = notes
    if not row.get("no_indicia_frequency"):
        profile.publication_frequency = _name(row.get("indicia_frequency"))


def api_publication_details(profile: ProviderIssueRead, row: dict[str, object]) -> None:
    _issue_text(profile, row)
    profile.indicia_publisher = _reference(row.get("indicia_publisher"))
    emblems = row.get("brand_emblems")
    if isinstance(emblems, list) and len(emblems) <= 128:
        profile.cover_brands = _distinct_names([_reference(entry) for entry in emblems])
    profile.keyword_choices = api_keywords(row)


def api_keywords(row: dict[str, object]) -> tuple[str, ...] | None:
    keywords = row.get("keywords")
    return _distinct_names(keywords) if isinstance(keywords, list) else None


def local_keywords(
    db: sqlite3.Connection, object_id: object, model_name: Literal["series", "issue"]
) -> tuple[str, ...] | None:
    if not optional_profile(db, (_TYPE, _ASSIGNMENT, _TAG)):
        return None
    # Object IDs overlap across GCD models. Look up the dump's content type,
    # and keep broken references in the result so a partial list is rejected.
    model, item, tag = _TYPE.c, _ASSIGNMENT.c, _TAG.c
    result = rows(
        db,
        select(case((func.length(tag.name) <= 255, tag.name)))
        .select_from(
            _TYPE.join(_ASSIGNMENT, model.id == item.content_type_id).outerjoin(
                _TAG, item.tag_id == tag.id
            )
        )
        .where(model.app_label == "gcd", model.model == model_name, item.object_id == object_id)
        .order_by(item.id)
        .limit(129),
    )
    return _distinct_names([entry[0] for entry in result])


def local_publication_details(
    db: sqlite3.Connection, profile: ProviderIssueRead, row: dict[str, object]
) -> None:
    _issue_text(profile, row)
    profile.keyword_choices = local_keywords(db, row["id"], "issue")
    publisher_id = row.get("indicia_publisher_id")
    if (
        type(publisher_id) is int
        and publisher_id > 0
        and not row.get("indicia_pub_not_printed")
        and optional_profile(db, (_PUBLISHER,))
    ):
        p = _PUBLISHER.c
        result = rows(
            db,
            select(p.name)
            .where(p.id == publisher_id, p.deleted == 0, func.length(p.name) <= 255)
            .limit(2),
        )
        if len(result) == 1:
            profile.indicia_publisher = _name(result[0][0])
    if row.get("no_brand") or not optional_profile(db, (_EMBLEM, _BRAND)):
        return
    brand, emblem = _BRAND.c, _EMBLEM.c
    result = rows(
        db,
        select(case((func.length(brand.name) <= 255, brand.name)))
        .select_from(_EMBLEM.join(_BRAND, brand.id == emblem.brand_id))
        .where(emblem.issue_id == row["id"], brand.deleted == 0)
        .order_by(emblem.id)
        .limit(129),
    )
    profile.cover_brands = _distinct_names([entry[0] for entry in result])
