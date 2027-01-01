"""Explicit external projections. Never serialize ORM records, snapshots or file paths wholesale."""

from datetime import date, datetime

from pydantic import BaseModel, ConfigDict

from pullbox.core.catalog_page_count import CatalogPageCount
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.models.series import IssueCatalogState, SeriesStatus
from pullbox.models.story_arc import StoryArcLifecycle
from pullbox.schemas.metadata_credits import MetadataCredits
from pullbox.schemas.metadata_issue_arcs import IssueArcList, TrackedChapter
from pullbox.schemas.metadata_issue_links import IssueWebLinks, ProviderIssueLink
from pullbox.schemas.metadata_issue_prices import IssuePriceList
from pullbox.schemas.metadata_issue_universes import IssueUniverseList
from pullbox.schemas.metadata_snapshot import ContentRating
from pullbox.schemas.publication import PublicationRead
from pullbox.schemas.series_publication_titles import SeriesPublicationTitles


class Record(BaseModel):
    id: int
    provider_ids: dict[IdentityNamespace, str]


class SeriesSummary(Record):
    title: str
    sort_title: str
    publisher: str | None
    year_start: int | None
    year_end: int | None
    status: SeriesStatus
    monitored: bool
    issue_count: int
    library_issue_count: int
    catalog_state: IssueCatalogState
    catalog_last_checked_at: datetime | None
    catalog_last_synced_at: datetime | None


class IssueSummary(Record):
    series_id: int
    series_title: str
    number: str
    title: str | None
    status: IssueStatus
    cover_date: date | None
    store_date: date | None
    catalog_page_count: int | CatalogPageCount | None


class ArcSummary(Record):
    title: str
    publisher: str | None
    lifecycle: StoryArcLifecycle
    monitored: bool
    membership_count: int
    resolved_count: int
    missing_count: int


class DecisionState(BaseModel):
    revision: str
    protected_fields: list[str]
    source_labels: dict[str, str | None]


class DescriptiveMetadata(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    description: str | None
    imprint: str | None
    genres: tuple[str, ...] | None
    keywords: tuple[str, ...] | None
    publication_notes: str | None


class SeriesMetadata(DescriptiveMetadata):
    publication_titles: SeriesPublicationTitles | None
    year_start_uncertain: bool | None
    year_end_uncertain: bool | None
    language: str | None
    country: str | None
    volume: str | None
    volume_count: int | None


class SeriesDetail(SeriesSummary, DecisionState):
    metadata: SeriesMetadata
    publication: PublicationRead


class FileSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    file_format: FileFormat
    storage_mode: LibraryFileStorageMode
    page_count: int | None


class IssueMetadata(DescriptiveMetadata):
    alternative_number: str | None
    foc_date: date | None
    publication_date: str | None
    publication_frequency: str | None
    indicia_publisher: str | None
    cover_brands: tuple[str, ...] | None
    cover_color: str | None
    interior_color: str | None
    dimensions: str | None
    paper_stock: str | None
    cover_type: str | None
    content_rating: ContentRating | None
    community_rating: str | None
    prices: IssuePriceList | None
    isbn: str | None
    upc: str | None
    gtin: str | None
    distributor_sku: str | None
    notes: str | None
    review: str | None
    credits: MetadataCredits | None
    characters: tuple[str, ...] | None
    teams: tuple[str, ...] | None
    locations: tuple[str, ...] | None
    universes: IssueUniverseList | None
    story_titles: tuple[str, ...] | None
    reprints: tuple[str, ...] | None
    story_arcs: IssueArcList | None
    web_links: IssueWebLinks | None


class IssueDetail(IssueSummary, DecisionState):
    metadata: IssueMetadata
    publication: PublicationRead
    inherited_fields: dict[str, str]
    provider_links: tuple[ProviderIssueLink, ...]
    memberships: tuple[TrackedChapter, ...]
    files: list[FileSummary]


class ArcMetadata(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    description: str | None
    sort_title: str | None
    language: str | None
    year_first_published: int | None
    year_first_published_uncertain: bool | None
    disambiguation: str | None
    arc_notes: str | None


class ArcDetail(ArcSummary, DecisionState):
    title_locked: bool
    metadata: ArcMetadata
