"""Bounded LOCG catalog and verified issue-address cache, never provider HTML."""

import hashlib
import json
import re
from collections.abc import Hashable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timedelta
from typing import Any

import structlog
from sqlalchemy import Text, cast, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_numbers import normalize_issue_number_text
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.models.whats_new import WhatsNewReleaseCache
from pullbox.providers.metadata.locg import (
    CATALOG_TTL,
    CatalogPage,
    CatalogPreviewError,
    CatalogSelection,
    EditionDetail,
    IssueDetails,
    Publication,
    PublicationPage,
    SeriesHit,
    SeriesPage,
    _Catalog,
)
from pullbox.services import locg_cover_holds
from pullbox.services import metadata_cache_policy as policy
from pullbox.services.locg_budget import LocgLedger
from pullbox.services.whats_new_cache_service import DEFAULT_STALE_AFTER

logger = structlog.get_logger(__name__)
_PAGE = "locg-catalog-v1"
_SEARCH = "locg-search-v1"
_DETAIL = "locg-detail-v1"
DETAIL_TTL = policy.DETAIL


def _matches(hit: Publication, number: str, external_id: str) -> bool:
    return bool(hit.slug and str(hit.id) == external_id and hit.matches_issue(number))


def release_address(
    item: dict[str, Any], parent: SeriesHit, number: str, external_id: str
) -> Publication | None:
    """A variant may identify a base URL, never its title, format or metadata."""
    series = item.get("series")
    if not isinstance(series, dict):
        return None
    ids = [
        str(value)
        for value in (series.get("locg_series_id"), item.get("locg_series_id"))
        if value is not None
    ]
    if set(ids) != {str(parent.id)}:
        return None
    match = re.fullmatch(
        r"https://leagueofcomicgeeks\.com/comic/([1-9][0-9]*)/([a-zA-Z0-9_-]{1,200})"
        r"(?:\?variant=([1-9][0-9]*))?",
        str(item.get("locg_url", "")),
    )
    if (
        not match
        or match[1] != external_id
        or (match[3] or external_id) != str(item.get("locg_issue_id"))
        or match[3] == external_id
    ):
        return None
    try:
        if normalize_issue_number_text(str(item.get("issue_number"))) != number:
            return None
        title = series.get("title") or parent.title
        if not isinstance(title, str) or not title.strip():
            return None
        hit = Publication(id=int(external_id), title=f"{title.strip()} #{number}", slug=match[2])
        return hit if _matches(hit, number, external_id) else None
    except ValueError:
        return None


