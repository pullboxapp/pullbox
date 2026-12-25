"""Interactive series linking and the outcome for existing library issues."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from pullbox.core.metadata_identity import ExternalIdentityRef, IdentityNamespace, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.schemas.metadata_identity_review import IdentityReviewRead, IdentityReviewReceiptRead
from pullbox.schemas.metadata_sources import ProviderSeriesRead


class SeriesLinkCurrent(BaseModel):
    title: str
    year_start: int | None
    publisher: str | None
    issue_count: int


class SeriesLinkIdentity(BaseModel):
    edition_issue_id: int | None = Field(default=None, exclude_if=lambda value: value is None)
    edition_external_id: str | None = Field(default=None, exclude_if=lambda value: value is None)
    edition_page_url: str | None = Field(default=None, exclude_if=lambda value: value is None)
    namespace: IdentityNamespace
    external_id: str
    state: IdentityVerificationState
    page_url: str | None = Field(default=None, exclude_if=lambda value: value is None)


class SeriesLinkSource(BaseModel):
    edition_only: bool = Field(default=False, exclude_if=lambda value: not value)
    source: MetadataSource | Literal["locg"]
    label: str


class SeriesLinksRead(BaseModel):
    current: SeriesLinkCurrent
    identities: list[SeriesLinkIdentity]
    sources: list[SeriesLinkSource]


class EditionFacts(BaseModel):
    year: int | None
    format_label: str | None
    store_date: date | None
    partial_store_date: str | None = Field(default=None, exclude_if=lambda v: v is None)
    page_count: int | None
    file_pages: int | None = None


class EditionComparison(BaseModel):
    library: EditionFacts
    provider: EditionFacts
    warning: str | None


class SeriesLinkPreview(BaseModel):
    edition_comparison: EditionComparison | None = Field(
        default=None, exclude_if=lambda v: v is None
    )
    additional_links: tuple[ExternalIdentityRef, ...] = ()
    current: SeriesLinkCurrent
    candidate: ProviderSeriesRead
    source_revision: int
    review: IdentityReviewRead


class SeriesLinkConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: int = Field(gt=0, lt=2**63, strict=True)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    review_revision: int = Field(gt=0, lt=2**63, strict=True)
    source_revision: int = Field(ge=0, lt=2**63, strict=True)


class IssueLinkSummary(BaseModel):
    linked: int = 0
    unmatched: int = 0
    examples: list[str] = Field(default_factory=list, max_length=5)
    unavailable: bool = False


class MetadataLinkReceipt(IdentityReviewReceiptRead):
    filled_fields: int = 0
    fill_skipped: bool = False


class SeriesLinkReceipt(MetadataLinkReceipt):
    issue_links: IssueLinkSummary | None = None
    sync_queued: bool = False


type LocgAccess = Literal["challenge", "denied", "unverified"]


class LookupFailure(BaseModel):
    issue_id: int
    number: str
    provider: str
    code: str
    message: str
    retryable: bool = False
    external_id: str | None = Field(default=None, exclude_if=lambda value: value is None)


class ProviderMatch(BaseModel):
    """A catalog candidate, never authorization to link by number."""

    issue_id: int
    number: str
    source: MetadataSource | Literal["locg"]
    external_id: str | None = None  # Old LOCG notices recorded only the number.
    parent_id: str | None = None
    linked_id: str | None = None

    @property
    def namespace(self) -> str:
        return "locg" if self.source == "locg" else self.source.identity_namespace


class SeriesSyncStatus(BaseModel):
    run_id: str
    phase: Literal["catalog", "issues", "files", "finished", "cancelled", "failed"]
    paused: bool = False
    waiting: bool = False
    wait_reason: str | None = None
    pause_error: str | None = None
    failures: list[LookupFailure] = Field(default_factory=list)
    retrying: bool = False
    can_retry: bool = False
    done: int = 0
    total: int = 0
    review: int = 0
    examples: list[str] = Field(default_factory=list)
    locg_access: LocgAccess | None = None
    # Retain progress from runs started before upcoming issues became eligible.
    locg_unreleased: int = 0
    locg_examples: list[str] = Field(default_factory=list)
    notices: list[str] = Field(default_factory=list)
    matches: list[ProviderMatch] = Field(default_factory=list)
    files_queued: bool = False
    covers_queued: int = 0
    catalog_updated: bool = False
    sidecar_outcome: Literal["updated", "current", "review", "no-folders"] | None = None
    sidecar_counts: dict[str, int] | None = None
    locg_linked_count: int = 0


class SeriesSyncAction(BaseModel):
    run_id: str = Field(pattern="^[0-9a-f]{32}$")
    action: Literal["pause", "resume", "cancel", "retry"]
