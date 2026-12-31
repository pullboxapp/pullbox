"""Validate Metron serializer shapes before exposing shared metadata DTOs."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import cast
from urllib.parse import unquote, urlsplit

from pullbox.core.comicinfo_text import selectable_single_line
from pullbox.core.edition_evidence import EditionPrinting, isbn_fact
from pullbox.core.featured_names import cast_names, list_choices, resource_id, resource_names
from pullbox.core.genres import genre_name
from pullbox.core.html_sanitizer import sanitize_rich_html
from pullbox.core.issue_barcodes import exact_cover_code
from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.providers.metadata.edition_choices import metron_choices
from pullbox.schemas.creator import CreatorDetails, CreatorEvidence, billing
from pullbox.schemas.metadata_credits import MAX_CREDITS, MetadataCredit, parse_credits
from pullbox.schemas.metadata_issue_universes import universe_choices
from pullbox.schemas.metadata_labels import selectable_labels
from pullbox.schemas.metadata_sources import (
    CatalogCover,
    CharacterProfile,
    ProviderIssueRead,
    ProviderSeriesRead,
    ProviderStoryArcRead,
    provider_content_rating,
)


def object_row(value: object) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError("Expected a metadata object")
    return cast("dict[str, object]", value)


def external_id(value: object) -> str:
    if type(value) not in {int, str}:
        raise ValueError("Expected a positive provider identity")
    return ExternalIdentityRef(
        IdentityNamespace.METRON, MetadataEntityKind.SERIES, str(value)
    ).external_id


def _text(value: object, *, required: bool = False, limit: int = 500) -> str | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        raise ValueError("Expected bounded metadata text")
    return value.strip() or None


def _integer(value: object) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= 1_000_000_000:
        raise ValueError("Expected a nonnegative metadata integer")
    return value


def _date(value: object) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError("Expected an ISO calendar date")
    return date.fromisoformat(value)


def _updated(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 48:
        raise ValueError("Expected a source timestamp")
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("Source timestamp must include its timezone")
    return result.astimezone(UTC)


def _url(value: object, path: str, *, image: bool = False) -> str | None:
    if not isinstance(value, str) or len(value) > 4096:
        return None
    try:
        url = urlsplit(value)
        decoded = unquote(url.path)
        if (
            url.scheme == "https"
            and url.hostname
            in ({"metron.cloud", "static.metron.cloud"} if image else {"metron.cloud"})
            and url.port in {None, 443}
            and url.username is None
            and url.password is None
            and not url.query
            and not url.fragment
            and decoded.startswith(path)
            and ".." not in decoded.split("/")
            and "\\" not in decoded
            and not any(char.isspace() or ord(char) < 32 for char in value + decoded)
        ):
            return value
    except ValueError:
        pass
    return None


def _crosswalks(row: dict[str, object], kind: MetadataEntityKind) -> list[ExternalIdentityRef]:
    identities = []
    for field, namespace in (
        ("cv_id", IdentityNamespace.COMICVINE),
        ("gcd_id", IdentityNamespace.GCD),
    ):
        if row.get(field) is not None:
            identities.append(ExternalIdentityRef(namespace, kind, external_id(row[field])))
    return identities


def _description(row: dict[str, object]) -> str | None:
    value = _text(row.get("desc"), limit=20000)
    return sanitize_rich_html(value) if value else None


def _named(value: object) -> str | None:
    return _text(object_row(value).get("name"), required=True) if value is not None else None


def _series_type(value: object) -> str | None:
    if value is None:
        return None
    row = object_row(value)
    _named(value)
    return {
        5: "one_shot",
        6: "annual",
        8: "hardcover",
        9: "graphic_novel",
        10: "tpb",
        11: "standard",
        12: "standard",
        13: "standard",
        14: "omnibus",
    }.get(_integer(row.get("id")) or 0)


def _imprint(row: dict[str, object]) -> str | None:
    imprint = row.get("imprint")
    name = imprint.get("name") if isinstance(imprint, dict) else None
    if (
        isinstance(name, str)
        and 0 < len(name) <= 255
        and name.isprintable()
        and name == name.strip()
    ):
        return name
    return None


def _genres(raw: object) -> dict[str, str]:
    """Keep the ordered name/ID pairs together; never offer a partial list."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= 128:
        return {}
    names: dict[str, str] = {}
    try:
        for item in raw:
            row = object_row(item)
            label = _text(row.get("name"), required=True, limit=255)
            if not label:
                return {}
            name = genre_name(label)
            identifier = external_id(row.get("id"))
            if names.setdefault(name, identifier) != identifier:
                return {}
    except ValueError:
        return {}
    if len(set(names.values())) != len(names) or not selectable_labels(tuple(names)):
        return {}
    return names


