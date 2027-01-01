"""Public system snapshots. No raw scheduler or Health payloads."""

from datetime import datetime

from pydantic import BaseModel, Field

from pullbox.api.v2.contracts import Page
from pullbox.models.health import HealthStatus
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services.health_signals import Signal


class TaskSchedule(BaseModel):
    interval_seconds: int | None = None
    cron: dict[str, str] | None = None
    timezone: str | None = None


class SystemTask(BaseModel):
    task_id: str
    schedule: TaskSchedule
    provider: str | None
    next_run_time: datetime | None
    is_running: bool
    running_since: datetime | None
    is_queued: bool
    manual_queue_position: int | None
    overdue: bool
    last_status: str | None
    last_execution: datetime | None
    last_duration_seconds: float | None
    last_missed_at: datetime | None
    missed_count: int
    last_overlap_at: datetime | None
    overlap_count: int
    last_exclusive_block_at: datetime | None
    exclusive_block_count: int
    resume_at: datetime | None
    elapsed_seconds: float | None = None
    processed: int | None = None
    total: int | None = None
    restore_hold: bool = False


class SystemTasks(PaginatedResponse[SystemTask]):
    running: bool


class CheckPage(Page):
    subject_key: str | None = Field(default=None, min_length=1, max_length=100)


class IncidentPage(Page):
    component: str | None = None
    include_resolved: bool = True


class Observation(BaseModel):
    id: int
    component: str
    check: str | None
    is_summary: bool
    subject_key: str | None
    status: HealthStatus
    signal: Signal | None
    checked_at: datetime
    response_time_ms: float | None
    observed_at: datetime | None
    resume_at: datetime | None


class HealthOverview(BaseModel):
    status: HealthStatus
    last_checked: datetime | None
    summary: dict[HealthStatus, int]
    components: list[Observation]


class ComponentChecks(PaginatedResponse[Observation]):
    component: str
    status: HealthStatus
    summary: Observation | None


class Incident(BaseModel):
    id: int
    component: str
    check: str | None
    is_summary: bool
    subject_key: str | None
    status: HealthStatus
    first_seen_at: datetime
    last_seen_at: datetime
    resolved_at: datetime | None
    occurrence_count: int
    last_response_time_ms: float | None
