"""Refresh What's New release cache from pullbox-data."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Protocol

from pullbox.config import get_settings
from pullbox.services.series_interest import (
    active_watch_series_ids,
    reconcile_tracked_watches,
    request_watch_confirmation,
)
from pullbox.services.whats_new_actions import release_series_evidence
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from pullbox.services.whats_new_data_client import PullboxDataClientError, WhatsNewDataClient
from pullbox.services.whats_new_watch_add import WatchAdd, pending_adds

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class WhatsNewReleaseClient(Protocol):
    """Subset of pullbox-data release client behavior needed for cache refresh."""

    async def get_current_week(self) -> dict[str, object]: ...

    async def get_upcoming(self) -> dict[str, object]: ...


@dataclass(frozen=True)
class WhatsNewRefreshResult:
    """Summary of a successful What's New cache refresh."""

    current_week_store_date: date
    current_week_count: int
    upcoming_week_count: int
    upcoming_release_count: int
    watch_adds: tuple[WatchAdd, ...] = ()


class WhatsNewRefreshService:
    """Fetch upstream release payloads and update the local cache."""

    def __init__(
        self,
        *,
        client: WhatsNewReleaseClient | None = None,
        cache: WhatsNewCacheService | None = None,
    ) -> None:
        self.client = client or WhatsNewDataClient()
        self.cache = cache or WhatsNewCacheService()

    async def refresh(self, session: AsyncSession) -> WhatsNewRefreshResult:
        """Refresh current-week and upcoming cache rows."""

        current_payload = await self.client.get_current_week()
        upcoming_payload = await self.client.get_upcoming()
        store_date = _payload_store_date(current_payload)

        watch_ids = (
            await active_watch_series_ids(session)
            if get_settings().metadata_whats_new_actions_enabled
            else set()
        )
        observed = datetime.now(UTC).date()
        evidence = (
            release_series_evidence(
                current_payload,
                upcoming_payload,
                series_ids=watch_ids,
                as_of=observed,
                available_as_of=date.today(),
            )
            if watch_ids
            else None
        )
        published = evidence.published_claims if evidence else {}
        if published:
            await reconcile_tracked_watches(session, published)
        await self.cache.upsert_current_week(
            session,
            store_date=store_date,
            payload=current_payload,
        )
        upcoming = await self.cache.upsert_upcoming(session, payload=upcoming_payload)
        jobs = (
            await pending_adds(session, published, observed, upcoming.fetched_at)
            if published
            else ()
        )

        if evidence:
            available = evidence.available_by_date | evidence.published
            available.difference_update(job.locg for job in jobs)
            await request_watch_confirmation(session, available)

        return WhatsNewRefreshResult(
            watch_adds=jobs,
            current_week_store_date=store_date,
            current_week_count=_count(current_payload.get("count")),
            upcoming_week_count=len(_weeks(upcoming_payload)),
            upcoming_release_count=sum(
                _count(week.get("count")) for week in _weeks(upcoming_payload)
            ),
        )


def _payload_store_date(payload: dict[str, object]) -> date:
    value = payload.get("store_date")
    if not isinstance(value, str):
        msg = "pullbox-data current-week payload did not include a store_date."
        raise PullboxDataClientError(msg)
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        msg = "pullbox-data current-week payload included an invalid store_date."
        raise PullboxDataClientError(msg, cause=exc) from exc


def _weeks(payload: dict[str, object]) -> list[dict[str, object]]:
    weeks = payload.get("weeks")
    if not isinstance(weeks, list):
        return []
    return [week for week in weeks if isinstance(week, dict)]


def _count(value: object) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    return 0
