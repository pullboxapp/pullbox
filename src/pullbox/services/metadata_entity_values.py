"""Shared descriptive projection, separate from identity and catalog lifecycle."""

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.catalog_page_count import CatalogPageCount
from pullbox.core.issue_publication_date import parse_publication_date
from pullbox.models import Issue, Series
from pullbox.models.series import SeriesStatus, SeriesType
from pullbox.schemas.metadata_snapshot import MetadataValues
from pullbox.services.metadata_imprints import ensure_imprints
from pullbox.services.publisher_registry import ensure_publisher


async def apply_series_metadata_values(
    session: AsyncSession,
    series: Series,
    values: MetadataValues,
    *,
    before: MetadataValues | None = None,
) -> None:
    series.title = values.title or series.title
    series.sort_title = values.sort_title or series.sort_title
    series.description, series.year_start, series.year_end = (
        values.description,
        values.year_start,
        values.year_end,
    )
    series.cover_url = values.image_url
    # A different descriptive edit must not migrate a legacy publisher or imprint.
    parent_changed = before is None or before.publisher != values.publisher
    if parent_changed:
        series.publisher_id = (
            await ensure_publisher(session, values.publisher, current_id=series.publisher_id)
            if values.publisher
            else None
        )
    if parent_changed or before is None or before.imprint != values.imprint:
        if values.imprint:
            if series.publisher_id is None:
                raise ValueError("Set the series publisher before assigning an imprint.")
            key = (series.publisher_id, values.imprint)
            series.imprint_id = (await ensure_imprints(session, {key}))[key]
        else:
            series.imprint_id = None
    series.year_start_uncertain = values.year_start_uncertain
    series.year_end_uncertain = values.year_end_uncertain
    series.volume = values.volume
    series.volume_count = values.volume_count
    series.language = values.language
    series.country = values.country
    series.publication_frequency = values.publication_frequency
    series.color = values.color
    series.dimensions = values.dimensions
    series.paper_stock = values.paper_stock
    series.binding = values.binding
    series.publication_notes = values.publication_notes
    if values.series_type is not None:
        series.series_type = SeriesType(values.series_type)
    if values.status is not None:
        series.status = SeriesStatus(values.status)


def apply_issue_metadata_values(issue: Issue, values: MetadataValues) -> None:
    issue.title, issue.description = values.title, values.description
    issue.description_kind = values.description_kind
    issue.notes = values.notes
    issue.alternative_number = values.alternative_number
    issue.legacy_number = values.legacy_number
    issue.foc_date = values.foc_date
    issue.alternate_series = values.alternate_series
    issue.alternate_number = values.alternate_number
    issue.alternate_count = values.alternate_count
    issue.collection_title = values.collection_title
    issue.manga_volume = values.manga_volume
    issue.black_and_white = values.black_and_white
    issue.manga = values.manga
    issue.main_character_or_team = values.main_character_or_team
    issue.review = values.review
    issue.release_date, issue.store_date = values.cover_date, values.store_date
    printed = parse_publication_date(values.publication_date) if values.publication_date else None
    issue.publication_date = values.publication_date
    issue.indicia_publisher = values.indicia_publisher
    issue.publication_frequency = values.publication_frequency
    issue.publication_date_iso = printed.iso if printed else None
    issue.publication_date_precision = printed.precision if printed else None
    issue.publication_date_uncertain = printed.uncertain if printed else None
    pages = values.page_count
    issue.page_count = pages if isinstance(pages, int) else None
    issue.page_count_milli = pages.milli if isinstance(pages, CatalogPageCount) else None
    issue.page_count_uncertain = pages.uncertain if isinstance(pages, CatalogPageCount) else None
    issue.cover_url = values.image_url
    issue.content_rating = values.content_rating.label if values.content_rating else None
    issue.age_classification = values.content_rating.normalized if values.content_rating else None
