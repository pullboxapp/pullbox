"""Provider response reuse across independent readers and interactive searches."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.schemas.metadata_sources import (
    MetadataFetch,
    MetadataPage,
    ProviderIssueRead,
    ProviderStoryArcRead,
    SeriesDiscoveryQuery,
    SourceCapability,
    SourceStatus,
    StoryArcDiscoveryQuery,
)
from pullbox.services.metadata_discovery import (
    MetadataSourceError,
    MetadataSourceRegistry,
    SourcePage,
)
from pullbox.services.metadata_read_cache import MetadataReadCache
from pullbox.services.metadata_sources import SourceRuntime
from tests.unit.test_metadata_discovery import Adapter, registration, row, runtime


def registry(factory, adapter, now, revision=1):
    source = adapter.source
    policy = runtime(source, revision=revision).policy
    return MetadataSourceRegistry(
        [SourceRuntime(policy, SecretStr("synthetic-secret"))],
        factories={source: registration(adapter, capabilities=list(SourceCapability))},
        read_cache=MetadataReadCache(factory, now=lambda: now),
        gcd_api_enabled=True,
    )


@pytest.mark.parametrize("source", [Source.METRON_API, Source.COMICVINE_API, Source.GCD_API_V2])
async def test_search_reused_after_restart_but_not_revision_or_expiry(identity_probe_db, source):
    _, factory, _ = identity_probe_db
    adapter = Adapter(source)
    now = datetime.now(UTC)
    query = SeriesDiscoveryQuery(query="Private search phrase", year=2020)
    for hours in (0, 23, 24):
        result = await registry(factory, adapter, now + timedelta(hours=hours)).discover(query)
        assert result.results[0].external_id == "42"
    assert adapter.calls == [0, 0]
    await registry(factory, adapter, now + timedelta(days=1), revision=2).discover(query)
    assert adapter.calls == [0, 0, 0]
    async with factory() as session:
        for entry in await session.scalars(select(Entry)):
            assert "synthetic-secret" not in str(entry.request)
            assert "private search" not in str(entry.request).lower()


async def test_empty_search_expires_but_transport_errors_never_hide_matches(identity_probe_db):
    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)

    class Search(Adapter):
        async def search(self, query, offset):
            self.calls.append(offset)
            if len(self.calls) == 1:
                raise MetadataSourceError(SourceStatus.UNAVAILABLE, account_failure=False)
            if len(self.calls) == 2:
                return SourcePage([], 0)
            return SourcePage([row(self.source)], 1)

    adapter = Search(Source.METRON_API)
    for minute, expected in [
        (0, SourceStatus.UNAVAILABLE),
        (1, SourceStatus.EMPTY),
        (15, SourceStatus.EMPTY),
        (16, SourceStatus.OK),
    ]:
        result = await registry(factory, adapter, now + timedelta(minutes=minute)).discover(
            SeriesDiscoveryQuery(query="Capes")
        )
        assert result.sources[0].status == expected
    assert len(adapter.calls) == 3


async def test_story_arc_search_has_a_separate_persistent_key(identity_probe_db):
    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)

    class Search(Adapter):
        async def story_arcs(self, query, *, page):
            self.calls.append(page)
            return MetadataPage[ProviderStoryArcRead](results=[], total=0)

    adapter = Search(Source.METRON_API)
    for _ in range(2):
        current = registry(factory, adapter, now)
        await current.discover(SeriesDiscoveryQuery(query="Civil War"))
        await current.discover_arcs(StoryArcDiscoveryQuery(query="Civil War"))
    assert adapter.calls == [0, 1]


async def test_manual_locg_refresh_resumes_after_restart_but_not_after_completion(
    identity_probe_db,
):
    from pullbox.providers.metadata.locg import CatalogPendingError, LocgDiscovery, SeriesHit
    from pullbox.services.locg_cache import LocgStore
    from tests.api.test_locg_refresh import pages

    _, factory, _ = identity_probe_db
    reader = AsyncMock()
    pages(reader)
    parent = SeriesHit(id=178012, title="Absolute Batman", year=2024, publisher="DC")

    async def restart():
        discovery = LocgDiscovery(reader, store=LocgStore(factory))
        await discovery.refresh_catalog(parent, stepwise=True)

    with pytest.raises(CatalogPendingError):
        await restart()
    await restart()
    assert reader.catalog.await_count == 2
    pages(reader)
    with pytest.raises(CatalogPendingError):
        await restart()
    assert reader.catalog.await_count == 3


async def test_issue_details_outlast_catalog_and_manual_refresh_checks_upstream(identity_probe_db):
    _, factory, _ = identity_probe_db
    now = datetime.now(UTC)
    source = Source.METRON_API
    issue = ProviderIssueRead(
        source=source,
        identity_namespace=source.identity_namespace,
        external_id="42",
        series_external_id="1",
        issue_number_text="41",
    )
    details = MetadataFetch[ProviderIssueRead]
    listing = MetadataFetch[MetadataPage[ProviderIssueRead]]
    detail = AsyncMock(return_value=details(status=SourceStatus.OK, data=issue))
    catalog = AsyncMock(
        return_value=listing(
            status=SourceStatus.OK, data=MetadataPage[ProviderIssueRead](results=[issue], total=1)
        )
    )
    for day in (0, 1, 29, 30):
        cache = MetadataReadCache(factory, now=lambda day=day: now + timedelta(days=day))
        await cache.get(
            source,
            1,
            SourceCapability.ISSUE_DETAILS,
            "42",
            1,
            details,
            detail,
            lambda _: None,
            conditional=False,
            revalidate=False,
        )
        await cache.get(
            source,
            1,
            SourceCapability.ISSUE_LIST,
            "1",
            1,
            listing,
            catalog,
            lambda _: None,
            conditional=False,
            revalidate=False,
        )
    assert (detail.await_count, catalog.await_count) == (2, 4)
    await cache.get(
        source,
        1,
        SourceCapability.ISSUE_DETAILS,
        "42",
        1,
        details,
        detail,
        lambda _: None,
        conditional=False,
        revalidate=True,
    )
    assert detail.await_count == 3
