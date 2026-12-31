"""Validate GCD v2 records without treating partial dates or covers as known."""

from __future__ import annotations

import html
import re
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import cast

from pullbox.core.catalog_page_count import gcd_catalog_pages
from pullbox.core.edition_evidence import EditionPrinting, GcdEditionSeries, text_fact
from pullbox.core.issue_barcodes import exact_cover_code
from pullbox.core.issue_publication_date import gcd_publication_date
from pullbox.core.metadata_identity import ExternalIdentityRef, MetadataEntityKind, MetadataSource
from pullbox.providers.metadata.edition_choices import gcd_choices
from pullbox.providers.metadata.gcd_cast import api_cast, indexed_cast
from pullbox.providers.metadata.gcd_content_attribution import story_genres
from pullbox.providers.metadata.gcd_local_credits import ROLE_WORDS
from pullbox.providers.metadata.gcd_numbers import normalize_gcd_issue
from pullbox.providers.metadata.gcd_publication_details import (
    api_keywords,
    api_publication_details,
    publication_label,
    series_choices,
    set_store_date,
)
from pullbox.schemas.metadata_sources import (
    MAX_CONTENT_VALUES,
    MAX_INDEXED_CONTENTS,
    ContentAttribution,
    IndexedContent,
    ProviderIssueRead,
    ProviderSeriesRead,
    ProviderStoryArcRead,
    provider_content_rating,
)

SOURCE = MetadataSource.GCD_API_V2


def object_row(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError("Expected a GCD record")
    return cast("dict[str, object]", value)


def external_id(value: object) -> str:
    if type(value) not in {int, str}:
        raise ValueError("Expected a positive GCD identity")
    return ExternalIdentityRef(
        SOURCE.identity_namespace, MetadataEntityKind.SERIES, str(value)
    ).external_id


def _text(value: object, *, required: bool = False, limit: int = 500) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError("Expected bounded GCD text")
    return value.strip() or None


def _integer(value: object, *, year: bool = False) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= (9999 if year else 1_000_000_000):
        raise ValueError("Expected a nonnegative GCD integer")
    return value or None if year else value


def _updated(value: object) -> datetime | None:
    text = _text(value, limit=48)
    if text is None:
        return None
    result = datetime.fromisoformat(text)
    if result.tzinfo is None:
        raise ValueError("Expected a timezone-aware GCD timestamp")
    return result.astimezone(UTC)


def _date(value: object) -> date | None:
    text = _text(value, limit=10)
    if text is None:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        # GCD legitimately records unknown components, including YYYY-MM-00.
        return None


def _description(value: object) -> str | None:
    text = _text(value, limit=20000)
    return html.escape(text) if text else None


def series(value: object, *, detail: bool = True) -> ProviderSeriesRead:
    row = object_row(value)
    identifier = external_id(row.get("id"))
    publisher = row.get("publisher")
    active = row.get("active_issue_ids")
    return ProviderSeriesRead(
        publication_choices=series_choices(row) if detail else {},
        publication_type=publication_label(row.get("publication_type")) if detail else None,
        publishing_format=publication_label(row.get("publishing_format")) if detail else None,
        keyword_choices=api_keywords(row) if detail else None,
        source=SOURCE,
        identity_namespace=SOURCE.identity_namespace,
        external_id=identifier,
        edition_catalog=GcdEditionSeries(
            text_fact(row.get("publishing_format")),
            text_fact(row.get("binding")),
            len(active) if isinstance(active, list) else None,
            str(active[0])
            if isinstance(active, list)
            and len(active) == 1
            and row.get("is_current", False) is False
            and row.get("is_singleton", True) is True
            and type(active[0]) is int
            and active[0] > 0
            else None,
        ),
        title=_text(row.get("name"), required=True) or "",
        sort_title=_text(row.get("sort_name")),
        year_start=_integer(row.get("year_began"), year=True),
        year_end=_integer(row.get("year_ended"), year=True),
        publisher=_text(object_row(publisher).get("name")) if publisher is not None else None,
        issue_count=_integer(row.get("issue_count")),
        language=_text(row.get("language"), limit=20),
        description=_description(row.get("notes")),
        resource_url=f"https://www.comics.org/series/{identifier}/",
        source_updated_at=_updated(row.get("modified")),
    )


def issue(value: object, *, detail: bool = False) -> ProviderIssueRead:
    row = object_row(value)
    identifier = external_id(row.get("id"))
    parent = external_id(object_row(row.get("series")).get("id"))
    number = _text(row.get("number"), required=True, limit=320) or ""
    pages = _text(row.get("page_count"), limit=32)
    decimal_pages = Decimal(pages) if pages is not None else None
    if decimal_pages is not None and (
        not decimal_pages.is_finite() or not 0 <= decimal_pages <= 1_000_000_000
    ):
        raise ValueError("Invalid GCD page count")
    page_count, choice = gcd_catalog_pages(pages, row.get("page_count_uncertain"))
    result = ProviderIssueRead(
        catalog_upc=None
        if row.get("no_barcode") or row.get("variant_of") is not None
        else exact_cover_code(row.get("barcode")),
        edition_printing=EditionPrinting.gcd(row),
        content_rating=provider_content_rating(row.get("rating")),
        source=SOURCE,
        identity_namespace=SOURCE.identity_namespace,
        external_id=identifier,
        series_external_id=parent,
        issue_number_text=number,
        title=_text(row.get("title")),
        cover_date=_date(row.get("key_date")),
        publication_date_choice=gcd_publication_date(
            row.get("publication_date"), row.get("key_date")
        ),
        page_count=page_count,
        page_count_choice=choice,
        resource_url=f"https://www.comics.org/issue/{identifier}/",
        source_updated_at=_updated(row.get("modified")),
    )
    set_store_date(
        result, _text(row.get("on_sale_date"), limit=10), row.get("on_sale_date_uncertain")
    )
    if detail:
        result.edition_choices = gcd_choices(row)
    return normalize_gcd_issue(result, detail=detail, variant=row.get("variant_of") is not None)


def _story_text(value: object, limit: int = 255) -> str | None:
    text = _text(value, limit=limit)
    if text and "\x00" in text:
        raise ValueError("Invalid GCD story text")
    return text


def _story(row: dict[str, object], parent: str) -> IndexedContent:
    if "issue" in row and external_id(object_row(row["issue"]).get("id")) != parent:
        raise ValueError("Different story parent")
    kind = object_row(row.get("type"))
    external_id(kind.get("id"))
    pages = row.get("page_count")
    if pages is not None and not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,3})?", str(pages)):
        raise ValueError("Invalid story length")
    credits: list[ContentAttribution] = []
    for role in ROLE_WORDS:
        names = row.get(role, [])
        if not isinstance(names, list) or len(names) + len(credits) > MAX_CONTENT_VALUES:
            raise ValueError("Invalid story billing")
        for name in names:
            if literal := _story_text(name, 4096):
                credits.append(ContentAttribution(role=role, literal_text=literal))
    # Nested GCD responses provide literal credits and cast, not authority IDs.
    return IndexedContent.model_validate(
        {
            "external_id": external_id(row.get("id")),
            "sequence_number": row.get("sequence_number"),
            "content_type": _story_text(kind.get("name")),
            "title": _story_text(row.get("title")),
            "title_inferred": row.get("title_inferred", False),
            "feature": _story_text(row.get("feature")),
            "first_line": _story_text(row.get("first_line")),
            "job_number": _story_text(row.get("job_number"), 25),
            "synopsis": _story_text(row.get("synopsis"), 20000),
            "notes": _story_text(row.get("notes"), 20000),
            "page_count_thousandths": int(Decimal(str(pages)) * 1000)
            if pages is not None
            else None,
            "page_count_uncertain": row.get("page_count_uncertain", False),
            "cast_text": _story_text(row.get("characters"), 4096),
            "credits": tuple(credits),
            "genres": story_genres(row.get("genre")),
        }
    )