def series(value: object, *, detail: bool = False) -> ProviderSeriesRead:
    row = object_row(value)
    title = _text(row.get("name" if detail else "series"), required=True)
    assert title is not None
    year = _integer(row.get("year_began"))
    if not detail and year is not None:
        kind = object_row(row["series_type"]).get("id") if row.get("series_type") else None
        # These suffixes come from Series.__str__, not from the stored name.
        suffix = {
            12: f" ({year}) Digital",
            10: f" TPB ({year})",
            8: f" HC ({year})",
            9: f" GN ({year})",
        }.get(_integer(kind) or 0, f" ({year})")
        title = title.removesuffix(suffix)
    if not title.strip():
        raise ValueError("Expected a series title")
    format_name = _named(row.get("series_type")) if detail else None
    volume = _integer(row.get("volume"))
    status = _text(row.get("status"))
    genres = _genres(row.get("genres")) if detail else {}
    return ProviderSeriesRead(
        genres=tuple(genres) or None,
        genre_ids=tuple(genres.values()),
        publication_choices={"imprint": name} if detail and (name := _imprint(row)) else {},
        source=MetadataSource.METRON_API,
        identity_namespace=IdentityNamespace.METRON,
        external_id=external_id(row.get("id")),
        title=title,
        year_start=year,
        year_end=_integer(row.get("year_end")),
        publisher=_named(row.get("publisher")),
        issue_count=_integer(row.get("issue_count")),
        description=_description(row),
        resource_url=_url(row.get("resource_url"), "/series/"),
        cross_identities=_crosswalks(row, MetadataEntityKind.SERIES),
        source_updated_at=_updated(row.get("modified")),
        sort_title=_text(row.get("sort_name")),
        volume=str(volume) if volume is not None else None,
        series_type=_series_type(row.get("series_type")),
        publishing_format=format_name if format_name and len(format_name) <= 255 else None,
        status={
            "ongoing": "continuing",
            "completed": "ended",
            "cancelled": "ended",
            "hiatus": "unknown",
        }.get(status.casefold(), "unknown")
        if status
        else None,
        language=_text(row.get("language")),
    )


def _credits(value: object, evidence: list[CreatorEvidence]) -> tuple[MetadataCredit, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) > MAX_CREDITS:
        raise ValueError("Expected bounded creator credits")
    credits = []
    for item in value:
        row = object_row(item)
        roles = row.get("role")
        if not isinstance(roles, list) or len(roles) > 32:
            raise ValueError("Expected bounded creator roles")
        for raw in roles or [{}]:
            role = object_row(raw)
            evidence.extend(
                billing(
                    row.get("id"), row.get("creator"), role.get("name", ""), role_id=role.get("id")
                )
            )
        credits.append(
            {
                "name": _text(row.get("creator"), required=True, limit=255),
                "role": ", ".join(
                    _text(object_row(role).get("name"), required=True, limit=100) or ""
                    for role in roles
                ),
            }
        )
    return parse_credits(credits)


def _variants(rows: object) -> tuple[CatalogCover, ...]:
    if not isinstance(rows, list) or len(rows) > 1000:
        return ()
    covers = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("name")
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 1024:
            continue
        image = _url(row.get("image"), "/media/", image=True)
        try:
            covers.append(
                CatalogCover(
                    external_id=external_id(row["id"]) if row.get("id") is not None else None,
                    category="other",
                    name=name.strip(),
                    price=str(row["price"])
                    if isinstance(row.get("price"), (str, float, int))
                    else None,
                    sku=row.get("sku") or None,
                    isbn=row["isbn"]
                    if isinstance(row.get("isbn"), str) and 0 < len(row["isbn"]) <= 40
                    else None,
                    barcode=row.get("upc") or None,
                    image_url=image if image and len(image) <= 2048 else None,
                )
            )
        except (ValueError, TypeError):
            continue
    return tuple(covers)