def release_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Both current-week and upcoming caches can carry issue records."""
    if not isinstance(payload, dict):
        return []
    weeks = payload.get("weeks", [])
    if not isinstance(weeks, list) or len(weeks) > 100:
        return []
    rows: list[dict[str, Any]] = []
    for group in (payload, *weeks):
        items = group.get("issues") if isinstance(group, dict) else None
        if isinstance(items, list) and len(items) <= 10000:
            rows.extend(item for item in items if isinstance(item, dict))
    return rows


_lookup_generation: ContextVar[object | None] = ContextVar("locg_cache_generation", default=None)


class LocgStore(LocgLedger):
    @contextmanager
    def lookup(self) -> Iterator[None]:
        gate = policy.response_gate(self.factory.kw["bind"], "locg")
        token = _lookup_generation.set(gate.generation)
        try:
            yield
        finally:
            _lookup_generation.reset(token)

    def cleared(self) -> bool:
        generation = _lookup_generation.get()
        gate = policy.response_gate(self.factory.kw["bind"], "locg")
        return generation is not None and generation is not gate.generation

    async def has_link_catalog(self, db: AsyncSession, parent: int) -> bool:
        return (
            await db.scalar(
                select(Entry.id).where(
                    Entry.provider_name == "locg",
                    Entry.cache_kind == _PAGE,
                    Entry.cache_key == f"{parent}:0",
                    Entry.fetched_at > self.now() - CATALOG_TTL,
                )
            )
            is not None
        )

    async def _save(
        self,
        kind: str,
        key: str,
        payload: dict[str, Any],
        stamp: datetime,
        *,
        page: CatalogPage | None = None,
    ) -> None:
        gate = policy.response_gate(self.factory.kw["bind"], "locg")
        generation = gate.generation
        try:
            async with gate.lock, self.factory.begin() as db:
                if self.cleared() or generation is not gate.generation:
                    return
                insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
                # Catalogs and details retain address evidence longer than descriptive values.
                ttl = (
                    policy.lifetime("series_search", empty=not payload.get("items"))
                    if kind == _SEARCH
                    else timedelta(days=90)
                )
                fields = dict(
                    payload=payload, fetched_at=stamp, expires_at=stamp + ttl, updated_at=stamp
                )
                stmt = insert(Entry).values(
                    provider_name="locg", cache_kind=kind, cache_key=key, request={}, **fields
                )
                stored = await db.scalar(
                    stmt.on_conflict_do_update(
                        index_elements=[Entry.provider_name, Entry.cache_kind, Entry.cache_key],
                        set_=fields,
                        where=Entry.fetched_at <= stamp,
                    ).returning(Entry.id)
                )
                if stored is not None and page is not None:
                    await locg_cover_holds.supersede(db, page)
                await policy.trim(db, stamp, len(json.dumps(payload)) + 2)
        except SQLAlchemyError:
            logger.warning("locg_cache_store_failed", kind=kind)

    @staticmethod
    def _search_key(query: str, standard: bool, continuation: str = "") -> str:
        if continuation:
            return (
                "page:" + hashlib.sha256(f"{query.casefold()}:{continuation}".encode()).hexdigest()
            )
        key = hashlib.sha256(query.casefold().encode()).hexdigest()
        return ("counts:" if standard else "series:") + key

    async def _recent[T: (SeriesPage, PublicationPage)](
        self, key: str, model: type[T], *, count_hit: bool = True
    ) -> tuple[T, float] | None:
        try:
            async with self.factory() as db:
                row = await db.scalar(
                    select(Entry).where(
                        Entry.provider_name == "locg",
                        Entry.cache_kind == _SEARCH,
                        Entry.cache_key == key,
                    )
                )
                if not row:
                    return None
                left = (row.expires_at - self.now()).total_seconds()
                if not 0 < left <= CATALOG_TTL.total_seconds():
                    return None
                result = model.model_validate_json(json.dumps(row.payload))
                policy.touch(db, row, self.now())
            if count_hit:
                await self.hit()
            return result, left
        except (ValueError, TypeError, SQLAlchemyError):
            logger.warning("locg_cached_search_unavailable")
            return None

    async def search(
        self, query: str, *, standard: bool = False, count_hit: bool = True, continuation: str = ""
    ) -> tuple[SeriesPage, float] | None:
        return await self._recent(
            self._search_key(query, standard, continuation), SeriesPage, count_hit=count_hit
        )

    async def save_search(
        self, query: str, page: SeriesPage, *, standard: bool = False, continuation: str = ""
    ) -> None:
        data = page.model_dump(mode="json")
        for row, item in zip(data["items"], page.items, strict=True):
            row.update(cover_id=item.cover_id, issue_count=item.issue_count, slug=item.slug)
        await self._save(_SEARCH, self._search_key(query, standard, continuation), data, self.now())

    async def editions(self, series_id: int) -> tuple[PublicationPage, float] | None:
        return await self._recent(f"editions:{series_id}", PublicationPage)

    async def save_editions(self, page: PublicationPage) -> None:
        data = page.model_dump(mode="json")
        for row, item in zip(data["items"], page.items, strict=True):
            row.update(cover_id=item.cover_id, slug=item.slug)
        await self._save(_SEARCH, f"editions:{page.series_id}", data, self.now())

    async def pending_refresh(self, parent: int) -> str | None:
        """Only resume an unfinished manual refresh; never splice in a search catalog."""
        try:
            async with self.factory() as db:
                rows = await db.execute(
                    select(
                        Entry.payload["generation"].as_string(),
                        Entry.payload["page"]["more"].as_boolean(),
                        Entry.cache_key,
                    ).where(
                        Entry.provider_name == "locg",
                        Entry.cache_kind == _PAGE,
                        Entry.cache_key.startswith(f"{parent}:"),
                        Entry.payload["refresh"].as_boolean().is_(True),
                        Entry.fetched_at > self.now() - CATALOG_TTL,
                    )
                )
                pages = rows.all()
                first = next((g for g, _, key in pages if key == f"{parent}:0"), None)
                if first and all(more for g, more, _ in pages if g == first):
                    return str(first)
        except SQLAlchemyError:
            raise CatalogPreviewError(
                "Could not verify the saved LOCG refresh. Try again."
            ) from None
        return None

    async def save_page(
        self, page: CatalogPage, generation: str, *, refreshing: bool = False
    ) -> None:
        data = page.model_dump(mode="json")
        for row, item in zip(data["items"], page.items, strict=True):
            row.update(slug=item.slug, cover_id=item.cover_id)
        await self._save(
            _PAGE,
            f"{page.series_id}:{page.offset}",
            {"page": data, "generation": generation, "refresh": refreshing},
            self.now(),
            page=page,
        )

    async def page(
        self, parent: int, offset: int, generation: str
    ) -> tuple[CatalogPage, str, float] | None:
        try:
            async with self.factory() as db:
                row = await db.scalar(
                    select(Entry).where(
                        Entry.provider_name == "locg",
                        Entry.cache_kind == _PAGE,
                        Entry.cache_key == f"{parent}:{offset}",
                        Entry.fetched_at > self.now() - CATALOG_TTL,
                    )
                )
                if row:
                    policy.touch(db, row, self.now())
            if not row:
                return None
            left = (row.fetched_at + CATALOG_TTL - self.now()).total_seconds()
            if not 0 < left <= CATALOG_TTL.total_seconds():
                return None
            value = row.payload
            if not value or (offset and value["generation"] != generation):
                return None
            page = CatalogPage.model_validate_json(json.dumps(value["page"]))
            if (
                page.series_id == parent
                and page.offset == offset
                and isinstance(value["generation"], str)
            ):
                await self.hit()
                return page, value["generation"], left
        except (ValueError, KeyError, TypeError, SQLAlchemyError, CatalogPreviewError):
            logger.warning("locg_cached_page_unavailable")
        return None

    async def release_items(self, external_id: str) -> list[tuple[datetime, dict[str, Any]]]:
        """Only fresh What's New rows. A URL match alone is not edition evidence."""
        now = self.now()
        try:
            async with self.factory() as db:
                rows = (
                    await db.execute(
                        select(WhatsNewReleaseCache.fetched_at, WhatsNewReleaseCache.payload)
                        .where(
                            WhatsNewReleaseCache.fetched_at.between(now - DEFAULT_STALE_AFTER, now),
                            cast(WhatsNewReleaseCache.payload, Text).contains(
                                f"/comic/{external_id}/"
                            ),
                        )
                        .order_by(WhatsNewReleaseCache.fetched_at.desc())
                        .limit(4)
                    )
                ).all()
        except SQLAlchemyError:
            logger.warning("locg_cached_release_unavailable")
            return []
        # Do not silently choose one conflicting result from a truncated set.
        if len(rows) > 3:
            return []
        return [
            (checked, item)
            for checked, payload in rows
            for item in release_rows(payload)
            if str(item.get("locg_issue_id")) == external_id
        ]

    async def locator(
        self, parent: SeriesHit, number: str, external_id: str, linked: Publication | None = None
    ) -> Publication | None:
        # Only this exact, already verified ID under this parent. Never fetch an
        # address from storage; reconstruct the URL from the fixed origin and slug.
        try:
            async with self.factory() as db:
                pages = await db.scalars(
                    select(Entry.payload)
                    .where(
                        Entry.provider_name == "locg",
                        Entry.cache_kind == _PAGE,
                        Entry.cache_key.startswith(f"{parent.id}:"),
                        Entry.expires_at > self.now(),
                        cast(Entry.payload, Text).contains(external_id),
                    )
                    .order_by(Entry.fetched_at.desc())
                    .limit(8)
                )
                for payload in pages:
                    page = CatalogPage.model_validate_json(json.dumps(payload["page"]))
                    if page.series_id != parent.id:
                        continue
                    for row in page.items:
                        if str(row.id) == external_id:
                            return row if _matches(row, number, external_id) else None
                if linked and _matches(linked, number, external_id):
                    return linked
                # The last confirmed URL remains useful after its values expire.
                saved = await db.scalar(
                    select(Entry.payload).where(
                        Entry.provider_name == "locg",
                        Entry.cache_kind == _DETAIL,
                        Entry.cache_key == f"{parent.id}:{external_id}",
                        Entry.expires_at > self.now(),
                    )
                )
                if saved and saved["parent"] == parent.id:
                    address = Publication.model_validate(saved["row"])
                    return address if _matches(address, number, external_id) else None
                payloads = await db.scalars(
                    select(WhatsNewReleaseCache.payload)
                    .where(
                        cast(WhatsNewReleaseCache.payload, Text).contains(f"/comic/{external_id}/")
                    )
                    .order_by(WhatsNewReleaseCache.fetched_at.desc())
                    .limit(3)
                )
                hits = {
                    hit
                    for payload in payloads
                    for item in payload.get("issues", [])
                    if isinstance(item, dict)
                    and (hit := release_address(item, parent, number, external_id))
                }
                return hits.pop() if len(hits) == 1 else None
        except (ValueError, KeyError, TypeError, SQLAlchemyError, CatalogPreviewError):
            logger.warning("locg_address_cache_unavailable")
            return None

    async def save_detail(
        self,
        parent: int,
        hit: Publication,
        detail: IssueDetails,
        checked: datetime,
        binding: Hashable | None = None,
    ) -> None:
        await self._save(
            _DETAIL,
            f"{parent}:{hit.id}",
            {
                "parent": parent,
                "row": {**hit.model_dump(mode="json", exclude={"store_date"}), "slug": hit.slug},
                "detail": detail.model_dump(mode="json", exclude_none=True),
                "binding": hashlib.sha256(repr(binding).encode()).hexdigest()
                if binding is not None
                else None,
            },
            checked,
        )

    async def detail(
        self,
        parent: int,
        number: str,
        external_id: str,
        binding: Hashable | None = None,
        *,
        bound_only: bool = False,
    ) -> tuple[datetime, IssueDetails] | None:
        try:
            async with self.factory() as db:
                row = await db.scalar(
                    select(Entry).where(
                        Entry.provider_name == "locg",
                        Entry.cache_kind == _DETAIL,
                        Entry.cache_key == f"{parent}:{external_id}",
                        Entry.expires_at > self.now(),
                        Entry.fetched_at > self.now() - DETAIL_TTL,
                        Entry.fetched_at <= self.now(),
                    )
                )
                if row:
                    policy.touch(db, row, self.now())
                    return _validated_detail(
                        row, parent, number, external_id, binding, bound_only=bound_only
                    )
        except SQLAlchemyError:
            logger.warning("locg_cached_detail_unavailable")
        return None