def _issue_contents(rows: object, parent: str) -> tuple[IndexedContent, ...] | None:
    if not isinstance(rows, list) or not 0 < len(rows) <= MAX_INDEXED_CONTENTS:
        return None
    try:
        stories = [_story(object_row(item), parent) for item in rows]
    except ValueError:
        return None
    if len({s.external_id for s in stories}) != len(stories) or len(
        {s.sequence_number for s in stories}
    ) != len(stories):
        return None
    return tuple(sorted(stories, key=lambda s: s.sequence_number))


def issue_detail(value: object) -> ProviderIssueRead:
    result = issue(value, detail=True)
    row = object_row(value)
    result.indexed_contents = _issue_contents(row.get("stories"), result.external_id)
    result.featured_names = (
        indexed_cast(result.indexed_contents)
        if result.indexed_contents
        else api_cast(row.get("stories"))
    )
    api_publication_details(result, row)
    return result


def story_arc(value: object) -> ProviderStoryArcRead:
    row = object_row(value)
    identifier = external_id(row.get("id"))
    # The detail's primary stories exclude some reprints and are not a member catalog.
    # Only the paginated native issue endpoint establishes complete membership.
    notes = _text(row.get("notes"), limit=20000)
    year = row.get("year_first_published")
    uncertain = row.get("year_first_published_uncertain")
    published = year if type(year) is int and 1 <= year <= 9999 else None
    return ProviderStoryArcRead(
        source=SOURCE,
        identity_namespace=SOURCE.identity_namespace,
        external_id=identifier,
        title=_text(row.get("name"), required=True) or "",
        year_first_published=published,
        year_first_published_uncertain=uncertain if published and type(uncertain) is bool else None,
        description=html.escape(notes) if notes else None,
        resource_url=f"https://www.comics.org/story_arc/{identifier}/",
        arc_notes=notes if notes and "\x00" not in notes else None,
        source_updated_at=_updated(row.get("modified")),
        warnings=[
            "GCD publication order is a starting point, not a curated reading order. "
            "Review it before Add.",
            "GCD story associations may include reprints. Review which issues belong in your arc.",
        ],
    )
