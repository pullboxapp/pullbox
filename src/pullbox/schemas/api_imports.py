"""Public import workspace data. No paths, source signatures or raw worker diagnostics."""

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, StrictBool, model_validator

from pullbox.api.v2.contracts import Input, Page
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFileStatus,
    ImportFileHandlingMode,
    ImportJobActionStatus,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.story_arc import ImportedStoryArcStatus
from pullbox.schemas.api_catalog import IssueSummary, SeriesSummary
from pullbox.schemas.api_metadata import ControlAction

type ReviewAction = Literal[
    "match_series",
    "match_file",
    "select_series",
    "select_file",
    "select_arc",
    "dismiss",
    "dismiss_file",
    "archive",
    "restore",
]
type CountMap = dict[str, int]


class ImportPage(Page):
    q: str | None = Field(default=None, min_length=1, max_length=256)
    handling: ImportFileHandlingMode | None = None
    status: ImportJobStatus | None = None


class HistoryPage(ImportPage):
    archived: bool = False


class EventPage(Page):
    after_id: int = Field(default=0, ge=0, le=2**31 - 1)
    min_level: Literal["debug", "info", "warning", "error"] | None = None


class ChildPage(Page):
    follow_up_only: bool = False


class SeriesPage(ChildPage):
    status: ImportSeriesStatus | None = None


class FilePage(ChildPage):
    series_id: int | None = Field(default=None, ge=1, le=2**31 - 1)
    status: ImportedFileStatus | None = None


class CandidatePage(Page):
    q: str | None = Field(default=None, min_length=1, max_length=256)


type MatchBlock = Literal[
    "series_identity_conflict",
    "issue_identity_conflict",
    "issue_number_conflict",
    "source_evidence_missing",
    "source_evidence_conflict",
    "owned",
    "downloading",
    "competing_file",
    "edition_binding_conflict",
    "edition_volume_conflict",
    "edition_format_conflict",
]


class MatchCandidate(BaseModel):
    eligible: bool
    blocked_reason: MatchBlock | None
    message: str | None


class SeriesCandidate(MatchCandidate):
    target_series: SeriesSummary


class IssueCandidate(MatchCandidate):
    target_issue: IssueSummary
    target_editions: list[str]


type RecoveryBlock = (
    MatchBlock
    | Literal[
        "archived",
        "job_unavailable",
        "destination_removed",
        "destination_unavailable",
        "series_unverified",
        "issue_missing",
        "file_conflict",
        "safety_review",
        "source_recheck",
        "source_changed",
    ]
)


class RecoveryReadiness(BaseModel):
    job_id: int
    series_id: int
    file_id: int
    library_series_id: int | None
    library_issue_id: int | None
    handling: ImportFileHandlingMode
    other_files_to_review: int
    source_check_required: Literal[True] = True
    ready_for_review: bool
    blocked_reason: RecoveryBlock | None
    message: str


class ImportRecord(BaseModel):
    id: int
    source_type: ImportSourceType
    handling: ImportFileHandlingMode
    status: ImportJobStatus
    control_request: ImportControlRequest
    target_library_root_id: int | None
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None
    mode: str
    progress: int | None
    progress_revision: int
    follow_up: bool
    series_counts: CountMap
    file_counts: CountMap
    story_arc_counts: CountMap
    actions: list[ReviewAction]
    controls: list[ControlAction] = Field(default_factory=list)


class ImportControlPreview(BaseModel):
    job: ImportRecord
    action: ControlAction
    effect: str
    confirmation: str


class ImportActivity(BaseModel):
    state: Literal["active", "failed", "idle"]
    job: ImportRecord | None
    queued_count: int = 0


class JobActivity(BaseModel):
    job: ImportRecord
    phase: str | None
    series_id: int | None
    file_id: int | None
    file_progress: int | None
    elapsed_seconds: int | None
    estimated_seconds_remaining: int | None
    scan_started_at: datetime | None
    scan_completed_at: datetime | None
    match_started_at: datetime | None
    match_completed_at: datetime | None
    import_started_at: datetime | None
    import_completed_at: datetime | None
    event_counts: CountMap


class ImportEvent(BaseModel):
    id: int
    job_id: int
    logged_at: datetime
    level: str
    event: str
    series_id: int | None
    file_id: int | None


class SeriesRecord(BaseModel):
    id: int
    job_id: int
    name: str
    year: int | None
    status: ImportSeriesStatus
    library_series_id: int | None
    comicvine_id: int | None
    matched_title: str | None
    catalog: str | None
    selected: bool
    file_counts: CountMap
    follow_up: bool
    actions: list[ReviewAction]


class FileRecord(BaseModel):
    id: int
    job_id: int
    series_id: int
    file_name: str
    size_bytes: int
    status: ImportedFileStatus
    issue_number_text: str | None
    matched_issue_id: int | None
    matched_issue_cv_id: int | None
    library_file_id: int | None
    conflict_group_id: int | None
    edition_reason: str | None
    editions: list[str]
    selected: bool
    follow_up: bool
    metadata_write_failed: bool
    misplaced_source: bool
    actions: list[ReviewAction]


