"""Read GCD cover variants separately from the library issue catalog."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from copy import copy
from typing import TYPE_CHECKING

import structlog
from sqlalchemy import delete, select

from pullbox.config import get_settings
from pullbox.core.issue_barcodes import exact_cover_code
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, MetadataSourceConfig
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.gcd_api_v2 import GcdApiV2Source, GcdVariant
from pullbox.schemas.metadata_sources import (
    MetadataFetch,
    MetadataPage,
    SourceCapability,
    SourceStatus,
)
from pullbox.services.metadata_cover_listings import save_cover_listings
from pullbox.services.metadata_discovery import MetadataSourceError, MetadataSourceRegistry
from pullbox.services.metadata_read_cache import search_key, source_read_cache
from pullbox.services.metadata_source_reads import PAGE_SIZE, _read
from pullbox.services.metadata_sources import load_source_runtime
from pullbox.services.metadata_writer_identity import metadata_write_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.metadata_sources import CatalogCover, ProviderIssueRead
    from pullbox.services.metadata_discovery import MetadataSourceAdapter
    from pullbox.services.metadata_series_refresh_state import SeriesRefreshState

API = MetadataSource.GCD_API_V2
_LIST = SourceCapability.ISSUE_LIST
_MODEL = MetadataFetch[MetadataPage[GcdVariant]]
_MAX_PAGES = 50
logger = structlog.get_logger(__name__)


async def forget_catalog(db: AsyncSession, series: str) -> None:
    await db.execute(
        delete(Entry)
        .where(
            Entry.provider_name == API.value,
            Entry.cache_kind == "source-read-v1",
            Entry.request["operation"].as_string() == _LIST.value,
            Entry.request["external_id"].as_string().startswith(f"variants:{series}:"),
        )
        .execution_options(synchronize_session=False)
    )


async def registry_for_gcd(db: AsyncSession) -> MetadataSourceRegistry:
    enabled = get_settings().metadata_gcd_api_v2_enabled
    return MetadataSourceRegistry(
        await load_source_runtime(db, gcd_api_enabled=enabled, sources=frozenset({API})),
        gcd_api_enabled=enabled,
        read_cache=source_read_cache(db),
    )


def _catalog_key(series: str, number: str | None) -> str:
    return f"variants:{series}:" + (search_key(number) if number is not None else "all")


async def _page(
    reader: MetadataSourceRegistry,
    series: str,
    number: str | None,
    page: int,
    deadline: float,
    cached_only: bool,
) -> MetadataPage[GcdVariant] | None:
    key = _catalog_key(series, number)

    async def operation(
        adapter: MetadataSourceAdapter, _validator: str | None
    ) -> MetadataFetch[MetadataPage[GcdVariant]]:
        if not isinstance(adapter, GcdApiV2Source):
            raise MetadataSourceError(SourceStatus.UNSUPPORTED)
        return await adapter.variant_page(series, number, page)

    def validate(data: MetadataPage[GcdVariant]) -> None:
        remaining = data.total - (page - 1) * PAGE_SIZE
        if (
            remaining < 0
            or data.truncated
            or len(data.results) != min(PAGE_SIZE, remaining)
            or data.next_page != (page + 1 if remaining > PAGE_SIZE else None)
            or len({item.external_id for item in data.results}) != len(data.results)
            or any(
                item.series_id != series or item.external_id == item.base_id
                for item in data.results
            )
        ):
            raise ValueError("Invalid GCD variant page")

    if cached_only:
        if not reader.read_cache:
            return None
        data = await reader.read_cache.peek_list_page(
            API, reader.runtime[API].policy.cache_revision, key, page, _MODEL
        )
        if data is not None:
            try:
                validate(data)
            except ValueError:
                return None
        return data
    result = await _read(
        reader,
        API,
        _LIST,
        operation,
        validate,
        None,
        deadline=deadline,
        cache_identity=(key, page),
        model=_MODEL,
    )
    if result.status != SourceStatus.OK:
        logger.info(
            "gcd_variant_page_unavailable", series=series, page=page, status=result.status.value
        )
        return None
    return result.data


async def _catalog(
    reader: MetadataSourceRegistry,
    series: str,
    number: str | None = None,
    *,
    cached_only: bool = False,
) -> list[GcdVariant] | None:
    # Even when revalidating base issue metadata, variants have their own daily cadence.
    reader = copy(reader)
    reader.revalidate_reads = False
    deadline = asyncio.get_running_loop().time() + reader.total_timeout
    items: dict[str, GcdVariant] = {}
    total = None

    async def inconsistent() -> None:
        logger.warning("gcd_variant_pages_disagree", series=series)
        if reader.read_cache:
            await reader.read_cache.discard_issue_list(
                API, reader.runtime[API].policy.cache_revision, _catalog_key(series, number)
            )

    for page in range(1, _MAX_PAGES + 1):
        result = await _page(reader, series, number, page, deadline, cached_only)
        if result is None:
            return None
        if total is not None and result.total != total:
            await inconsistent()
            return None
        total = result.total
        if total > PAGE_SIZE * _MAX_PAGES:
            return None
        for item in result.results:
            if item.external_id in items:
                await inconsistent()
                return None
            items[item.external_id] = item
        if result.next_page is None:
            if len(items) != total or any(item.base_id in items for item in items.values()):
                await inconsistent()
                return None
            return list(items.values())
    return None


async def cached_variant_codes(
    reader: MetadataSourceRegistry, series: str
) -> tuple[str, ...] | None:
    if reader.source_availability(API, _LIST) is not None:
        return None
    rows = await _catalog(reader, series, cached_only=True)
    if rows is None:
        return None
    return tuple(code for row in rows if (code := exact_cover_code(row.barcode)))


async def cached_cover_family(
    reader: MetadataSourceRegistry, series: str, base: str, number: str
) -> ProviderIssueRead | None:
    """Cross-reference proof may use complete cached GCD data, never trigger API fan-out."""
    if (
        not reader.read_cache
        or reader.source_availability(API, _LIST) is not None
        or reader.source_availability(API, SourceCapability.ISSUE_DETAILS) is not None
    ):
        return None
    hit = await reader.read_cache.peek_issue(API, reader.runtime[API].policy.cache_revision, base)
    if not hit:
        return None
    rows = await _catalog(reader, series, cached_only=True)
    if rows is None:
        rows = await _catalog(reader, series, hit[1].gcd_number or number, cached_only=True)
    if rows is None:
        return None
    return hit[1].model_copy(
        update={"alternate_covers": tuple(v.listing() for v in rows if v.base_id == base)}
    )


async def issue_variants(
    reader: MetadataSourceRegistry, before: SeriesRefreshState, profiles: list[ProviderIssueRead]
) -> tuple[GcdVariant, ...]:
    if reader.source_availability(API, _LIST) is not None:
        return ()
    member = before.issues[0]
    series = next(
        (x.external_id for x in before.series.identities if x.namespace == IdentityNamespace.GCD),
        None,
    )
    base = next(
        (x.external_id for x in member.identities if x.namespace == IdentityNamespace.GCD), None
    )
    if not series or not base:
        return ()
    rows = await _catalog(reader, series, cached_only=True)
    if rows is None:
        number = next(
            (
                p.gcd_number or p.issue_number_text
                for p in profiles
                if p.identity_namespace == IdentityNamespace.GCD
                and p.external_id == base
                and p.series_external_id == series
            ),
            member.values.issue_number_text,
        )
        if not number:
            return ()
        rows = await _catalog(reader, series, number)
    # Number is only a search optimization, never proof of membership.
    return tuple(row for row in rows or [] if row.base_id == base)


async def save_variants(db: AsyncSession, iid: int, rows: tuple[GcdVariant, ...]) -> None:
    if rows:
        await save_cover_listings(
            db, iid, API.value, rows[0].base_id, tuple(row.listing() for row in rows)
        )


async def _links(db: AsyncSession, sid: int, series: str, *, lock: bool = False) -> dict[str, int]:
    link = IssueExternalIdentity
    parent = SeriesExternalIdentity
    stmt = (
        select(link.external_id, Issue.id)
        .join(Issue, link.issue_id == Issue.id)
        .join(parent, parent.series_id == Issue.series_id)
        .where(
            Issue.series_id == sid,
            parent.identity_namespace == IdentityNamespace.GCD,
            parent.external_id == series,
            parent.verification_state == IdentityVerificationState.VERIFIED,
            link.identity_namespace == IdentityNamespace.GCD,
            link.verification_state == IdentityVerificationState.VERIFIED,
        )
        .order_by(Issue.id)
    )
    return {key: iid for key, iid in await db.execute(stmt.with_for_update() if lock else stmt)}


async def collect_series_variants(
    db: AsyncSession, sid: int, series: str, reader: MetadataSourceRegistry | None = None
) -> bool:
    """One complete paged catalog per series, after issue linking, before file synchronization."""
    reader = reader or await registry_for_gcd(db)
    if reader.source_availability(API, _LIST) is not None:
        return True
    links = await _links(db, sid, series)
    if not links:
        return True
    revision = await db.scalar(
        select(MetadataSourceConfig.revision).where(MetadataSourceConfig.source == API)
    )
    await db.rollback()
    rows = await _catalog(reader, series)
    if rows is None:
        return False
    grouped: dict[str, list[CatalogCover]] = defaultdict(list)
    for row in rows:
        if row.external_id in links:
            return False
        if row.base_id in links:
            grouped[row.base_id].append(row.listing())
    async with metadata_write_scope(db):
        current = await db.scalar(
            select(MetadataSourceConfig.revision)
            .where(MetadataSourceConfig.source == API)
            .with_for_update(read=True)
        )
        if revision != current or links != await _links(db, sid, series, lock=True):
            return False
        for base, covers in grouped.items():
            await save_cover_listings(db, links[base], API.value, base, tuple(covers))
        await db.flush()
    return True
