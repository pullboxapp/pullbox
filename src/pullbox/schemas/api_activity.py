"""Public activity measures. No free-text messages, filenames or executor data."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from pullbox.api.v2.contracts import Page
from pullbox.models.operation_progress import OperationProgressState, OperationProgressType
from pullbox.schemas.api_metadata import ControlAction, Workflow
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.utilities.models import JobState, JobType
from pullbox.utilities.schemas import QueueStatusResponse


class ActivityPage(Page):
    limit: int = Field(default=20, ge=1, le=100)


class HistoryPage(Page):
    status: Literal["completed", "partial", "failed", "cancelled", "rolled_back"] | None = None
    job_type: JobType | None = None


class JobSnapshot(BaseModel):
    id: str
    job_type: JobType
    state: JobState
    outcome: str
    queue_position: int | None
    series_id: int | None = None
    workflow: Workflow | None = None
    controls: list[ControlAction] = Field(default_factory=list)
    total_items: int | None
    processed_items: int
    completed_items: int
    failed_items: int
    skipped_items: int
    warning_count: int
    progress_pct: float | None
    created_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    elapsed_seconds: float | None = None
    eta_seconds: int | None = None
    wait_provider: str | None = None
    resume_at: datetime | None = None
    restore_hold: bool


class ActivityItem(BaseModel):
    id: int
    operation_type: OperationProgressType
    record_id: int | None
    task_id: str | None
    job: JobSnapshot | None
    state: OperationProgressState
    revision: int
    attention_required: bool
    current: int | None
    total: int | None
    percent: float | None
    unit: str | None
    started_at: datetime | None
    completed_at: datetime | None
    updated_at: datetime
    elapsed_seconds: float | None
    eta_seconds: int | None
    resume_at: datetime | None


class ActivityFeed(PaginatedResponse[ActivityItem]):
    active_count: int
    spinner_count: int
    attention_count: int
    refresh_after_ms: int | None


class UtilityQueue(PaginatedResponse[JobSnapshot]):
    stats: QueueStatusResponse
    scheduled: list[ActivityItem]


class ScheduledResult(BaseModel):
    task_id: str
    completed_at: datetime
    outcome: str
    duration_seconds: float | None


class UtilityHistory(PaginatedResponse[JobSnapshot]):
    scheduled: list[ScheduledResult]
