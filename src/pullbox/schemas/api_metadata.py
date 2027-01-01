"""Public metadata queue receipts. Never serialize executor configs or raw item state."""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from pullbox.schemas.issue_file_metadata import FileMetadataChange
from pullbox.services.library_refresh import RefreshMode
from pullbox.services.metadata_enrichment import EnrichmentCatalog
from pullbox.utilities.models import JobState
from pullbox.utilities.saved_previews import Result

type Workflow = Literal["refresh", "reconcile", "synchronize"]
type RunId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
type TargetId = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
type WorkflowApproval = Annotated[str, Field(min_length=1, max_length=1024)]
type Group = Literal[
    "titles",
    "publication",
    "labels",
    "physical",
    "pages",
    "credits",
    "appearances",
    "ratings",
    "stories",
    "edition",
    "codes",
    "prices",
]


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RefreshPreview(Command):
    series_id: TargetId | None = None
    publisher_id: TargetId | None = None
    whole_library: StrictBool = False
    issue_ids: list[TargetId] | None = Field(default=None, min_length=1, max_length=100)
    owned_only: StrictBool = False
    mode: RefreshMode = RefreshMode.MISSING
    groups: list[Group] | None = Field(default=None, min_length=1, max_length=12)
    catalog: EnrichmentCatalog = EnrichmentCatalog.LOCAL_CACHED
    online_source: Literal["comicvine_api", "metron_api", "gcd_api_v2"] | None = None

    @model_validator(mode="after")
    def scope(self) -> Self:
        if (
            sum((self.series_id is not None, self.publisher_id is not None, self.whole_library))
            != 1
        ):
            raise ValueError("Choose one scope.")
        if (self.issue_ids and not self.series_id) or (self.online_source and not self.issue_ids):
            raise ValueError("Online lookups require selected issues in one series.")
        if self.online_source and self.catalog != EnrichmentCatalog.LOCAL_CACHED:
            raise ValueError("Select local and cached results for online lookups.")
        for values in (self.issue_ids, self.groups):
            if values and len(values) != len(set(values)):
                raise ValueError("Duplicate selection.")
        return self


class RefreshApproval(Command):
    confirmation: WorkflowApproval


class ReconcilePreview(Command):
    query: str = Field(default="", max_length=500)
    refresh_run: RunId | None = None

    @model_validator(mode="after")
    def one_scope(self) -> Self:
        if self.query and self.refresh_run:
            raise ValueError("Use the applied refresh or a query.")
        return self


class SyncPreview(ReconcilePreview):
    destination: Literal["both", "series", "comics"] = "both"
    reconcile_run: RunId | None = None

    @model_validator(mode="after")
    def one_handoff(self) -> Self:
        if self.reconcile_run and (self.refresh_run or self.query):
            raise ValueError("Choose one source.")
        return self


class ReviewPage(Command):
    page: int = Field(default=1, ge=1, le=2**31 - 1)
    result: Result = "all"


class ReviewDecision(ReviewPage):
    confirmation: WorkflowApproval
    selected: list[Annotated[str, Field(min_length=1, max_length=256)]] = Field(
        min_length=1, max_length=128
    )


class WriteSelection(ReviewPage):
    confirmation: WorkflowApproval
    issue_ids: list[TargetId] = Field(default_factory=list, max_length=10)
    series_ids: list[TargetId] = Field(default_factory=list, max_length=10)
    confirm_write: StrictBool

    @model_validator(mode="after")
    def approved(self) -> Self:
        if not self.confirm_write or not (self.issue_ids or self.series_ids):
            raise ValueError("Select and approve files or sidecars.")
        return self


type ControlAction = Literal["pause", "resume", "cancel"]


class MetadataControl(Command):
    action: ControlAction


class ControlApproval(MetadataControl):
    confirmation: WorkflowApproval
    confirm: StrictBool

    @model_validator(mode="after")
    def approved(self) -> Self:
        if not self.confirm:
            raise ValueError("Explicit approval required")
        return self


class MetadataRun(BaseModel):
    id: str
    workflow: Workflow
    operation: Literal["preview", "apply"]
    state: JobState
    total: int
    completed: int
    failed: int
    skipped: int
    progress_pct: float
    created_at: str | None
    started_at: str | None
    completed_at: str | None


class ControlPreview(BaseModel):
    job: MetadataRun
    action: ControlAction
    effect: str
    confirmation: str


class MetadataProposal(BaseModel):
    key: str
    field: str
    source: str
    value: str
    previous: str | None = None


class RefreshRow(BaseModel):
    series_id: int
    issue_id: int | None
    label: str
    outcome: str | None = None
    notice: str | None = None
    proposals: list[MetadataProposal] = Field(default_factory=list)


class MetadataPage[T](BaseModel):
    job: MetadataRun
    page: int
    page_size: int
    total: int
    has_more: bool
    confirmation: str | None
    items: list[T]


class RefreshReport(MetadataPage[RefreshRow]):
    mode: RefreshMode
    groups: list[str]
    catalog: EnrichmentCatalog
    applied_id: str | None
    counts: dict[str, int]


class FieldOption(BaseModel):
    source: str
    value: str | None
    selectable: bool
    also: list[str]


class FieldReview(BaseModel):
    key: str
    label: str
    protected: bool
    note: str | None
    options: list[FieldOption]


class MissingValue(BaseModel):
    key: str
    label: str
    source: str
    value: str


class ReviewRow(BaseModel):
    series_id: int | None
    issue_id: int | None
    title: str
    ready: bool
    review: bool
    applied: bool
    reason: str | None = None


class ReconciliationRow(ReviewRow):
    fields: list[FieldReview] = Field(default_factory=list)
    fills: list[MissingValue] = Field(default_factory=list)
    choices: list[str]
    decisions: list[str] = Field(default_factory=list)
    optional: bool = False
    sync: bool = False


class ReconciliationReceipt(BaseModel):
    issue_id: int
    page: int


class FolderPlan(BaseModel):
    action: str
    changes: list[str]


class SynchronizationRow(ReviewRow):
    current: bool
    status: str | None = None
    write_job: str | None = None
    changes: list[FileMetadataChange] = Field(default_factory=list)
    folders: list[FolderPlan] = Field(default_factory=list)
