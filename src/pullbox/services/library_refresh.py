"""Scope for field-only library refresh. Legacy runs retain their original inventory."""

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import Issue, Series
from pullbox.schemas.metadata_snapshot import MetadataValues
from pullbox.services.metadata_acceptance import (
    ISSUE_DESCRIPTIVE,
    ISSUE_SUPPLEMENTAL,
    ISSUE_WITH_APPEARANCES,
    SERIES_DESCRIPTIVE,
    SERIES_LABELS,
    missing_fields,
)
from pullbox.services.metadata_assembly import missing_metadata_value
from pullbox.services.metadata_editions import EDITION_FIELDS
from pullbox.services.metadata_entity_values import apply_issue_metadata_values
from pullbox.services.metadata_imprints import ensure_imprints
from pullbox.services.metadata_series_refresh_state import RefreshEntityState, SeriesRefreshState
from pullbox.services.publisher_registry import ensure_publisher


class RefreshMode(StrEnum):
    MISSING = "missing"
    MANAGED = "managed"

    @property
    def label(self) -> str:
        return "Missing values only" if self == self.MISSING else "Refresh existing metadata"


@dataclass(frozen=True)
class FieldGroup:
    label: str
    fields: tuple[str, ...]


GROUPS = {
    "titles": FieldGroup("Titles and summaries", ("title", "sort_title", "description")),
    "publication": FieldGroup(
        "Publication details",
        (
            "publisher",
            "imprint",
            "country",
            "language",
            "archive_format",
            "volume",
            "year_start",
            "year_end",
            "year_start_uncertain",
            "year_end_uncertain",
            "publication_notes",
            "cover_date",
            "store_date",
            "publication_date",
            "publication_frequency",
            "foc_date",
            "cover_brands",
            "indicia_publisher",
            "alternative_number",
        ),
    ),
    "labels": FieldGroup("Genres and keywords", ("genres", "keywords")),
    "physical": FieldGroup("Physical details", ("binding", "paper_stock", "color", "dimensions")),
    "pages": FieldGroup("Catalog page count", ("page_count",)),
    "credits": FieldGroup("Creator credits", ("credits",)),
    "appearances": FieldGroup("Appearances", ("characters", "teams", "locations", "universes")),
    "ratings": FieldGroup(
        "Content rating and community rating", ("content_rating", "community_rating")
    ),
    "stories": FieldGroup("Story titles", ("story_titles",)),
    "edition": FieldGroup(
        "Verified edition details", ("variant_name", "cover_type", "printing", "edition_format")
    ),
    "codes": FieldGroup("Verified edition identifiers", ("isbn", "upc", "gtin", "distributor_sku")),
    "prices": FieldGroup("Cover prices", ("prices",)),
}

_LABELS = {
    **SERIES_LABELS,
    **ISSUE_WITH_APPEARANCES,
    "archive_format": "Publication format",
    "alternative_number": "Alternative issue number",
    "foc_date": "Final order cutoff",
    "edition_format": "Edition format",
    "upc": "UPC",
    "isbn": "ISBN",
    "gtin": "GTIN",
    "distributor_sku": "Distributor SKU",
    "prices": "Cover prices",
    "year_start_uncertain": "Start year uncertain",
    "year_end_uncertain": "End year uncertain",
}


def labels(issue: bool) -> dict[str, str]:
    supported = (
        ISSUE_DESCRIPTIVE | ISSUE_SUPPLEMENTAL | EDITION_FIELDS if issue else SERIES_DESCRIPTIVE
    )
    return {
        key: (
            "Description"
            if key == "description" and not issue
            else _LABELS.get(key, key.replace("_", " ").capitalize())
        )
        for group in GROUPS.values()
        for key in group.fields
        if key in supported
    }


ISSUE_LABELS = labels(True)
SERIES_FIELD_LABELS = labels(False)


def selection(
    record: RefreshEntityState,
    parent: RefreshEntityState | None,
    allowed: frozenset[str],
    mode: RefreshMode,
    *,
    classified: bool,
    state: SeriesRefreshState | None = None,
) -> frozenset[str]:
    """Bound the read and the write. A missing claim is not replacement permission."""
    fields = allowed.intersection(ISSUE_LABELS if parent else SERIES_FIELD_LABELS)
    gaps = missing_fields(record, fields, classified=classified)
    if parent:
        if record.file_rating_protected:
            fields = fields - {"content_rating"}
        if not parent.values.publisher:
            fields = fields - {"imprint"}
        if parent.values.imprint or (state and state.series_imprint):
            gaps = gaps - {"imprint"}
        if parent.values.keywords or record.story_keywords:
            gaps = gaps - {"keywords"}
    elif record.values.imprint:
        # A different parent would reassign an existing imprint as a side effect.
        fields = fields - {"publisher"}
    if record.baseline:
        for warning in record.baseline.diagnostics:
            if warning.startswith("archive:"):
                fields = fields.difference(warning.split(":")[2:3])
    eligible = gaps & fields
    if mode == RefreshMode.MISSING or not record.baseline:
        return eligible
    for origin in record.baseline.origins:
        key = origin.field
        if (
            key in fields
            and key not in record.overrides
            and not origin.user_override
            and not origin.embedded_documents
            and (origin.managed_source or origin.provider_managed or origin.passive_release)
            and not missing_metadata_value(getattr(record.values, key))
            and getattr(record.baseline.values, key) == getattr(record.values, key)
        ):
            eligible = eligible | {key}
    return eligible


async def apply_series(
    session: AsyncSession, series: Series, values: MetadataValues, fields: set[str]
) -> None:
    if "publisher" in fields and values.publisher:
        series.publisher_id = await ensure_publisher(
            session, values.publisher, current_id=series.publisher_id
        )
    if "imprint" in fields and values.imprint:
        if series.publisher_id is None:
            raise ValueError("Set the series publisher before assigning an imprint.")
        imprint_key = (series.publisher_id, values.imprint)
        series.imprint_id = (await ensure_imprints(session, {imprint_key}))[imprint_key]
    # Ordered lists and archive format are persisted by the baseline writer.
    for key in fields & (
        SERIES_DESCRIPTIVE - {"publisher", "imprint", "archive_format", "genres", "keywords"}
    ):
        setattr(series, key, getattr(values, key))
    series.updated_at = datetime.now(UTC)


_ISSUE_COLUMNS = {
    "title": ("title",),
    "description": ("description",),
    "cover_date": ("release_date",),
    "store_date": ("store_date",),
    "page_count": ("page_count", "page_count_milli", "page_count_uncertain"),
    "content_rating": ("content_rating", "age_classification"),
    "publication_date": (
        "publication_date",
        "publication_date_iso",
        "publication_date_precision",
        "publication_date_uncertain",
    ),
    "indicia_publisher": ("indicia_publisher",),
    "publication_frequency": ("publication_frequency",),
    "alternative_number": ("alternative_number",),
    "foc_date": ("foc_date",),
}


def apply_issue(issue: Issue, values: MetadataValues, fields: set[str]) -> None:
    # Use the same compound-value conversions as issue Refresh, but never assign
    # unrelated columns (including file page counts, notes or artwork).
    proposed = Issue()
    apply_issue_metadata_values(proposed, values)
    for field in fields:
        for column in _ISSUE_COLUMNS.get(field, ()):
            setattr(issue, column, getattr(proposed, column))
    issue.updated_at = datetime.now(UTC)
