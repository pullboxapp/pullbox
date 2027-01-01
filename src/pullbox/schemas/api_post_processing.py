"""Public projections of Post-Processing progress and reviewed recovery."""

from datetime import datetime
from typing import Literal, Self

from pydantic import BaseModel, Field, StrictBool, model_validator

from pullbox.api.v2.contracts import Input, Page
from pullbox.models.download import DownloadClientType
from pullbox.schemas.api_acquisition import DownloadRecord
from pullbox.schemas.issue_file_metadata import (
    FileMetadataChange,
    FileMetadataChoices,
    FileMetadataConflict,
)

type RecoveryAction = Literal["dismiss", "finish"]
type FileAction = Literal["retry", "allow_size", "metadata"]
type ProcessingAction = RecoveryAction | FileAction


class ProcessingPage(Page):
    client: DownloadClientType | None = None
    q: str | None = Field(default=None, min_length=1, max_length=500)


class ProcessingHistoryPage(ProcessingPage):
    outcome: Literal["all", "failed", "imported"] = Field(default="all", alias="result")


class ProcessingProgress(BaseModel):
    phase: str
    started_at: datetime | None
    done_bytes: int | None = None
    total_bytes: int | None = None
    bytes_per_second: float | None = None
    eta_seconds: int | None = None


class ProcessingRecord(DownloadRecord):
    result: Literal["active", "failed", "imported"]
    completed_at: datetime | None
    imported_at: datetime | None
    progress: ProcessingProgress | None = None
    intervention_id: int | None = None
    actions: list[ProcessingAction] = Field(default_factory=list)
    dismissed: bool = False
    attention: str | None = None


class RecoveryRequest(Input):
    action: RecoveryAction


class ProcessingRequest(Input):
    action: FileAction
    choices: FileMetadataChoices = Field(default_factory=dict, max_length=22)

    @model_validator(mode="after")
    def metadata_only(self) -> Self:
        if self.action != "metadata" and self.choices:
            raise ValueError("Only metadata accepts field choices")
        return self


class RecoveryConfirmation(RecoveryRequest):
    confirmation: str = Field(min_length=1, max_length=1024)
    confirm: StrictBool

    @model_validator(mode="after")
    def explicit(self) -> Self:
        if not self.confirm:
            raise ValueError("Confirm the selected recovery")
        return self


class ProcessingConfirmation(ProcessingRequest):
    confirmation: str = Field(min_length=1, max_length=1024)
    confirm_write: StrictBool
    confirm_size: StrictBool = False

    @model_validator(mode="after")
    def explicit(self) -> Self:
        if not self.confirm_write:
            raise ValueError("Confirm the selected file action")
        return self


class ProcessingReview(BaseModel):
    action: ProcessingAction
    effect: str
    download: ProcessingRecord
    ready: bool = True
    confirmation: str | None = None
    expanded_bytes: int | None = None
    limit_bytes: int | None = None
    requires_size_approval: bool = False
    conflicts: list[FileMetadataConflict] = Field(default_factory=list)
    changes: list[FileMetadataChange] = Field(default_factory=list)


class ProcessingOutcome(BaseModel):
    download_id: int
    state: Literal["queued", "imported", "dismissed"]
    job_id: str | None = None
