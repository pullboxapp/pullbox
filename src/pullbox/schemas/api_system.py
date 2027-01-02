"""Public Health summary. No raw check payloads."""

from datetime import datetime

from pydantic import BaseModel

from pullbox.models.health import HealthStatus
from pullbox.services.health_signals import Signal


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
