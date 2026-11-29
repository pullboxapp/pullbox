"""Search snapshots preserve healthy sources when a local catalog changes."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.schemas.metadata_sources import (
    ProviderSeriesRead,
    SeriesDiscoveryQuery,
    SeriesDiscoveryRead,
    SourceOutcome,
    SourceStatus,
)
from pullbox.services.metadata_discovery import SourcePage
from pullbox.services.metadata_search_cache import MetadataSearchBusyError, MetadataSearchCache
from pullbox.services.metadata_sources import SourceRuntime, default_policy
from pullbox.ui import metadata_series_search as search


@pytest.mark.parametrize(
    "local,api",
    [(Source.COMICVINE_LOCAL, Source.COMICVINE_API), (Source.GCD_LOCAL, Source.GCD_API_V2)],
)
@pytest.mark.parametrize("mode", ["preview", "full"])
@pytest.mark.parametrize("replacement", ["during_search", "on_cache_hit", "never"])
async def test_preferred_local_and_api_match_retain_the_actual_winning_payload(
    monkeypatch, tmp_path, local, api, mode, replacement
):
    from pullbox.providers.metadata.gcd_local_database import validate_candidate
    from tests.api.test_gcd_local import gcd_dump

    path = gcd_dump(tmp_path / "gcd.db") if local is Source.GCD_LOCAL else None
    snapshot = await validate_candidate(str(path)) if path else None
    reads = []

    async def fetch(self, source, query, semaphore, deadline, handle=None):
        reads.append(source)
        if replacement == "during_search" and path and source is local:
            path.rename(path.with_suffix(".retired"))
        rows = [
            ProviderSeriesRead(
                source=source,
                identity_namespace=source.identity_namespace,
                external_id=key,
                title=f"{source.value} {key}",
            )
            for key in (["42", "43"] if source is local else ["42", "44"])
        ]
        return SourcePage(rows), SourceOutcome(source=source, status=SourceStatus.OK)

    monkeypatch.setattr(search.MetadataSourceRegistry, "_run", fetch)
    if local is Source.COMICVINE_LOCAL:
        tokens = ["before", "after" if replacement == "during_search" else "before"]
        if replacement == "on_cache_hit":
            tokens += ["before", "after"]
        monkeypatch.setattr(search, "catalog_search_cache_token", AsyncMock(side_effect=tokens))
    runtime = [
        SourceRuntime(
            default_policy(source).model_copy(update={"enabled": True, "priority": rank}),
            gcd_snapshot=snapshot if source is local else None,
        )
        for rank, source in enumerate((local, api))
    ]
    cache = MetadataSearchCache()
    query = SeriesDiscoveryQuery(query="Example", search_mode=mode)
    result = await search.search_snapshot(query, runtime, cache, gcd_api_enabled=True)
    if replacement == "on_cache_hit":
        assert result.results[0].source is local and result.results[0].also_from == [api]
        if path is not None:
            original_token = search.GcdLocalSource.cache_token

            async def retire_after_key(self):
                token = await original_token(self)
                path.rename(path.with_suffix(".retired"))
                return token

            monkeypatch.setattr(search.GcdLocalSource, "cache_token", retire_after_key)
        result = await search.search_snapshot(query, runtime, cache, gcd_api_enabled=True)
    changed = replacement != "never"
    assert sorted(reads) == sorted([local, api])
    assert {row.external_id for row in result.results} == (
        {"42", "44"} if changed else {"42", "43", "44"}
    )
    winner = next(row for row in result.results if row.external_id == "42")
    assert (winner.source, winner.title, winner.also_from) == (
        (api, f"{api.value} 42", []) if changed else (local, f"{local.value} 42", [api])
    )


async def test_generation_change_drops_local_rows_but_keeps_healthy_remote_results(monkeypatch):
    local, remote = Source.COMICVINE_LOCAL, Source.METRON_API
    snapshot = SeriesDiscoveryRead(
        results=[
            ProviderSeriesRead(
                source=source,
                identity_namespace=source.identity_namespace,
                external_id="42",
                title=f"{source} match",
            )
            for source in (local, remote)
        ],
        sources=[
            SourceOutcome(source=source, status=SourceStatus.OK) for source in (local, remote)
        ],
    )
    reads = []

    async def read_page(self, source, *_args):
        reads.append(source)
        return (
            SourcePage([item for item in snapshot.results if item.source is source]),
            next(outcome for outcome in snapshot.sources if outcome.source is source),
        )

    monkeypatch.setattr(search.MetadataSourceRegistry, "_run", read_page)
    monkeypatch.setattr(
        search, "catalog_search_cache_token", AsyncMock(side_effect=["one", "two", "two", "two"])
    )
    runtime = [SourceRuntime(default_policy(local)), SourceRuntime(default_policy(remote))]
    cache = MetadataSearchCache()
    result = await search.search_snapshot(
        SeriesDiscoveryQuery(query="Example", search_mode="full"),
        runtime,
        cache,
        gcd_api_enabled=False,
    )
    assert [row.source for row in result.results] == [remote]
    assert result.sources[0].status is SourceStatus.UNAVAILABLE
    assert result.sources[1].status is SourceStatus.OK
    await search.search_snapshot(
        SeriesDiscoveryQuery(query="Example", search_mode="full"),
        runtime,
        cache,
        gcd_api_enabled=False,
    )
    assert reads.count(local) == reads.count(remote) == 2


def test_no_enabled_sources_has_an_actionable_message():
    assert search.source_messages(SeriesDiscoveryRead(results=[], sources=[])) == [
        "No search sources are enabled. Enable a source in Metadata settings."
    ]


def test_metron_backoff_message_includes_when_to_retry():
    snapshot = SeriesDiscoveryRead(
        results=[],
        sources=[
            SourceOutcome(
                source=Source.METRON_API,
                status=SourceStatus.RATE_LIMITED,
                retry_after_seconds=4,
            )
        ],
    )
    assert search.source_messages(snapshot) == ["Metron: requests paused; try again in 4 seconds."]


@pytest.mark.parametrize(
    ("source", "action"),
    [
        (Source.COMICVINE_LOCAL, "download the local catalog in Metadata settings"),
        (Source.GCD_LOCAL, "validate the GCD database path in Metadata settings"),
        (Source.COMICVINE_API, "needs credentials in Metadata settings"),
        (Source.METRON_API, "needs credentials in Metadata settings"),
        (Source.GCD_API_V2, "needs credentials in Metadata settings"),
    ],
)
def test_unconfigured_search_names_the_required_setup(source, action):
    snapshot = SeriesDiscoveryRead(
        results=[], sources=[SourceOutcome(source=source, status=SourceStatus.UNCONFIGURED)]
    )
    assert search.source_messages(snapshot) == [f"{search.SOURCE_LABELS[source]}: {action}."]


async def test_unreadable_catalog_does_not_bypass_search_admission(monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()

    async def load(query, **kwargs):
        started.set()
        await release.wait()
        return SeriesDiscoveryRead(results=[], sources=[])

    monkeypatch.setattr(search.MetadataSourceRegistry, "discover_all", AsyncMock(side_effect=load))
    monkeypatch.setattr(
        search, "catalog_search_cache_token", AsyncMock(side_effect=OSError("unreadable"))
    )
    runtime = [SourceRuntime(default_policy(Source.COMICVINE_LOCAL))]
    cache = MetadataSearchCache(max_pending=1)
    first = asyncio.create_task(
        search.search_snapshot(
            SeriesDiscoveryQuery(query="First", search_mode="full"),
            runtime,
            cache,
            gcd_api_enabled=False,
        )
    )
    await started.wait()
    try:
        with pytest.raises(MetadataSearchBusyError):
            await asyncio.wait_for(
                search.search_snapshot(
                    SeriesDiscoveryQuery(query="Second", search_mode="full"),
                    runtime,
                    cache,
                    gcd_api_enabled=False,
                ),
                timeout=0.2,
            )
    finally:
        release.set()
        await first


async def test_gcd_search_cache_reuses_reads_but_never_hides_replaced_dump(tmp_path, monkeypatch):
    from pullbox.providers.metadata.gcd_local_database import validate_candidate
    from pullbox.schemas.metadata_sources import SourceSettings
    from tests.api.test_gcd_local import gcd_dump

    path = gcd_dump(tmp_path / "gcd.db")
    snapshot = await validate_candidate(str(path))
    runtime = [
        SourceRuntime(
            default_policy(Source.GCD_LOCAL).model_copy(
                update={
                    "enabled": True,
                    "settings": SourceSettings(database_path=str(path)),
                    "revision": 1,
                }
            ),
            gcd_snapshot=snapshot,
        )
    ]
    original = search.MetadataSourceRegistry.discover
    calls = []

    async def counted(self, query, **kwargs):
        calls.append(query)
        return await original(self, query, **kwargs)

    monkeypatch.setattr(search.MetadataSourceRegistry, "discover", counted)
    cache = MetadataSearchCache()
    query = SeriesDiscoveryQuery(query="Swamp Thing", sources=[Source.GCD_LOCAL])
    for _ in range(2):
        result = await search.search_snapshot(query, runtime, cache, gcd_api_enabled=False)
        assert result.results[0].external_id == "2999"
    assert len(calls) == 1
    path.touch()
    result = await search.search_snapshot(query, runtime, cache, gcd_api_enabled=False)
    assert result.results == []
    assert result.sources[0].status is SourceStatus.INVALID_CONFIG
