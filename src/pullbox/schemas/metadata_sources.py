"""Versioned source policy and provider-aware discovery responses."""

import enum
from datetime import date, datetime
from typing import Annotated, ClassVar, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SecretStr,
    model_validator,
)

from pullbox.core.edition_evidence import EditionPrinting, GcdEditionSeries
from pullbox.core.featured_names import MAX_NAMES, CastKind, FeaturedNames
from pullbox.core.issue_publication_date import parse_publication_date
from pullbox.core.metadata_identity import (
    ExternalIdentityRef,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.schemas.creator import CreatorEvidence
from pullbox.schemas.metadata_credits import MetadataCredits
from pullbox.schemas.metadata_issue_universes import IssueUniverseList
from pullbox.schemas.metadata_labels import IssueLabels, IssueTextList


class MetadataDomain(enum.StrEnum):
    CORE = "core"
    ISSUES = "issues"
    ARTWORK = "artwork"
    STORY_ARCS = "story_arcs"


class SourceCapability(enum.StrEnum):
    SERIES_SEARCH = "series_search"
    SERIES_DETAILS = "series_details"
    ISSUE_LIST = "issue_list"
    RECENT_ISSUES = "recent_issues"
    ISSUE_DETAILS = "issue_details"
    CROSS_IDENTITIES = "cross_identities"
    CONDITIONAL_REFRESH = "conditional_refresh"
    OFFLINE = "offline"
    COVER_REFERENCE = "cover_reference"
    STORY_ARC_SEARCH = "story_arc_search"
    STORY_ARC_DETAILS = "story_arc_details"
    STORY_ARC_ISSUES = "story_arc_issues"


class SourceStatus(enum.StrEnum):
    OK = "ok"
    EMPTY = "empty"
    DISABLED = "disabled"
    FEATURE_DISABLED = "feature_disabled"
    NOT_IMPLEMENTED = "not_implemented"
    UNCONFIGURED = "unconfigured"
    INVALID_CONFIG = "invalid_configuration"
    AUTHENTICATION_FAILED = "authentication_failed"
    RATE_LIMITED = "rate_limited"
    TIMEOUT = "timeout"
    UNAVAILABLE = "unavailable"
    INCOMPATIBLE_RESPONSE = "incompatible_response"
    UNSUPPORTED = "unsupported"
    NOT_QUERIED = "not_queried"
    NOT_FOUND = "not_found"
    NOT_MODIFIED = "not_modified"


type EditorSource = (
    MetadataSource | Literal["locg", "series.json", "ComicInfo.xml", "MetronInfo.xml"]
)
type RatingCount = Annotated[int, Field(strict=True, ge=1, le=2147483647)]
type StructuredRows = list[dict[str, str | int | bool | None]]
type AppearanceIds = Annotated[
    tuple[Annotated[str, Field(pattern=r"^[1-9][0-9]{0,31}$")] | None, ...],
    Field(max_length=MAX_NAMES),
]


class EditorSelection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: EditorSource
    proof: str = Field(pattern=r"^[a-f0-9]{64}$")
    rating_count: RatingCount | None = Field(default=None, exclude_if=lambda v: v is None)
    resource_ids: AppearanceIds = Field(default=(), exclude_if=lambda v: not v)


class FeaturedChoice(BaseModel):
    kind: CastKind
    value: str
    selection: EditorSelection


class _ComparisonFields(BaseModel):
    label: str
    status: SourceStatus
    notice: str | None = None
    checked_at: datetime | None = None
    values: dict[str, str] = Field(default_factory=dict)
    structured: dict[str, StructuredRows] = Field(default_factory=dict, exclude_if=lambda v: not v)
    field_labels: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    proofs: dict[str, str] = Field(default_factory=dict, exclude_if=lambda v: not v)
    resource_ids: dict[str, AppearanceIds] = Field(default_factory=dict, exclude_if=lambda v: not v)
    featured_choices: tuple[FeaturedChoice, ...] = Field(default=(), exclude_if=lambda v: not v)


class ComparisonSource(_ComparisonFields):
    source: MetadataSource


class IssueComparisonRequest(BaseModel):
    locg_refresh: bool = Field(default=False, strict=True)
    model_config = ConfigDict(extra="forbid")
    locg_cursor: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class LocgPriceOption(BaseModel):
    value: str
    proof: str


class LocgPriceConfirmation(BaseModel):
    display: str
    choices: tuple[LocgPriceOption, ...]


class LocgComparisonSource(_ComparisonFields):
    # Interactive only, never a scheduler or Story Arc provider.
    source: Literal["locg"] = "locg"
    locg_cursor: str | None = Field(default=None, exclude_if=lambda value: value is None)
    price_options: LocgPriceConfirmation | None = Field(
        default=None, exclude_if=lambda v: v is None
    )


class Comparison(BaseModel):
    sources: list[ComparisonSource | LocgComparisonSource]
    can_fetch: bool


GcdCatalogFileState = Literal["matches", "changed", "missing", "unavailable", "not_checked"]


class GcdCatalogRead(BaseModel):
    file_name: str
    sha256: str
    size_bytes: int
    validated_at: datetime
    modified_at: datetime
    file_state: GcdCatalogFileState


class GcdCatalogHistory(BaseModel):
    revision: int
    current: GcdCatalogRead | None
    previous: GcdCatalogRead | None


class GcdCatalogRestore(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, lt=2**63, strict=True)
    previous_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", max_length=64)


class SourceSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    database_path: str | None = Field(default=None, min_length=1, max_length=4096)


class SourcePolicyWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, lt=2**63, strict=True)
    enabled: bool
    priority: int = Field(ge=0, le=1000, strict=True)
    domain_priorities: dict[MetadataDomain, int] = Field(default_factory=dict, max_length=4)
    settings: SourceSettings = Field(default_factory=SourceSettings)
    credential: SecretStr | None = Field(default=None, exclude=True)
    clear_credential: bool = False