def _validated_detail(
    row: Entry,
    parent: int,
    number: str,
    external_id: str,
    binding: Hashable | None,
    *,
    bound_only: bool = False,
) -> tuple[datetime, IssueDetails] | None:
    try:
        raw = row.payload["row"]
        hit: Publication
        if "local_number" in raw:
            hit = EditionDetail.model_validate(raw)
            if hit.parent_id != parent or binding is None or not row.payload["binding"]:
                return None
        else:
            hit = Publication.model_validate(raw)
        if (
            row.payload["parent"] == parent
            and (not bound_only or row.payload["binding"] is not None)
            and row.payload["binding"] in (None, hashlib.sha256(repr(binding).encode()).hexdigest())
            and _matches(hit, number, external_id)
        ):
            return row.fetched_at, IssueDetails.model_validate(row.payload["detail"])
    except (ValueError, KeyError, TypeError, CatalogPreviewError):
        logger.warning("locg_cached_detail_unavailable")
    return None


async def peek_series(
    db: AsyncSession, parent: int, title: str, now: datetime
) -> tuple[datetime, SeriesHit] | None:
    hit, _ = await series_comparison(db, parent, title, now, diagnose_expiry=False)
    return hit


async def series_comparison(
    db: AsyncSession, parent: int, title: str, now: datetime, *, diagnose_expiry: bool = True
) -> tuple[tuple[datetime, SeriesHit] | None, bool]:
    """Only report expiry if the search actually contained the linked parent ID."""
    query = " ".join(title.split())[:120].strip()
    if len(query) < 2:
        return None, False
    statement = select(Entry).where(
        Entry.provider_name == "locg",
        Entry.cache_kind == _SEARCH,
        Entry.cache_key == LocgStore._search_key(query, False),
        Entry.fetched_at <= now,
    )
    if not diagnose_expiry:
        statement = statement.where(Entry.expires_at > now, Entry.fetched_at > now - CATALOG_TTL)
    row = await db.scalar(statement)
    if row:
        try:
            page = SeriesPage.model_validate_json(json.dumps(row.payload))
            found = next((hit for hit in page.items if hit.id == parent), None)
            if found:
                if row.expires_at <= now or row.fetched_at <= now - CATALOG_TTL:
                    return None, True
                return (row.fetched_at, found), False
        except (ValueError, TypeError, CatalogPreviewError):
            pass
    return None, False


