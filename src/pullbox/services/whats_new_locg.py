"""Review LOCG-only releases through the existing Add Series catalog."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.core.publication import binding_options
from pullbox.models import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.locg import CatalogPreviewError
from pullbox.services.locg_cache import cached_watch_catalog, release_rows
from pullbox.services.series_interest import active_watches
from pullbox.services.whats_new_actions import (
    ReleaseSeriesEvidence,
    WhatsNewSelectionError,
    release_series_id,
    selectable_release_id,
)
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from pullbox.services.whats_new_editions import edition_of, primary_id, series_release
from pullbox.services.whats_new_exact_add import (
    current_release_evidence,
    lock_current_release_feeds,
)
from pullbox.services.whats_new_grab import cache_fingerprint

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.providers.metadata.locg import CatalogSelection, LocgDiscovery
    from pullbox.schemas.whats_new import WhatsNewSeriesSelection

_CHANGED = "This release or its library link changed. Reload What's New and review it again."


@dataclass(frozen=True)
class ReleaseCatalog:
    parent: int
    issue: int
    query: str
    number: str | None
    binding: str | None

    async def preview(self, reader: LocgDiscovery) -> None:
        # Reuse Add Series' search cache. The title locates candidates, never a match.
        result = await reader.search(self.query, series_only=True)
        hit = next((g.series for g in result.groups if g.series.id == self.parent), None)
        if not hit:
            raise CatalogPreviewError(
                result.notice or "LOCG did not return this series ID. Use Find & Add."
            )
        if self.binding:
            editions = await reader.search(self.query, selected=self.parent)
            if not any(
                g.publications and any(row.id == self.issue for row in g.publications.items)
                for g in editions.groups
            ):
                raise CatalogPreviewError(
                    editions.notice or "LOCG did not confirm this edition. Use Find & Add."
                )
        else:
            await reader.refresh_catalog(hit, stepwise=True, revalidate=False)

    def reviewed(self, reader: LocgDiscovery) -> CatalogSelection:
        """Recheck both identifiers from the reviewed cache, never from client fields."""
        selection = reader.selection(self.query, self.parent, self.issue if self.binding else None)
        item = next((row for row in selection.issues if row.id == self.issue), None)
        if selection.series.id != self.parent or not item:
            raise CatalogPreviewError(
                "This primary issue was not in the LOCG catalog. Use Find & Add."
            )
        if self.binding:
            book = selection.publication
            if (
                not book
                or book.id != self.issue
                or book.variant_of
                or binding_options(book.title) != {self.binding}
            ):
                raise CatalogPreviewError(
                    "LOCG did not confirm the same binding. Check the edition."
                )
        elif selection.publication or selection.volume_format or item.text != self.number:
            raise CatalogPreviewError(
                "LOCG returned a different issue number or edition. Use Find & Add."
            )
        return selection


def _target(item: dict[str, Any], evidence: ReleaseSeriesEvidence) -> ReleaseCatalog | None:
    try:
        parent = release_series_id(item)
    except WhatsNewSelectionError:
        return None
    issue = primary_id(item)
    edition = edition_of(item)
    if (
        not parent
        or not issue
        or not selectable_release_id(item)
        or not edition
        or edition.printing
        or evidence.claims.get(parent) != {}
        or any(item.get(f"{ns}_issue_id") is not None for ns in ("metron", "comicvine", "gcd"))
    ):
        return None
    series = item["series"]
    query = " ".join(series["title"].split())
    if not 2 <= len(query) <= 120 or not re.fullmatch(
        rf"https://leagueofcomicgeeks\.com/comics/series/{parent}/[a-zA-Z0-9][a-zA-Z0-9_-]{{0,199}}",
        str(series.get("locg_url") or ""),
    ):
        return None
    number = None
    if not edition.binding:
        if parent not in evidence.published or not series_release(item):
            return None
        try:
            number = normalize_issue_number_text(item["issue_number"])
        except ValueError:
            return None
    return ReleaseCatalog(int(parent), int(issue), query, number, edition.binding)


async def locg_candidates(
    session: AsyncSession, rows: list[dict[str, Any]], evidence: ReleaseSeriesEvidence
) -> dict[str, ReleaseCatalog]:
    """Only offer review. Listing the page never searches or reads a provider."""
    if not locg_enabled():
        return {}
    targets = {str(hit.issue): hit for item in rows if (hit := _target(item, evidence))}
    if not targets:
        return {}
    parents = {str(hit.parent) for hit in targets.values()}
    series = SeriesExternalIdentity
    issue = IssueExternalIdentity
    linked = set(
        await session.scalars(
            select(series.external_id).where(
                series.identity_namespace == IdentityNamespace.LOCG, series.external_id.in_(parents)
            )
        )
    )
    claimed = set(
        await session.scalars(
            select(issue.external_id).where(
                issue.identity_namespace == IdentityNamespace.LOCG,
                issue.external_id.in_(list(targets)),
            )
        )
    )
    watched = {w.source_series_id for w in await active_watches(session, parents)}
    return {
        key: hit
        for key, hit in targets.items()
        if key not in claimed
        and str(hit.parent) not in watched
        and (hit.binding or str(hit.parent) not in linked)
    }


async def review_target(
    session: AsyncSession, submitted: WhatsNewSeriesSelection, *, lock: bool = False
) -> ReleaseCatalog:
    cache = WhatsNewCacheService()
    current = await cache.get_latest_current_week(session)
    upcoming = await cache.get_upcoming(session)
    if not current or not upcoming or submitted.cache_id not in (current.id, upcoming.id):
        raise WhatsNewSelectionError(_CHANGED)
    if lock:
        await lock_current_release_feeds(session, current, upcoming)
    payload = current.payload if submitted.cache_id == current.id else upcoming.payload
    if cache_fingerprint(payload) != submitted.fingerprint:
        raise WhatsNewSelectionError(_CHANGED)
    key = str(submitted.release_id)
    rows = release_rows(payload)
    matching = [item for item in rows if selectable_release_id(item) == key]
    if len(matching) != 1:
        raise WhatsNewSelectionError(_CHANGED)
    target = (
        await locg_candidates(
            session, matching, await current_release_evidence([current, upcoming])
        )
    ).get(key)
    if not target:
        raise WhatsNewSelectionError(_CHANGED)
    for item in rows:
        if (
            (edition := edition_of(item))
            and edition.base == key
            and release_series_id(item) not in (None, str(target.parent))
        ):
            raise WhatsNewSelectionError(_CHANGED)
    return target


async def watched_selection(
    session: AsyncSession, identity: str, *, lock: bool = False
) -> CatalogSelection:
    """Watch automation may read a complete local catalog, never request one."""
    cache = WhatsNewCacheService()
    current = await cache.get_latest_current_week(session)
    upcoming = await cache.get_upcoming(session)
    if not locg_enabled() or not current or not upcoming:
        raise CatalogPreviewError(_CHANGED)
    if lock:
        await lock_current_release_feeds(session, current, upcoming)
    feeds = [current, upcoming]
    evidence = await current_release_evidence(feeds)
    if evidence.published_claims.get(identity) != {}:
        raise CatalogPreviewError(_CHANGED)
    targets = []
    for feed in feeds:
        for item in release_rows(feed.payload):
            if not series_release(item):
                continue
            try:
                parent = release_series_id(item)
            except WhatsNewSelectionError:
                continue
            if parent != identity:
                continue
            target = _target(item, evidence)
            if not target:
                raise CatalogPreviewError(_CHANGED)
            targets.append(target)
    if not targets or len({t.query for t in targets}) != 1:
        raise CatalogPreviewError(_CHANGED)
    selection = await cached_watch_catalog(
        session, int(identity), targets[0].query, datetime.now(UTC)
    )
    if not selection or selection.publication or selection.volume_format:
        raise CatalogPreviewError("A complete LOCG catalog is required.")
    numbers = {item.id: item.text for item in selection.issues}
    if any(numbers.get(t.issue) != t.number for t in targets):
        raise CatalogPreviewError("The LOCG release and catalog disagree.")
    return selection