class ProviderTokenCheck(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, lt=2**63, strict=True)
    credential: SecretStr | None = Field(default=None, max_length=4096, exclude=True)


class ProviderTokenHint(BaseModel):
    revision: int
    suffix: str | None = Field(max_length=5)


class LocgPriority(BaseModel):
    """Ordering only. LOCG access is configured independently of the API registry."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    priority: int = Field(ge=0, le=1000, strict=True)
    domain_priorities: dict[MetadataDomain, Annotated[int, Field(ge=0, le=1000, strict=True)]]

    def rank(self, domain: MetadataDomain) -> int:
        if domain not in (MetadataDomain.CORE, MetadataDomain.ARTWORK):
            return 1001
        return self.domain_priorities.get(domain, self.priority)


class SourcePolicyRead(BaseModel):
    source: MetadataSource
    identity_namespace: IdentityNamespace
    enabled: bool
    priority: int
    domain_priorities: dict[MetadataDomain, int]
    settings: SourceSettings
    credential_configured: bool
    revision: int
    last_tested_at: datetime | None = None
    last_success_at: datetime | None = None
    last_status: SourceStatus | None = None
    configuration_status: SourceStatus | None = None
    locg_priority: LocgPriority | None = Field(default=None, exclude_if=lambda v: v is None)
    _response_revision: int | None = None

    @property
    def cache_revision(self) -> int:
        """Only raw provider responses can span a change in presentation order."""
        return self._response_revision or self.revision

    def prefers_locg(self, domain: MetadataDomain) -> bool:
        return self.locg_priority is not None and self.locg_priority.rank(
            domain
        ) < self.domain_priorities.get(domain, self.priority)


class GcdSignInRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=0, lt=2**63, strict=True)
    username: SecretStr = Field(min_length=1, max_length=1024, exclude=True)
    password: SecretStr = Field(min_length=1, max_length=4096, exclude=True)

    def clear_credentials(self) -> None:
        self.username = SecretStr("")
        self.password = SecretStr("")


type PrioritySource = MetadataSource | Literal["locg"]


class SourcePriorityWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order: list[PrioritySource] = Field(min_length=5, max_length=6)
    revisions: dict[MetadataSource, Annotated[int, Field(ge=0, lt=2**63, strict=True)]]
    domain_orders: dict[MetadataDomain, list[PrioritySource]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def complete_orders(self) -> Self:
        sources: set[PrioritySource] = set(MetadataSource)
        if "locg" in self.order:
            sources.add("locg")
        if (
            len(self.order) != len(sources)
            or set(self.order) != sources
            or set(self.revisions) != set(MetadataSource)
        ):
            raise ValueError("Include every metadata source exactly once with its saved revision")
        for domain, order in self.domain_orders.items():
            allowed = sources.copy()
            if domain not in (MetadataDomain.CORE, MetadataDomain.ARTWORK):
                allowed.discard("locg")
            if domain is MetadataDomain.ARTWORK:
                allowed.discard(MetadataSource.GCD_LOCAL)
            # Clients predating signed artwork did not offer GCD API in this domain.
            if (
                domain is MetadataDomain.ARTWORK
                and "locg" not in sources
                and MetadataSource.GCD_API_V2 not in order
            ):
                allowed.discard(MetadataSource.GCD_API_V2)
            if len(order) != len(allowed) or set(order) != allowed:
                raise ValueError("Include every eligible source exactly once in each domain order")
        return self


class SeriesDiscoveryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=300)
    year: int | None = Field(default=None, ge=1, le=9999)
    sources: list[MetadataSource] | None = Field(default=None, min_length=1, max_length=5)
    mode: Literal["interactive", "automatic"] = "interactive"
    search_mode: Literal["preview", "full"] = "preview"
    limit_per_source: int = Field(default=20, ge=1, le=100)
    offsets: dict[MetadataSource, Annotated[int, Field(ge=0, le=10000, strict=True)]] = Field(
        default_factory=dict, max_length=5
    )

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        self.query = self.query.strip()
        if not self.query:
            raise ValueError("Enter a series title")
        if self.sources is not None and len(set(self.sources)) != len(self.sources):
            raise ValueError("Choose each source only once")
        if self.sources is not None and self.offsets.keys() - set(self.sources):
            raise ValueError("Pagination must refer to a selected source")
        if any(offset % self.limit_per_source for offset in self.offsets.values()):
            raise ValueError("Offsets must start at a source page boundary")
        return self


class ProviderSeriesRead(BaseModel):
    genres: IssueLabels | None = Field(default=None, exclude_if=lambda v: v is None)
    genre_ids: tuple[str, ...] = Field(default=(), max_length=128, exclude_if=lambda v: not v)
    # Explicit comparison only. These facts must not become automatic refresh inputs.
    keyword_choices: IssueTextList | None = Field(default=None, exclude_if=lambda v: v is None)
    publication_choices: dict[str, str | bool] = Field(
        default_factory=dict, exclude_if=lambda x: not x
    )
    source: MetadataSource
    identity_namespace: IdentityNamespace
    external_id: str
    title: str
    year_start: int | None = None
    publisher: str | None = None
    publisher_comicvine_id: int | None = Field(
        default=None, strict=True, gt=0, le=2147483647, exclude_if=lambda v: v is None
    )
    issue_count: int | None = None
    description: str | None = None
    resource_url: str | None = None
    image_url: str | None = None
    also_from: list[MetadataSource] = Field(default_factory=list)
    cross_identities: list[ExternalIdentityRef] = Field(default_factory=list)
    source_updated_at: datetime | None = None
    sort_title: str | None = None
    year_end: int | None = None
    volume: str | None = None
    series_type: str | None = None
    publication_type: str | None = Field(
        default=None, max_length=255, exclude_if=lambda v: v is None
    )
    publishing_format: str | None = Field(
        default=None, max_length=255, exclude_if=lambda v: v is None
    )
    edition_catalog: GcdEditionSeries | None = Field(default=None, exclude=True)
    status: str | None = None
    language: str | None = None


def provider_content_rating(value: object) -> str | None:
    """Ignore a malformed optional label without rejecting the rest of an issue."""
    if not isinstance(value, str) or len(value) > 128 or not value.isprintable():
        return None
    return value.strip() or None


class EditionChoices(BaseModel):
    """Comparison evidence only, deliberately not fields on MetadataValues."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    label: str | None = Field(default=None, max_length=120)
    prices: str | None = Field(default=None, max_length=512)
    isbn: str | None = Field(default=None, max_length=40)
    upc: str | None = Field(default=None, max_length=40)
    gtin: str | None = Field(default=None, max_length=14)
    gtin_from: Literal["ISBN", "UPC"] | None = None


