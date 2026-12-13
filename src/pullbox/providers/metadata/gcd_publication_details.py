"""Optional exact-issue evidence. Never substitute a series publisher or an imprint."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import case, column, func, select, table

from pullbox.core.issue_notes import safe_notes_prose
from pullbox.providers.metadata.gcd_local_database import optional_profile, rows

if TYPE_CHECKING:
    import sqlite3

    from pullbox.schemas.metadata_sources import ProviderIssueRead

_PUBLISHER = table("gcd_indicia_publisher", column("id"), column("name"), column("deleted"))
_BRAND = table("gcd_brand", column("id"), column("name"), column("deleted"))
_EMBLEM = table("gcd_issue_brand_emblem", column("id"), column("issue_id"), column("brand_id"))
_TYPE = table("django_content_type", column("id"), column("app_label"), column("model"))
_ASSIGNMENT = table(
    "taggit_taggeditem",
    column("id"),
    column("tag_id"),
    column("object_id"),
    column("content_type_id"),
)
_TAG = table("taggit_tag", column("id"), column("name"))


def _name(value: object) -> str | None:
    if (
        isinstance(value, str)
        and 0 < len(value) <= 255
        and value.isprintable()
        and value == value.strip()
    ):
        return value
    return None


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
    keywords = row.get("keywords")
    if isinstance(keywords, list):
        profile.keyword_choices = _distinct_names(keywords)


def _local_keywords(db: sqlite3.Connection, issue_id: object) -> tuple[str, ...] | None:
    if not optional_profile(db, (_TYPE, _ASSIGNMENT, _TAG)):
        return None
    # Object IDs overlap across GCD models. Look up the dump's issue type,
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
        .where(model.app_label == "gcd", model.model == "issue", item.object_id == issue_id)
        .order_by(item.id)
        .limit(129),
    )
    return _distinct_names([entry[0] for entry in result])


def local_publication_details(
    db: sqlite3.Connection, profile: ProviderIssueRead, row: dict[str, object]
) -> None:
    _issue_text(profile, row)
    profile.keyword_choices = _local_keywords(db, row["id"])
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
