"""Public fields for reviewed monitoring decisions. No paths or provider payloads."""

from datetime import date
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, StrictBool, field_validator, model_validator

from pullbox.api.v2.contracts import Input
from pullbox.models.series_interest import SeriesInterestState

ReleaseId = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,9}$")]


class MonitoringApproval(Input):
    confirmation: str = Field(min_length=1, max_length=512)
    confirm: StrictBool

    @field_validator("confirm")
    @classmethod
    def explicit(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Explicit confirmation is required.")
        return value


class MonitoringRequest(Input):
    monitored: StrictBool


class ConfirmMonitoring(MonitoringRequest, MonitoringApproval):
    confirm_acquisition: StrictBool = False

    @model_validator(mode="after")
    def approve_resume(self) -> Self:
        if self.monitored != self.confirm_acquisition:
            raise ValueError("Confirm acquisition only when resuming monitoring.")
        return self


class MonitoringResult(BaseModel):
    series_id: int
    monitored: bool
    issue_changes: int


class MonitoringPreview(MonitoringResult):
    title: str
    reactivated: int
    eligible_now: int
    waiting_release: int
    waiting_review: int
    arc_monitored: int
    requires_acquisition_confirmation: bool
    confirmation: str


class IssueIntent(Input):
    status: Literal["wanted", "skipped"]


class ConfirmIssueIntent(IssueIntent, MonitoringApproval):
    confirm_acquisition: StrictBool = False

    @model_validator(mode="after")
    def approve_wanted(self) -> Self:
        if self.confirm_acquisition != (self.status == "wanted"):
            raise ValueError("Confirm acquisition only when marking an issue Wanted.")
        return self


class IssueIntentResult(BaseModel):
    issue_id: int
    status: Literal["wanted", "skipped"]
    manual_skip: bool


class IssueIntentPreview(IssueIntentResult):
    series_id: int
    series_title: str
    number: str
    title: str | None
    current_status: str
    current_manual_skip: bool
    series_monitored: bool
    monitored_arcs: int
    waiting_review: bool
    waiting_release: bool
    eligible_before: bool
    eligible_after: bool
    requires_acquisition_confirmation: bool
    confirmation: str


class ArcMonitoringResult(BaseModel):
    arc_id: int
    monitored: bool
    revision: int


class ArcMonitoringPreview(ArcMonitoringResult):
    title: str
    membership_count: int
    resolved_count: int
    manual_skips: int
    waiting_review: int
    waiting_release: int
    eligible_before: int
    eligible_after: int
    requires_acquisition_confirmation: bool
    confirmation: str


class WatchRequest(Input):
    window: Literal["current", "upcoming"]
    locg_issue_id: ReleaseId
    locg_series_id: ReleaseId
    library_root_id: int = Field(strict=True, ge=1, le=2**31 - 1)


class ConfirmWatch(WatchRequest, MonitoringApproval):
    confirm_acquisition: StrictBool

    @field_validator("confirm_acquisition")
    @classmethod
    def approve_watch(cls, value: bool) -> bool:
        if not value:
            raise ValueError("Confirm future acquisition to create a Watch.")
        return value


class WatchPreview(WatchRequest):
    title: str
    publisher: str
    year: int | None
    store_date: date
    library_root_name: str
    requires_acquisition_confirmation: Literal[True] = True
    confirmation: str


class WatchRecord(BaseModel):
    id: int
    state: SeriesInterestState
    locg_series_id: str
    title: str
    publisher: str
    year: int | None
    next_known_release_date: date | None
    library_root_id: int | None


class CancelWatchPreview(BaseModel):
    watch: WatchRecord
    confirmation: str
