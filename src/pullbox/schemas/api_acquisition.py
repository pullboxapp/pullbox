"""Acquisition wire types deliberately exclude private routes and raw client data."""

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, StrictBool, model_validator

from pullbox.api.v2.contracts import Input, Page
from pullbox.models.pending_match import PendingMatchStatus
from pullbox.schemas.publication import PublicationRead
from pullbox.services.submission_guard import RecoveryStatus
from pullbox.services.submission_history import RecoveryEvent

type Action = Literal["approve", "reject", "blocklist"]
type Token = Annotated[str, Field(min_length=1, max_length=128)]


class SearchOptions(Input):
    include_dc: StrictBool = False


class AcquisitionApproval(Input):
    confirmation: Token
    confirm_acquisition: StrictBool

    @model_validator(mode="after")
    def confirmed(self) -> Self:
        if not self.confirm_acquisition:
            raise ValueError("Explicit acquisition approval required")
        return self


class MatchDecision(Input):
    action: Action


class ConfirmDecision(Input):
    confirmation: Token
    confirm_acquisition: StrictBool = False
    confirm_reject: StrictBool = False
    confirm_blocklist: StrictBool = False

    @model_validator(mode="after")
    def exactly_one(self) -> Self:
        if sum([self.confirm_acquisition, self.confirm_reject, self.confirm_blocklist]) != 1:
            raise ValueError("Confirm one action")
        return self

    @property
    def action(self) -> Action:
        if self.confirm_acquisition:
            return "approve"
        return "reject" if self.confirm_reject else "blocklist"


class AcquisitionIssue(BaseModel):
    issue_id: int
    series_title: str
    issue_number_text: str
    publication: PublicationRead | None


class Release(BaseModel):
    title: str
    source: str
    protocol: str
    size_bytes: int | None
    confidence: str | None
    score: float | None = None
    reason: str | None = None
    coverage: list[str] = Field(default_factory=list)
    confirmation: Token | None = None


class SearchResults(AcquisitionIssue):
    search_log_id: int | None
    acquisition_blocked: str | None = None
    matched: list[Release]
    rejected: list[Release]
    partial: bool
    dc: Literal["not_requested", "unavailable", "complete", "partial"]


class SearchRecord(AcquisitionIssue):
    id: int
    search_type: str
    created_at: datetime
    results_found: int
    results_grabbed: int
    results_queued: int
    results_rejected: int
    results_blocklisted: int
    best_confidence: str | None


class DownloadRecord(AcquisitionIssue):
    id: int
    title: str
    state: str
    cancelled: bool = False
    client: str
    protocol: str
    size_bytes: int | None
    created_at: datetime
    updated_at: datetime
    recovery: RecoveryStatus | None
    recovery_history: list[RecoveryEvent]


class DirectRecord(BaseModel):
    id: int
    issue_id: int
    state: str
    created_at: datetime
    updated_at: datetime


class MatchPage(Page):
    status: PendingMatchStatus | None = PendingMatchStatus.PENDING


class MatchRecord(AcquisitionIssue):
    id: int
    created_at: datetime
    status: PendingMatchStatus
    title: str
    protocol: str
    size_bytes: int | None
    confidence: str
    reasons: list[str]
    recovery: bool
    download_id: int | None
    actions: list[Action]


class DecisionReview(BaseModel):
    action: Action
    effect: str
    match: MatchRecord
    confirmation: Token


class Outcome(BaseModel):
    issue_id: int
    state: str
    download_id: int | None = None
    direct_attempt_id: int | None = None
