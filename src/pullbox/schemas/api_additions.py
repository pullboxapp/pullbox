"""Source selections and decisions for API v2 Add. Never accept catalog metadata."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from pullbox.core.metadata_identity import MetadataSource
from pullbox.schemas.api_provider_links import LocgMatchCard
from pullbox.schemas.metadata_sources import SeriesPreviewQuery, StoryArcPreviewQuery

type AddKind = Literal["series", "story-arcs"]
type ProviderId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]
type IssueId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,254}$")]
type RootId = Annotated[int, Field(strict=True, gt=0, lt=2**63)]


class Destination(BaseModel):
    id: int
    name: str
    default: bool


class AddOptions(BaseModel):
    roots: list[Destination]
    series_sources: list[MetadataSource]
    arc_sources: list[MetadataSource]
    locg_enabled: bool
    search_on_add: bool
    arc_file_policy: str


class SeriesOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    library_root_id: RootId
    search: StrictBool = False
    create_folder: StrictBool = False
    create_series_json: StrictBool = False

    @model_validator(mode="after")
    def require_folder(self) -> Self:
        if self.create_series_json and not self.create_folder:
            raise ValueError("Creating series.json needs a new folder.")
        return self


class SeriesChoice(SeriesOptions, SeriesPreviewQuery):
    pass


class LocgChoice(SeriesOptions):
    source: Literal["locg"]
    query: str = Field(min_length=2, max_length=120)
    external_id: ProviderId
    edition_parent_id: ProviderId | None = None


class ArcChoice(StoryArcPreviewQuery):
    library_root_id: RootId
    search: StrictBool = False
    place_files: StrictBool = False
    ordered_issue_ids: list[IssueId] | None = Field(default=None, min_length=1, max_length=2000)
    skipped_issue_ids: list[IssueId] = Field(default_factory=list, max_length=2000)


class LocgSearch(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    query: str = Field(min_length=2, max_length=120)
    selected: ProviderId | None = None
    more_ticket: str | None = Field(default=None, pattern="^[0-9a-f]{32}$")
    offset: int = Field(default=0, ge=0, le=10000)
    limit: int = Field(default=20, ge=1, le=100)

    @model_validator(mode="after")
    def one_action(self) -> Self:
        if self.selected and self.more_ticket:
            raise ValueError("Choose one continuation.")
        return self


class LocgResults(BaseModel):
    results: list[LocgMatchCard]
    next_offset: int | None
    more_ticket: str | None
    notice: str


class PendingCatalog(BaseModel):
    parent_id: str
    checked: int
    total: int | None
    next_page: int
    wait_seconds: int


class AddIssue(BaseModel):
    external_id: str
    series_external_id: str
    series_title: str
    number: str
    title: str | None = None
    skipped: bool = False
    excluded: bool = False


class AddReview(BaseModel):
    source: MetadataSource | Literal["locg"]
    external_id: str
    title: str
    publisher: str | None = None
    year: int | None = None
    issues: list[AddIssue]
    destination: Destination
    placement_destination: Destination | None = None
    search: bool
    requires_file_write: bool
    create_series_json: bool = False
    file_policy: str | None = None
    synchronize: bool = False
    order_basis: str | None = None
    confirmation: str


class AddApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation: str = Field(min_length=1, max_length=131072)
    confirm_add: StrictBool
    confirm_write: StrictBool = False
    confirm_exclusions: StrictBool = False

    @field_validator("confirm_add")
    @classmethod
    def require_consent(cls, approved: bool) -> bool:
        if not approved:
            raise ValueError("Approve this addition.")
        return approved


class SearchApproval(AddApproval):
    confirm_search: StrictBool

    @field_validator("confirm_search")
    @classmethod
    def require_search(cls, approved: bool) -> bool:
        return cls.require_consent(approved)


class Added(BaseModel):
    id: int
    monitored: bool
    search_requested: bool
    placements_requested: bool = False
    sidecar: str | None = None