async def cached_watch_catalog(
    db: AsyncSession, parent: int, title: str, now: datetime
) -> CatalogSelection | None:
    """Reassemble one complete generation without fetching or extending its lifetime."""
    found = await peek_series(db, parent, title, now)
    if not found:
        return None
    _, hit = found
    pages = await db.scalars(
        select(Entry.payload)
        .where(
            Entry.provider_name == "locg",
            Entry.cache_kind == _PAGE,
            Entry.cache_key.startswith(f"{parent}:"),
            Entry.expires_at > now,
            Entry.fetched_at > now - CATALOG_TTL,
            Entry.fetched_at <= now,
        )
        .limit(101)
        .with_for_update(read=True)
    )
    try:
        rows = list(pages)
        if not rows or len(rows) > 100:
            return None
        catalog = _Catalog(expires=0)
        by_offset = {row["page"]["offset"]: row for row in rows}
        if len(by_offset) != len(rows):
            return None
        generation = by_offset[0]["generation"]
        if not isinstance(generation, str) or not generation:
            return None
        catalog.generation = generation
        while catalog.more:
            row = by_offset[len(catalog.ids)]
            if row["generation"] != generation:
                return None
            page = CatalogPage.model_validate_json(json.dumps(row["page"]))
            catalog.append(page, parent)
        return catalog.selection(hit)
    except (KeyError, ValueError, TypeError, CatalogPreviewError):
        return None


