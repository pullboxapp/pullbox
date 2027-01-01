"""Bounded operator commands for an existing issue's metadata providers."""

from datetime import date
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from pullbox.core.metadata_identity import ExternalIdentityRef, MetadataEntityKind, MetadataSource
from pullbox.schemas.metadata_identity_review import IdentityReviewRead
from pullbox.schemas.metadata_snapshot import FieldOrigin
from pullbox.schemas.metadata_sources import (
    IssueSearchResult,
    MetadataFetch,
    MetadataPage,
    ProviderIssueRead,
    SeriesPreviewQuery,
    SourceOutcome,
)
from pullbox.schemas.series_metadata_links import (
    EditionComparison,
    LocgAccess,
    SeriesLinkConfirm,
    SeriesLinkIdentity,
    SeriesLinkSource,
)


class IssueLinkCurrent(BaseModel):
    series_id: int
    series_title: str
    issue_number_text: str
    alternative_number: str | None = Field(default=None, exclude_if=lambda v: v is None)
    title: str | None
    cover_date: date | None
    page_count: int | None


class IssueLinkSource(SeriesLinkSource):
    series_external_id: str


class IssueLinksRead(BaseModel):
    number_conflict: bool = Field(default=False, exclude_if=lambda v: not v)
    can_link_locg_edition: bool = Field(default=False, exclude_if=lambda v: not v)
    current: IssueLinkCurrent
    identities: list[SeriesLinkIdentity]
    sources: list[IssueLinkSource]
    origins: list[FieldOrigin]
    can_refresh: bool
    syncing: bool


class IssueLinkQuery(SeriesPreviewQuery):
    entity_kind: ClassVar[MetadataEntityKind] = MetadataEntityKind.ISSUE


class IssueCandidatesQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: MetadataSource
    page: int = Field(default=1, ge=1, le=10000, strict=True)


class IssueLinkCandidates(MetadataFetch[MetadataPage[IssueSearchResult]]):
    edition_comparison: EditionComparison | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


class IssueLinkConfirm(SeriesLinkConfirm):
    confirm_edition: bool = Field(default=False, strict=True)


class IssueLinkPreview(BaseModel):
    edition_conflict: bool = Field(default=False, exclude_if=lambda v: not v)
    edition_support: str | None = Field(default=None, exclude_if=lambda v: v is None)
    edition_comparison: EditionComparison | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    additional_links: tuple[ExternalIdentityRef, ...] = ()
    current: IssueLinkCurrent
    candidate: ProviderIssueRead
    source_revision: int
    review: IdentityReviewRead


RATING_REVIEW_NOTICE = (
    "The provider's Content rating has no equivalent classification. "
    "Your existing rating was kept. Compare the labels in Edit metadata."
)
PRICE_REVIEW_NOTICE = (
    "Cover prices need review. Compare the verified editions in Edit metadata. "
    "Saved prices were kept."
)


class IssueRefreshRead(BaseModel):
    # Keep successful and fallback outcomes for background job summaries only.
    source_results: tuple[SourceOutcome, ...] = Field(default=(), exclude=True)
    locg_deferral: LocgAccess | None = Field(default=None, exclude=True)
    price_review: bool = Field(default=False, exclude=True)
    rating_review: bool = Field(default=False, exclude=True)
    changed_fields: frozenset[str] = Field(default_factory=frozenset, exclude=True)
    file_sync: Literal["queued", "review", "current"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    file_sync_reason: str | None = Field(default=None, exclude_if=lambda value: value is None)
    issue_id: int
    outcomes: list[SourceOutcome]
    notices: list[str] = Field(default_factory=list)
