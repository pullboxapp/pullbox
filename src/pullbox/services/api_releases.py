"""Cache-only release pages. Resolve local status only for the selected page."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

from pullbox.schemas.api_overviews import CachedRelease, ReleaseCache, ReleasePage, ReleaseQuery
from pullbox.services import whats_new_listing as listing
from pullbox.services.whats_new_actions import (
    WhatsNewSelectionError,
    local_release_series,
    release_series_id,
)
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from pullbox.services.whats_new_editions import edition_of, positive_id
from pullbox.services.whats_new_exact_add import current_release_evidence
from pullbox.services.whats_new_issue_state import local_release_issues
from pullbox.services.whats_new_library_matches import native_library_matches

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.whats_new import WhatsNewReleaseCache


def _day(value: object) -> date | None:
    return value if isinstance(value, date) else None


def _text(value: object) -> str | None:
    if isinstance(value, str):
        return value.strip() or None
    return None


def _series_id(row: dict[str, Any]) -> str | None:
    try:
        return release_series_id(listing.series_action_source(row))
    except WhatsNewSelectionError:
        return None


async def _items(
    db: AsyncSession,
    rows: list[dict[str, Any]],
    feed: WhatsNewReleaseCache,
) -> list[CachedRelease]:
    if not rows:
        return []
    parents = [_series_id(row) for row in rows]
    identities = {key for key in parents if key}
    owners = await local_release_series(db, identities)
    states = await local_release_issues(db, rows, owners)

    # Native series badges require corroboration across both current feeds.
    # They are never sufficient evidence for an issue or a file.
    missing = identities - owners.keys()
    cache = WhatsNewCacheService()
    feeds = []
    if missing and not cache.is_stale(feed):
        latest = await cache.get_latest_current_week(db)
        upcoming = await cache.get_upcoming(db)
        if latest and upcoming and feed.id in (latest.id, upcoming.id):
            feeds = [latest, upcoming]
    native = await native_library_matches(db, await current_release_evidence(feeds), missing)

    items = []
    for row, parent, state in zip(rows, parents, states, strict=True):
        series = (
            owners.get(parent or "")
            or (state.inferred_series if state else None)
            or native.get(parent or "")
        )
        edition = edition_of(row)
        title = _text(row.get("title")) or _text(row.get("display_title")) or ""
        currency = (_text(row.get("currency")) or "").upper()
        number = row.get("issue_number")
        items.append(
            CachedRelease(
                locg_issue_id=positive_id(row.get("locg_issue_id")),
                locg_series_id=parent,
                title=title,
                display_title=_text(row.get("display_title")) or title,
                number=str(number) if type(number) in (int, float) else _text(number),
                publisher=listing.release_publisher_label(row) or None,
                store_date=_day(row.get("store_date")),
                price=row.get("price"),
                currency=currency
                if len(currency) == 3 and currency.isascii() and currency.isalpha()
                else None,
                variant_count=row["variant_count"],
                variant_only=bool(row.get("variant_only")),
                binding=edition.binding_label if edition else None,
                printing=edition.printing if edition else None,
                series_id=series.id if series else None,
                monitored=series.monitored if series else None,
                issue_id=state.issue_id if state else None,
                state=state.state if state else None,
            )
        )
    return items


async def cached_releases(db: AsyncSession, query: ReleaseQuery) -> ReleasePage:
    cache = WhatsNewCacheService()
    if query.window == "upcoming":
        feed = await cache.get_upcoming(db)
    elif query.date is not None:
        feed = await cache.get_current_week(db, query.date)
    else:
        feed = await cache.get_latest_current_week(db)
    if not feed:
        return ReleasePage(
            **query.result([], 0).model_dump(),
            window=query.window,
            date=query.date,
            weeks=[],
            cache=ReleaseCache(status="missing"),
        )

    view = listing.payload_view(feed.payload)
    weeks = [w for w in view.get("weeks", []) if isinstance(w, dict) and _day(w.get("store_date"))]
    releases = view.get("issues", [])
    if query.window == "upcoming" and query.date:
        releases = listing.upcoming_release_list_view(
            [w for w in weeks if w["store_date"] == query.date]
        )
    filtered = listing.filter_releases(releases, q=query.q, publisher=query.publisher)
    ordered = listing.sort_releases(filtered, query.sort)
    items = await _items(db, ordered[query.offset : query.offset + query.limit], feed)
    return ReleasePage(
        **query.result(items, len(ordered)).model_dump(),
        window=query.window,
        date=feed.store_date or query.date,
        weeks=sorted({w["store_date"] for w in weeks}),
        cache=ReleaseCache(
            status="stale" if cache.is_stale(feed) else "fresh",
            fetched_at=feed.fetched_at,
            last_successful_refresh_at=feed.last_successful_refresh_at,
        ),
    )
