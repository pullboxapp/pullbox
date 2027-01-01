"""Public provider match reviews and explicit approval commands."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from pullbox.core.metadata_identity import ExternalIdentityRef, MetadataSource
from pullbox.schemas.issue_metadata_links import IssueLinkCurrent
from pullbox.schemas.issue_unlink import UnlinkReplacement
from pullbox.schemas.metadata_sources import ProviderIssueRead, ProviderSeriesRead
from pullbox.schemas.series_metadata_links import (
    EditionComparison,
    SeriesLinkCurrent,
    SeriesLinkIdentity,
    SeriesLinkSource,
)

type LinkKind = Literal["series", "issues", "story-arcs"]
type ReviewToken = Annotated[str, Field(min_length=1, max_length=4096)]


class ProviderSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source: MetadataSource
    query: str = Field(min_length=1, max_length=200)
    page: int = Field(default=1, ge=1, le=100, strict=True)


class ArcProviders(BaseModel):
    title: str
    identities: list[SeriesLinkIdentity]
    sources: list[SeriesLinkSource]


class ArcMatchChapter(BaseModel):
    external_id: str
    series: str
    number: str


class ArcMatch(BaseModel):
    source: MetadataSource
    external_id: str
    title: str
    publisher: str | None
    chapters: list[ArcMatchChapter]
    membership_complete: bool


class LocgMatchCard(BaseModel):
    source: Literal["locg"]
    identity_namespace: Literal["locg"]
    external_id: str
    title: str
    year_start: int | None = None
    year: int | None = None
    publisher: str | None = None
    issue_count: int | None = None
    issue_number_text: str | None = None
    page_url: str | None = None
    edition_parent_id: str | None = None
    format_label: str | None = None
    store_date: str | None = None
    price: str | None = None
    release_revision: str | None = None
    browse_editions: bool = False
    check_single: bool = False


class SeriesEditionCurrent(SeriesLinkCurrent):
    issue_id: int
    issue_number_text: str
    series_type: str
    format_label: str
    store_date: str | None


class IssueEditionCurrent(IssueLinkCurrent):
    format_label: str
    store_date: str | None


class ArcMatchCurrent(BaseModel):
    title: str


class ProviderMatchPreview(BaseModel):
    current: (
        SeriesEditionCurrent
        | IssueEditionCurrent
        | SeriesLinkCurrent
        | IssueLinkCurrent
        | ArcMatchCurrent
    )
    candidate: ProviderSeriesRead | ProviderIssueRead | ArcMatch | LocgMatchCard
    owner_local_id: int | None = None
    current_external_id: str | None = None
    additional_links: tuple[ExternalIdentityRef, ...] = ()
    edition_comparison: EditionComparison | None = None
    edition_conflict: bool = False
    edition_support: str | None = None
    confirmation: str | None


class ProviderLinkApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation: ReviewToken
    confirm_link: StrictBool
    confirm_edition: StrictBool = False

    @field_validator("confirm_link")
    @classmethod
    def approved(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Confirm the reviewed provider link.")
        return value


class ProviderLinkResult(BaseModel):
    linked: Literal[True] = True
    replayed: bool = False
    filled_fields: int = 0
    fill_skipped: bool = False
    sync_queued: Literal[False] = False


class IssueRemoval(BaseModel):
    issue_id: int
    number: str
    removed: tuple[ExternalIdentityRef, ...]
    cleared: tuple[str, ...]
    preserved: tuple[str, ...]
    replacements: tuple[UnlinkReplacement, ...]
    stories: int
    documents: tuple[str, ...]


class ProviderRemoval(BaseModel):
    removed: tuple[ExternalIdentityRef, ...]
    cleared: tuple[str, ...]
    preserved: tuple[str, ...] = ()
    replacements: tuple[UnlinkReplacement, ...] = ()
    stories: int = 0
    documents: tuple[str, ...] = ()
    issues: tuple[IssueRemoval, ...] = ()
    sidecar_count: int = 0
    chapters: int | None = None
    detaches_catalog: bool = False
    remaining: tuple[ExternalIdentityRef, ...] = ()
    cached_artwork_count: int = 0
    requires_file_write: bool
    confirmation: str


class ProviderUnlinkApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation: ReviewToken
    confirm_unlink: StrictBool
    confirm_write: StrictBool = False

    @field_validator("confirm_unlink")
    @classmethod
    def approved(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Confirm the reviewed provider removal.")
        return value


class ProviderUnlinkResult(BaseModel):
    unlinked: Literal[True] = True