class RegistrationOutcome(BaseModel):
    status: ImportJobActionStatus
    storage_mode: str | None
    transfer_method: str | None
    converted: bool | None
    embedded_comicinfo_updated: bool | None


class FileOutcome(BaseModel):
    file: FileRecord
    registration: RegistrationOutcome | None
    metadata_write: str | None
    follow_up_reasons: list[str]


class ArcRecord(BaseModel):
    entry_counts: CountMap
    actions: list[ReviewAction]
    id: int
    job_id: int
    name: str | None
    status: ImportedStoryArcStatus
    selected: bool
    library_story_arc_id: int | None
    follow_up: bool


class ReviewRequest(Input):
    action: ReviewAction
    arc_id: int | None = Field(default=None, strict=True, ge=1, le=2**31 - 1)
    series_id: int | None = Field(default=None, strict=True, ge=1, le=2**31 - 1)
    file_id: int | None = Field(default=None, strict=True, ge=1, le=2**31 - 1)
    library_series_id: int | None = Field(default=None, strict=True, ge=1, le=2**31 - 1)
    library_issue_id: int | None = Field(default=None, strict=True, ge=1, le=2**31 - 1)
    selected: StrictBool | None = None

    @model_validator(mode="after")
    def exact_target(self) -> Self:
        if (
            (self.series_id is not None)
            != (self.action in {"select_series", "dismiss", "match_series"})
            or (self.file_id is not None)
            != (self.action in {"select_file", "dismiss_file", "match_file"})
            or (self.library_series_id is not None) != (self.action == "match_series")
            or (self.library_issue_id is not None) != (self.action == "match_file")
            or (self.arc_id is not None) != (self.action == "select_arc")
            or (self.selected is not None)
            != (self.action in {"select_series", "select_file", "select_arc"})
        ):
            raise ValueError("Specify exactly the fields required by the selected action")
        return self


class ImportApproval(Input):
    confirmation: str = Field(min_length=1, max_length=1024)
    confirm: StrictBool

    @model_validator(mode="after")
    def approved(self) -> Self:
        if not self.confirm:
            raise ValueError("Explicit approval required")
        return self


class ConfirmReview(ReviewRequest, ImportApproval):
    pass


class FollowUpSeriesRequest(Input):
    library_series_id: int = Field(strict=True, ge=1, le=2**31 - 1)


class ConfirmFollowUpSeries(FollowUpSeriesRequest, ImportApproval):
    pass


class FollowUpIssueRequest(Input):
    library_issue_id: int = Field(strict=True, ge=1, le=2**31 - 1)


class ConfirmFollowUpIssue(FollowUpIssueRequest, ImportApproval):
    pass


class RecoveryPreview(BaseModel):
    job_id: int
    file: FileRecord
    target_series: SeriesSummary
    target_issue: IssueSummary
    handling: ImportFileHandlingMode
    target_library_root_id: int
    source_preserved: Literal[True] = True
    conversion: bool
    xml: bool
    confirmation: str


class ConfirmRecovery(FollowUpIssueRequest, ImportApproval):
    file_id: int = Field(strict=True, ge=1, le=2**31 - 1)
    confirm_files: StrictBool
    confirm_conversion: StrictBool = False
    confirm_xml: StrictBool = False

    @model_validator(mode="after")
    def files_approved(self) -> Self:
        if not self.confirm_files:
            raise ValueError("Explicit file approval required")
        return self


class ImportReview(BaseModel):
    job_id: int
    job: ImportRecord | None = None
    action: ReviewAction
    effect: str
    selected: bool | None
    affected_files: int
    series: SeriesRecord | None = None
    file: FileRecord | None = None
    arc: ArcRecord | None = None
    target_series: SeriesSummary | None = None
    target_issue: IssueSummary | None = None
    target_editions: list[str] = Field(default_factory=list)
    confirmation: str


class ImportExecution(BaseModel):
    job_id: int
    handling: ImportFileHandlingMode
    target_library_root_id: int | None
    source_preserved: bool
    series_ids: list[int]
    file_ids: list[int]
    source_bytes: int
    conversion: bool
    xml: bool
    search_on_add: bool
    requires_acquisition_confirmation: bool
    confirmation: str


class ConfirmExecution(Input):
    confirmation: str = Field(min_length=1, max_length=1024)
    file_ids: list[Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]] = Field(
        min_length=1, max_length=10000
    )
    confirm: StrictBool
    confirm_files: StrictBool
    confirm_conversion: StrictBool = False
    confirm_xml: StrictBool = False
    confirm_acquisition: StrictBool = False

    @model_validator(mode="after")
    def approved(self) -> Self:
        if (
            not self.confirm
            or not self.confirm_files
            or len(set(self.file_ids)) != len(self.file_ids)
        ):
            raise ValueError("Approve execution and each selected file exactly once")
        return self