def issue(value: object) -> ProviderIssueRead:
    row = object_row(value)
    number = _text(row.get("number"), required=True, limit=100)
    assert number is not None
    try:
        key = normalize_issue_number_text(number)
    except ValueError:
        key = None
    variants = row.get("variants")
    covers = _variants(variants)
    cover_date = _date(row.get("cover_date"))
    rating = row.get("rating")
    alternative = row.get("alt_number")
    if not (
        isinstance(alternative, str)
        and alternative == alternative.strip()
        and selectable_single_line(alternative)
    ):
        alternative = None
    evidence: list[CreatorEvidence] = []
    return ProviderIssueRead(
        catalog_upc=exact_cover_code(row.get("upc")),
        alternate_covers=covers,
        alternate_upcs=tuple(code for c in covers if (code := exact_cover_code(c.barcode))),
        content_rating=provider_content_rating(
            rating.get("name") if isinstance(rating, dict) else None
        ),
        edition_printing=EditionPrinting(
            not variants if isinstance(variants, list) else None,
            None,
            cover_date.year if cover_date else None,
            isbn_fact(row.get("isbn")),
        ),
        credits=_credits(row.get("credits"), evidence),
        creator_credits=tuple(evidence),
        source=MetadataSource.METRON_API,
        identity_namespace=IdentityNamespace.METRON,
        external_id=external_id(row.get("id")),
        series_external_id=external_id(object_row(row.get("series")).get("id")),
        issue_number_text=number,
        issue_number_key=key,
        alternative_number_choice=alternative,
        title=_text(row.get("title")),
        description=_description(row),
        cover_date=cover_date,
        store_date=_date(row.get("store_date")),
        page_count=_integer(row.get("page")),
        resource_url=_url(row.get("resource_url"), "/issue/"),
        image_url=_url(row.get("image"), "/media/", image=True),
        cross_identities=_crosswalks(row, MetadataEntityKind.ISSUE),
        source_updated_at=_updated(row.get("modified")),
    )


def issue_detail(value: object) -> ProviderIssueRead:
    result = issue(value)
    row = object_row(value)
    result.edition_choices = metron_choices(row)
    result.list_choices, result.resource_ids = list_choices(
        row.get("characters"), row.get("teams"), row.get("locations")
    )
    worlds = row.get("universes")
    result.universe_choices = universe_choices(worlds)
    if result.universe_choices and isinstance(worlds, list):
        ids = tuple(resource_id(world.get("id")) for world in worlds)
        known = [key for key in ids if key]
        if known and len(known) == len(set(known)):
            result.resource_ids["universes"] = ids
    result.featured_names = cast_names(
        resource_names(row.get("characters")), resource_names(row.get("teams"))
    )
    result.imprint = _imprint(row)
    return result


def creator(value: object) -> CreatorDetails:
    row = object_row(value)
    # Assertions belong to the creator, never to a credit, role or attribution.
    return CreatorDetails.model_validate(
        dict(
            external_id=external_id(row.get("id")),
            name=_text(row.get("name"), required=True, limit=255),
            aliases=row.get("alias") or [],
            biography=_description(row),
            image_url=_url(row.get("image"), "/media/creator/", image=True),
            resource_url=_url(row.get("resource_url"), "/creator/"),
            cv_id=external_id(row["cv_id"]) if row.get("cv_id") is not None else None,
            gcd_id=external_id(row["gcd_id"]) if row.get("gcd_id") is not None else None,
        )
    )


def character(value: object) -> CharacterProfile:
    row = object_row(value)
    related: dict[str, object] = {}
    for group in ("creators", "teams", "universes", "attribution"):
        items = row.get(group, [])
        if not isinstance(items, list) or len(items) > 256:
            raise ValueError("Unexpected character relationship list")
        cleaned: list[dict[str, str | None]] = []
        for item in items:
            fields = object_row(item)
            if group == "attribution":
                cleaned.append(
                    {key: v for key, v in fields.items() if isinstance(v, str) and len(v) <= 2048}
                )
            else:
                cleaned.append(
                    {
                        "id": external_id(fields.get("id")),
                        "name": _text(fields.get("name"), required=True),
                    }
                )
        related[group] = cleaned
    for key in ("cv_id", "gcd_id"):
        if row.get(key) is not None:
            related[key] = external_id(row[key])
    return CharacterProfile.model_validate(
        dict(
            external_id=external_id(row.get("id")),
            name=_text(row.get("name"), required=True, limit=255),
            aliases=row.get("alias") or [],
            description=_description(row),
            image_url=_url(row.get("image"), "/media/character/", image=True),
            resource_url=_url(row.get("resource_url"), "/character/"),
            relationships=related,
        )
    )


def story_arc(value: object) -> ProviderStoryArcRead:
    row = object_row(value)
    title = _text(row.get("name"), required=True)
    assert title is not None
    return ProviderStoryArcRead(
        source=MetadataSource.METRON_API,
        identity_namespace=IdentityNamespace.METRON,
        external_id=external_id(row.get("id")),
        title=title,
        description=_description(row),
        resource_url=_url(row.get("resource_url"), "/arc/"),
        image_url=_url(row.get("image"), "/media/", image=True),
        cross_identities=_crosswalks(row, MetadataEntityKind.STORY_ARC),
        source_updated_at=_updated(row.get("modified")),
    )