async def peek_details(
    db: AsyncSession,
    parent: int,
    requests: Mapping[str, tuple[str, Hashable]],
    now: datetime,
    *,
    require_binding: frozenset[str] = frozenset(),
    primary_titles: dict[str, str] | None = None,
) -> dict[str, tuple[datetime, IssueDetails]]:
    """One indexed read for a preview page. No address lookup, hit counter or fallback."""
    if not requests:
        return {}
    keys = {f"{parent}:{identifier}": identifier for identifier in requests}
    rows = await db.scalars(
        select(Entry).where(
            Entry.provider_name == "locg",
            Entry.cache_kind == _DETAIL,
            Entry.cache_key.in_(keys.keys()),
            Entry.expires_at > now,
            Entry.fetched_at > now - DETAIL_TTL,
            Entry.fetched_at <= now,
        )
    )
    results = {}
    for row in rows:
        identifier = keys[row.cache_key]
        number, binding = requests[identifier]
        if hit := _validated_detail(
            row, parent, number, identifier, binding, bound_only=identifier in require_binding
        ):
            results[identifier] = hit
            if primary_titles is not None and not row.payload["row"].get("variant_of"):
                primary_titles[identifier] = row.payload["row"]["title"]
    return results


async def peek_dates(
    db: AsyncSession, parent: int, numbers: dict[str, str], now: datetime
) -> dict[str, tuple[datetime, date]]:
    """A verified ID can supply its own date without assuming the catalog is complete."""
    rows = await _peek_publications(db, parent, set(numbers), now, fresh_only=True)
    return {
        key: (checked, item.store_date)
        for key, (checked, item) in rows.items()
        if item.store_date and item.matches_issue(numbers[key])
    }


