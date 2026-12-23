"""Publication facts offered by exact detail reads, not by search or import."""

from contextlib import suppress

from pullbox.core.catalog_page_count import parse_catalog_pages
from pullbox.core.countries import country_code
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.schemas.metadata_labels import normalize_keywords
from pullbox.schemas.metadata_snapshot import MetadataValues
from pullbox.schemas.metadata_sources import ProviderIssueRead, ProviderSeriesRead

SERIES_PUBLICATION = frozenset(
    {
        "country",
        "color",
        "dimensions",
        "paper_stock",
        "binding",
        "publication_frequency",
        "publication_notes",
        "year_start_uncertain",
        "year_end_uncertain",
        "keywords",
        "imprint",
    }
)
ISSUE_PUBLICATION = frozenset(
    {
        "publication_date",
        "indicia_publisher",
        "cover_brands",
        "publication_frequency",
        "keywords",
        "alternative_number",
        "imprint",
    }
)


def offers_publication_field(kind: MetadataEntityKind, source: MetadataSource, field: str) -> bool:
    """Don't schedule a fallback request for a fact the adapter doesn't provide."""
    if (kind is MetadataEntityKind.SERIES and field in SERIES_PUBLICATION) or (
        kind is MetadataEntityKind.ISSUE and field in ISSUE_PUBLICATION
    ):
        if field == "imprint":
            return source is MetadataSource.METRON_API
        if field == "alternative_number" and source is MetadataSource.METRON_API:
            return True
        return source.identity_namespace is IdentityNamespace.GCD
    return True


def publication_values(
    row: ProviderSeriesRead | ProviderIssueRead, fields: frozenset[str]
) -> dict[str, object]:
    choices: dict[str, object]
    if isinstance(row, ProviderSeriesRead):
        choices = {key: row.publication_choices.get(key) for key in SERIES_PUBLICATION}
    else:
        choices = {
            "alternative_number": row.alternative_number_choice,
            "publication_date": row.publication_date_choice,
        }
        if row.page_count_choice and fields & ISSUE_PUBLICATION:
            with suppress(ValueError):
                choices["page_count"] = parse_catalog_pages(row.page_count_choice)
    choices["keywords"] = row.keyword_choices
    result: dict[str, object] = {}
    for key, value in choices.items():
        if key not in fields or value is None:
            continue
        if isinstance(value, str) and (
            not value.strip() or any(ord(c) < 32 and c not in "\n\r\t" for c in value)
        ):
            continue
        if key == "country":
            if code := country_code(value):
                result[key] = code
            continue
        try:
            result[key] = (
                normalize_keywords(value)
                if key == "keywords"
                else getattr(MetadataValues.model_validate({key: value}), key)
            )
        except ValueError:
            # A malformed optional choice must not discard an otherwise verified record.
            continue
    return result
