"""Public read models for the Pull List, cached releases and download status."""

from datetime import date as calendar_date
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from pullbox.api.v2.contracts import Page
from pullbox.core.acquisition import AcquisitionProtocol
from pullbox.models.download import DownloadState
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services.pull_list_page import PULL_LIST_SORTS
from pullbox.services.whats_new_issue_state import ReleaseIssueStatus
from pullbox.services.whats_new_listing import RELEASE_SORTS


class _Projection(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class _ListQuery(Page):
    limit: int = Field(default=25, ge=1, le=100)
    q: str = Field(default="", max_length=500)


class PullQuery(_ListQuery):
    filter: Literal["monitored", "paused", "wanted", "complete", "arcs", "review"] = "monitored"
    sort: str = Field(default="title", json_schema_extra={"enum": [*sorted(PULL_LIST_SORTS)]})

    @field_validator("sort")
    @classmethod
    def supported_sort(cls, value: str) -> str:
        if value not in PULL_LIST_SORTS:
            raise ValueError("Unsupported Pull List sort.")
        return value


class PullTotals(_Projection):
    monitored_series: int
    paused_series: int
    wanted_series: int
    total_wanted: int
    downloading_series: int
    owned_issues: int
    monitored_issues: int
    review_total: int
    arc_total: int
    review_arc_total: int
    completion_pct: int


class PullSeries(_Projection):
    series_id: int
    title: str
    year_start: int | None
    publisher: str | None
    monitored: bool
    total_issues: int
    owned_count: int
    wanted_count: int
    downloading_count: int
    searchable_count: int
    due_count: int
    review_count: int
    arc_count: int
    completion_pct: int


class PullListPage(PaginatedResponse[PullSeries]):
    summary: PullTotals


class DownloadQuery(Page):
    view: Literal["queue", "history"] = Field(
        default="queue",
        description="Saved transfers or download outcomes, excluding Post-Processing history. "
        "Does not contact download clients.",
    )


class DownloadStatus(StrEnum):
    """Transfer outcomes only, not the legacy Post-Processing states."""

    QUEUED = DownloadState.QUEUED
    SENT = DownloadState.SENT
    DOWNLOADING = DownloadState.DOWNLOADING
    FINALIZING = DownloadState.FINALIZING
    PAUSED = DownloadState.PAUSED
    RETRY_PENDING = DownloadState.RETRY_PENDING
    COMPLETED = DownloadState.COMPLETED
    FAILED = DownloadState.FAILED
    CANCELLED = "cancelled"
    CONFIRMING = "confirming"
    NEEDS_REVIEW = "needs_review"


class DownloadSummary(BaseModel):
    id: int
    series_id: int
    series_title: str
    issue_id: int
    number: str
    state: DownloadStatus
    protocol: AcquisitionProtocol
    size_bytes: int | None
    created_at: datetime
    updated_at: datetime


class ReleaseQuery(_ListQuery):
    window: Literal["current", "upcoming"] = "current"
    date: calendar_date | None = None
    publisher: str = Field(default="", max_length=255)
    sort: str = Field(default="release", json_schema_extra={"enum": [*sorted(RELEASE_SORTS)]})

    @field_validator("sort")
    @classmethod
    def supported_sort(cls, value: str) -> str:
        if value not in RELEASE_SORTS:
            raise ValueError("Unsupported release sort.")
        return value


class ReleaseCache(BaseModel):
    status: Literal["fresh", "stale", "missing"]
    fetched_at: datetime | None = None
    last_successful_refresh_at: datetime | None = None


class CachedRelease(BaseModel):
    locg_issue_id: str | None
    locg_series_id: str | None
    title: str
    display_title: str
    number: str | None
    publisher: str | None
    store_date: calendar_date | None
    price: float | None
    currency: str | None
    variant_count: int
    variant_only: bool
    binding: str | None
    printing: str | None
    series_id: int | None
    monitored: bool | None
    issue_id: int | None
    state: ReleaseIssueStatus | None


class ReleasePage(PaginatedResponse[CachedRelease]):
    window: Literal["current", "upcoming"]
    date: calendar_date | None
    weeks: list[calendar_date]
    cache: ReleaseCache