async def missing_primary_covers(
    db: AsyncSession, parent: int, identifiers: set[str], now: datetime
) -> set[str]:
    """Retain placeholder evidence until the next catalog or address-cache expiry."""
    retained: set[str] = set()
    rows = await _peek_publications(
        db, parent, identifiers, now, fresh_only=False, retained=retained
    )
    return (retained - rows.keys()) | {
        key for key, (_, item) in rows.items() if locg_cover_holds.placeholder(item)
    }


async def _peek_publications(
    db: AsyncSession,
    parent: int,
    identifiers: set[str],
    now: datetime,
    *,
    fresh_only: bool,
    retained: set[str] | None = None,
) -> dict[str, tuple[datetime, Publication]]:
    if not identifiers:
        return {}
    first = f"{parent}:0"
    query = select(Entry).where(
        Entry.provider_name == "locg",
        Entry.cache_kind.in_([_PAGE, locg_cover_holds.KIND] if retained is not None else [_PAGE]),
        Entry.cache_key.startswith(f"{parent}:"),
        Entry.expires_at > now,
        Entry.fetched_at <= now,
    )
    if fresh_only:
        query = query.where(Entry.fetched_at > now - CATALOG_TTL)
    # Jobs inspect one issue at a time. Only decode its possible pages and the
    # first page that anchors the active generation, not every page per issue.
    if len(identifiers) == 1:
        query = query.where(
            (Entry.cache_key == first)
            | (Entry.cache_key == f"{parent}:{next(iter(identifiers))}")
            | cast(Entry.payload, Text).contains(next(iter(identifiers)))
        )
    rows = await db.scalars(query.order_by(Entry.cache_key))
    generation = None
    results: dict[str, tuple[datetime, Publication]] = {}
    seen: set[str] = set()
    for row in rows:
        if row.cache_kind == locg_cover_holds.KIND:
            key = row.cache_key.partition(":")[2]
            if retained is not None and key in identifiers:
                retained.add(key)
            continue
        try:
            if row.cache_key == first:
                generation = row.payload["generation"]
                if not isinstance(generation, str) or not generation:
                    return {}
            if not generation or row.payload["generation"] != generation:
                continue
            page = CatalogPage.model_validate_json(json.dumps(row.payload["page"]))
            if page.series_id != parent or row.cache_key != f"{parent}:{page.offset}":
                return {}
        except (ValueError, KeyError, TypeError, CatalogPreviewError):
            return {}
        for item in page.items:
            identifier = str(item.id)
            if identifier not in identifiers:
                continue
            if identifier in seen:
                results.pop(identifier, None)
            else:
                results[identifier] = row.fetched_at, item
            seen.add(identifier)
    return results