MAX_INDEXED_CONTENTS = 256
MAX_CONTENT_VALUES = 128
ContentId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]
ContentName = Annotated[str, Field(min_length=1, max_length=255)]


class ContentKeyword(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    external_id: ContentId
    name: ContentName


class ContentAttribution(BaseModel):
    """An exact GCD credit, or an opaque role note with no claimed identity."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    role: str = Field(min_length=1, max_length=100)
    external_id: ContentId | None = None
    role_external_id: ContentId | None = None
    creator_external_id: ContentId | None = None
    name_external_id: ContentId | None = None
    creator_name: ContentName | None = None
    credit_name: ContentName | None = None
    literal_text: str | None = Field(default=None, min_length=1, max_length=4096)
    # Some indexes link a person but supply no credit, name or role authority IDs.
    linked_person_id: ContentId | None = None
    person_url: str | None = Field(default=None, max_length=2048, exclude_if=lambda v: v is None)
    portrait_url: str | None = Field(default=None, max_length=2048, exclude_if=lambda v: v is None)
    credit_scope: Literal["story", "cover", "production"] | None = None
    credited_as: ContentName | None = None
    signed_as: ContentName | None = None
    signature_external_id: ContentId | None = None
    sourced_by: ContentName | None = None
    uncertain: bool | None = None
    is_credited: bool | None = None
    is_signed: bool | None = None
    is_sourced: bool | None = None

    @model_validator(mode="after")
    def check_attribution(self) -> Self:
        if self.literal_text is not None:
            allowed = {"literal_text", "role"}
            if self.linked_person_id and self.credit_scope:
                allowed.update(("linked_person_id", "credit_scope", "person_url", "portrait_url"))
            if any(getattr(self, key) is not None for key in self.model_fields_set - allowed):
                raise ValueError("A literal credit is not a verified creator.")
        elif not all(
            (
                self.external_id,
                self.role_external_id,
                self.creator_external_id,
                self.name_external_id,
                self.creator_name,
            )
        ):
            raise ValueError("Incomplete story credit.")
        return self


class CharacterProfile(BaseModel):
    external_id: ContentId
    name: ContentName
    aliases: list[ContentName] = Field(max_length=128)
    description: str | None = Field(max_length=20000)
    resource_url: str | None = Field(max_length=2048)
    image_url: str | None = Field(max_length=2048)
    relationships: dict[str, object]


class CharacterTeamRead(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, from_attributes=True)
    external_id: ContentId
    name: ContentName
    universe_id: ContentId | None = None


class CharacterRelationRead(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True, from_attributes=True)
    relation_id: ContentId
    type_id: ContentId
    reverse: bool
    kind: ContentName
    external_id: ContentId
    name: ContentName
    disambiguation: ContentName | None = None
    notes: str | None = Field(default=None, max_length=4096)


class IndexedAppearance(BaseModel):
    """One explicit, typed link. A name alone cannot identify the entity."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    kind: Literal["characters", "teams", "locations", "universes"]
    external_id: ContentId
    resource_external_id: ContentId
    name: ContentName
    alternate_name: ContentName | None = None
    resource_url: str | None = Field(default=None, max_length=2048)
    image_url: str | None = Field(default=None, max_length=2048)
    name_external_id: ContentId | None = None
    disambiguation: ContentName | None = None
    designation: ContentName | None = None
    universe_external_id: ContentId | None = None
    role_external_id: ContentId | None = None
    role: ContentName | None = None
    notes: str | None = Field(default=None, max_length=4096)
    is_flashback: bool | None = None
    is_origin: bool | None = None
    is_death: bool | None = None
    canonical_name: ContentName | None = Field(default=None, exclude=True)
    relations: tuple[CharacterRelationRead, ...] = Field(
        default=(), exclude=True, max_length=MAX_CONTENT_VALUES
    )
    teams: tuple[CharacterTeamRead, ...] = Field(
        default=(), exclude=True, max_length=MAX_CONTENT_VALUES
    )


class IndexedArcReference(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    arc_external_id: ContentId
    name: ContentName
    disambiguation: ContentName | None = None


class IndexedReprint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    external_id: ContentId
    direction: Literal["origin", "destination"]
    related_issue_external_id: ContentId
    related_story_external_id: ContentId | None = None
    notes: str | None = Field(default=None, max_length=4096)


class IndexedContent(BaseModel):
    """A single ordered occurrence, never a replacement for the issue's own fields."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)
    cast_text: str | None = Field(default=None, max_length=4096)
    reprint_notes: str | None = Field(default=None, max_length=4096)
    arc_references: tuple[IndexedArcReference, ...] = Field(
        default=(), exclude=True, max_length=MAX_CONTENT_VALUES
    )
    reprints: tuple[IndexedReprint, ...] = Field(
        default=(), exclude=True, max_length=2 * MAX_CONTENT_VALUES
    )
    appearances: tuple[IndexedAppearance, ...] = Field(
        default=(), exclude=True, max_length=4 * MAX_CONTENT_VALUES
    )
    credits: tuple[ContentAttribution, ...] = Field(
        default=(), exclude=True, max_length=MAX_CONTENT_VALUES
    )
    genres: tuple[ContentName, ...] = Field(default=(), exclude=True, max_length=MAX_CONTENT_VALUES)
    keywords: tuple[ContentKeyword, ...] = Field(
        default=(), exclude=True, max_length=MAX_CONTENT_VALUES
    )
    external_id: str = Field(pattern=r"^[1-9][0-9]{0,18}$")
    sequence_number: int = Field(ge=0, le=2147483647)
    content_type: str = Field(min_length=1, max_length=255)
    title: str | None = Field(max_length=255)
    title_inferred: bool
    feature: str | None = Field(max_length=255)
    synopsis: str | None = Field(max_length=20000)
    first_line: str | None = Field(max_length=255)
    job_number: str | None = Field(max_length=25)
    notes: str | None = Field(max_length=20000)
    page_count_thousandths: int | None = Field(ge=0, le=9999999999)
    page_count_uncertain: bool


type Reference = Annotated[str, Field(min_length=1, max_length=2048)]


class CatalogCover(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    external_id: ContentId | None = None
    name: str = Field(min_length=1, max_length=1024)
    category: Literal[
        "open_order", "reprint", "incentive", "retailer_exclusive", "other", "artwork"
    ]
    original_group: ContentName | None = None
    resource_url: Reference | None = None
    image_url: Reference | None = None
    designation: ContentName | None = None
    ratio: ContentName | None = None
    printing: ContentName | None = None
    price: ContentName | None = None
    barcode: ContentName | None = None
    isbn: ContentName | None = Field(default=None, exclude_if=lambda v: v is None)
    sku: ContentName | None = None
    publication_date: ContentName | None = None
    artist: ContentName | None = None
    retailer: ContentName | None = None


FullUPC = Annotated[str, Field(pattern=r"^[0-9]{17}$")]


class ProviderIssueRead(BaseModel):
    # List caches omit artwork. Retain only the full codes needed to reject ambiguous matches.
    catalog_upc: FullUPC | None = Field(default=None, exclude_if=lambda v: v is None)
    alternate_upcs: tuple[FullUPC, ...] = Field(
        default=(), max_length=1000, exclude_if=lambda v: not v
    )
    creator_credits: tuple[CreatorEvidence, ...] = Field(default=(), exclude=True, max_length=4096)
    front_credits: dict[str, tuple[CreatorEvidence, ...]] = Field(
        default_factory=dict, exclude=True
    )
    alternate_covers: tuple[CatalogCover, ...] = Field(default=(), exclude=True, max_length=1000)
    universe_choices: IssueUniverseList | None = Field(default=None, exclude_if=lambda v: v is None)
    indexed_contents: tuple[IndexedContent, ...] | None = Field(
        default=None, exclude=True, max_length=MAX_INDEXED_CONTENTS
    )
    # Last verified editor comparison only, never a replacement for a fresh story index.
    story_title_choice: str | None = Field(default=None, exclude=True, max_length=255)
    resource_ids: dict[str, AppearanceIds] = Field(default_factory=dict, exclude_if=lambda v: not v)
    list_choices: dict[str, tuple[str, ...]] = Field(
        default_factory=dict, exclude_if=lambda v: not v
    )
    featured_names: FeaturedNames = Field(
        default=(), max_length=MAX_NAMES, exclude_if=lambda v: not v
    )
    edition_choices: EditionChoices | None = Field(default=None, exclude_if=lambda v: v is None)
    edition_printing: EditionPrinting | None = Field(default=None, exclude=True)
    # Only the verifier can attach a proof. Never accept one from JSON or the cache.
    _gcd_api_proof: str | None = PrivateAttr(default=None)
    credits: MetadataCredits | None = None
    source: MetadataSource
    identity_namespace: IdentityNamespace
    external_id: str
    series_external_id: str
    issue_number_text: str
    issue_number_key: str | None = None
    # Preserve the provider's complete designation for review and exact variant queries.
    gcd_number: str | None = Field(default=None, max_length=320, exclude_if=lambda v: v is None)
    title: str | None = None
    description: str | None = None
    cover_date: date | None = None
    # Corroborating evidence and editor choice, never the primary number.
    alternative_number_choice: str | None = Field(
        default=None, max_length=255, exclude_if=lambda v: v is None
    )
    notes_choice: str | None = Field(default=None, max_length=4096, exclude_if=lambda v: v is None)
    publication_date_choice: str | None = Field(
        default=None, max_length=255, exclude_if=lambda v: v is None
    )
    indicia_publisher: str | None = Field(
        default=None, max_length=255, exclude_if=lambda v: v is None
    )
    cover_brands: IssueTextList | None = Field(default=None, exclude_if=lambda v: v is None)
    keyword_choices: IssueTextList | None = Field(default=None, exclude_if=lambda v: v is None)
    publication_frequency: str | None = Field(
        default=None, max_length=255, exclude_if=lambda v: v is None
    )
    imprint: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    store_date: date | None = None
    # GCD can identify a year or month without supplying a writable Store date.
    gcd_store_date_partial: str | None = Field(
        default=None, pattern=r"^[0-9]{4}(-(0[1-9]|1[0-2]))?$", exclude_if=lambda v: v is None
    )
    gcd_store_date_unverified: bool = Field(default=False, exclude_if=lambda v: not v)
    page_count: int | None = None
    page_count_choice: str | None = Field(
        default=None, max_length=12, exclude_if=lambda v: v is None
    )
    content_rating: str | None = Field(default=None, max_length=128, exclude_if=lambda v: v is None)
    resource_url: str | None = None
    image_url: str | None = None
    cross_identities: list[ExternalIdentityRef] = Field(default_factory=list)
    source_updated_at: datetime | None = None

    @property
    def cover_date_precision(self) -> Literal["day", "month", "year", "index"] | None:
        """Keep GCD's raw sorting key for corroboration, not as a manufactured day."""
        if not self.cover_date:
            return None
        if self.source.identity_namespace != IdentityNamespace.GCD:
            return "day"
        if not self.publication_date_choice:
            return "index"
        try:
            printed = parse_publication_date(self.publication_date_choice)
        except ValueError:
            return None
        if (
            printed.uncertain
            or printed.precision == "text"
            or not printed.iso
            or not self.cover_date.isoformat().startswith(printed.iso)
        ):
            return None
        return printed.precision

    @property
    def confirmed_cover_date(self) -> date | None:
        return self.cover_date if self.cover_date_precision == "day" else None


class ProviderStoryArcRead(BaseModel):
    source: MetadataSource
    identity_namespace: IdentityNamespace
    external_id: str
    title: str
    sort_title: str | None = Field(default=None, max_length=500, exclude_if=lambda v: v is None)
    language: str | None = Field(default=None, max_length=100, exclude_if=lambda v: v is None)
    year_first_published: int | None = Field(
        default=None, strict=True, ge=1, le=9999, exclude_if=lambda v: v is None
    )
    year_first_published_uncertain: bool | None = Field(
        default=None, strict=True, exclude_if=lambda v: v is None
    )
    disambiguation: str | None = Field(default=None, max_length=255, exclude_if=lambda v: v is None)
    arc_notes: str | None = Field(default=None, max_length=20000, exclude_if=lambda v: v is None)
    description: str | None = None
    resource_url: str | None = None
    image_url: str | None = None
    cross_identities: list[ExternalIdentityRef] = Field(default_factory=list)
    source_updated_at: datetime | None = None
    publisher: str | None = None
    declared_issue_count: int | None = None
    issue_external_ids: list[str] | None = None
    membership_complete: bool = False
    order_basis: Literal["response_order"] = "response_order"
    warnings: list[str] = Field(default_factory=list)
    also_from: list[MetadataSource] = Field(default_factory=list)


class StoryArcDiscoveryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1, max_length=200)
    sources: list[MetadataSource] | None = Field(default=None, min_length=1, max_length=5)
    mode: Literal["interactive", "automatic"] = "interactive"
    pages: dict[MetadataSource, Annotated[int, Field(ge=1, le=100, strict=True)]] = Field(
        default_factory=dict, max_length=5
    )

    @model_validator(mode="after")
    def validate_selection(self) -> Self:
        self.query = self.query.strip()
        if not self.query:
            raise ValueError("Enter a story arc title")
        if self.sources is not None and len(set(self.sources)) != len(self.sources):
            raise ValueError("Choose each source only once")
        if self.sources is not None and self.pages.keys() - set(self.sources):
            raise ValueError("Pagination must refer to a selected source")
        return self


class MetadataPage[T](BaseModel):
    results: list[T]
    total: int
    next_page: int | None = None
    truncated: bool = False
    # Provider publication order is not a reviewed story-arc reading order.
    order_is_reading_order: bool = False


class MetadataFetch[T](BaseModel):
    status: SourceStatus
    data: T | None = None
    validator: str | None = None
    retry_after_seconds: int | None = None


class RecentIssueWindow(BaseModel):
    """One bounded slice, never evidence of complete series membership."""

    model_config = ConfigDict(extra="forbid")
    results: list[ProviderIssueRead] = Field(max_length=100)
    matched_total: int = Field(
        ge=0,
        le=1_000_000_000,
        strict=True,
        description="Count matching this query, not proof of complete series membership.",
    )
    scope: Literal["recent_publication", "modified_since"]
    since: datetime | None = None
    truncated: bool = Field(strict=True)
    full_catalog: Literal[False] = False
    source_updated_at: datetime | None = None


class SeriesPreviewQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entity_kind: ClassVar[MetadataEntityKind] = MetadataEntityKind.SERIES
    source: MetadataSource
    external_id: str = Field(min_length=1, max_length=255, strict=True)

    @model_validator(mode="after")
    def canonical_identity(self) -> Self:
        self.external_id = ExternalIdentityRef(
            self.source.identity_namespace, self.entity_kind, self.external_id
        ).external_id
        if (
            self.source.identity_namespace is IdentityNamespace.COMICVINE
            and int(self.external_id) >= 2**63
        ):
            raise ValueError("ComicVine identity exceeds the supported range")
        return self


class SeriesAddPreviewQuery(SeriesPreviewQuery):
    library_root_id: int | None = Field(default=None, gt=0, lt=2**63, strict=True)
    revalidate: bool = Field(default=False, strict=True)


class SeriesIssuePageQuery(SeriesPreviewQuery):
    page: int = Field(default=1, ge=1, le=10000, strict=True)
    source_revision: int = Field(ge=0, lt=2**63, strict=True)


class SeriesIssuePageRead(MetadataFetch[MetadataPage[ProviderIssueRead]]):
    series_cover_url: str | None = None


class CatalogExcludedIssue(BaseModel):
    """An exact provider entry explicitly left out, never an issue identity claim."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal[MetadataSource.GCD_LOCAL]
    series_external_id: str = Field(min_length=1, max_length=255)
    external_id: str = Field(min_length=1, max_length=255)
    issue_number_text: str = Field(max_length=100)


class CatalogReviewRead(BaseModel):
    token: str
    total: int
    supported_count: int
    excluded: tuple[CatalogExcludedIssue, ...]


class SeriesPreviewRead(BaseModel):
    source: MetadataSource
    external_id: str
    source_revision: int
    series: MetadataFetch[ProviderSeriesRead]
    issues: MetadataFetch[MetadataPage[ProviderIssueRead]]
    folder_preview: str | None = None
    catalog_review: CatalogReviewRead | None = None


class StoryArcPreviewQuery(SeriesPreviewQuery):
    entity_kind: ClassVar[MetadataEntityKind] = MetadataEntityKind.STORY_ARC


class StoryArcIssuePageQuery(StoryArcPreviewQuery):
    page: int = Field(default=1, ge=1, le=50, strict=True)
    source_revision: int = Field(ge=0, lt=2**63, strict=True)


class StoryArcPreviewRead(BaseModel):
    source: MetadataSource
    external_id: str
    source_revision: int
    arc: MetadataFetch[ProviderStoryArcRead]
    issues: MetadataFetch[MetadataPage[ProviderIssueRead]]


class SourceOutcome(BaseModel):
    source: MetadataSource
    status: SourceStatus
    timeout_phase: Literal["connect", "read", "local"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    total: int | None = None
    next_offset: int | None = None
    retry_after_seconds: int | None = None
    rejected_results: int = 0
    truncated: bool = False


class SeriesDiscoveryRead(BaseModel):
    results: list[ProviderSeriesRead]
    sources: list[SourceOutcome]


class SeriesSearchResult(ProviderSeriesRead):
    page_url: str | None = None


class IssueSearchResult(ProviderIssueRead):
    page_url: str | None = None


class SeriesSearchResponse(BaseModel):
    results: list[SeriesSearchResult]
    sources: list[SourceOutcome]
    access_notices: dict[MetadataSource, str]


class StoryArcSourceOutcome(SourceOutcome):
    next_page: int | None = None


class StoryArcDiscoveryRead(BaseModel):
    results: list[ProviderStoryArcRead]
    sources: list[StoryArcSourceOutcome]


class SourceAccountRead(BaseModel):
    status: SourceStatus | None
    retry_at: datetime | None
    probe_until: datetime | None


class DeferredMetadataRead(BaseModel):
    id: int
    series_id: int
    series_title: str
    source: str
    task_id: Literal["refresh_metadata", "sync_new_issues"]
    state: Literal["ready", "waiting", "authentication_required", "source_disabled"]
    retry_at: datetime | None


class SourceAccessRead(SourcePolicyRead):
    capabilities: list[SourceCapability]
    availability: SourceStatus | None = None


class QuotaWindow(BaseModel):
    limit: int = Field(gt=0, le=1_000_000)
    remaining: int = Field(ge=0, le=1_000_000)
    reset_at: AwareDatetime


class MetronQuota(BaseModel):
    burst: QuotaWindow | None = None
    daily: QuotaWindow | None = None


class SourceDescriptor(SourceAccessRead):
    quota: MetronQuota | None = Field(default=None, exclude_if=lambda value: value is None)
    account: SourceAccountRead | None = None
    deferred_series: int = 0
    deferred_work: int = 0


class SourceTestRead(BaseModel):
    outcome: SourceOutcome
    recorded: bool
