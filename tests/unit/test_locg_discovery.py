"""LOCG comparison guardrails; all data comes from local, synthetic pages."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from pullbox.providers.metadata.locg import (
    LocgDiscovery,
    Publication,
    PublicationPage,
    SeriesHit,
    SeriesPage,
)


def reader_with_editions():
    reader = AsyncMock()
    reader.series.return_value = SeriesPage(items=(SeriesHit(id=33, title="Example"),), total=1)
    reader.publications.return_value = PublicationPage(
        items=(Publication(id=122, title="Example Annual #1"),), series_id=33, total=1
    )
    return reader


async def test_interactive_search_goes_next_without_overlapping_discovery_reads():
    from pullbox.core.metadata_scheduling import background_sync

    reader = reader_with_editions()
    discovery = LocgDiscovery(reader)
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def stalled(query):
        calls.append(query)
        started.set()
        await release.wait()
        return SeriesPage(items=(), total=0)

    reader.series.side_effect = stalled
    with background_sync():
        first = asyncio.create_task(discovery.search("First"))
        await asyncio.wait_for(started.wait(), 1)
        queued = asyncio.create_task(discovery.search("Second"))
    await asyncio.sleep(0)
    foreground = asyncio.create_task(discovery.search("Search"))
    await asyncio.sleep(0)
    try:
        assert calls == ["First"]
    finally:
        release.set()
        await asyncio.gather(first, queued, foreground)
    assert calls == ["First", "Search", "Second"]


async def test_background_detail_budget_excludes_discovery_queue_not_provider_io():
    from pullbox.core.metadata_scheduling import background_sync
    from pullbox.services.locg_budget import DetailTiming, detail_timeout

    reader = reader_with_editions()
    discovery = LocgDiscovery(reader)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(query):
        started.set()
        await release.wait()
        return SeriesPage(items=(), total=0)

    reader.series.side_effect = slow
    timing = DetailTiming()

    async def queued():
        with background_sync():
            async with detail_timeout(0.1, timing):
                await discovery.search("Second", series_only=True)

    first = asyncio.create_task(discovery.search("First", series_only=True))
    await asyncio.wait_for(started.wait(), 1)
    second = asyncio.create_task(queued())
    try:
        await asyncio.sleep(0.16)
    finally:
        release.set()
        await asyncio.gather(first, second)
    assert timing.wait >= 0.1
    release.clear()
    with background_sync(), pytest.raises(TimeoutError):
        async with detail_timeout(0.1, DetailTiming()):
            await discovery.search("Third", series_only=True)


async def test_counts_drop_issue_filter_and_match_standard_series_by_id_not_position():
    reader = reader_with_editions()
    now = 0
    discovery = LocgDiscovery(reader, clock=lambda: now)
    title = "Peter Parker, The Spectacular Spider-Man"
    first = SeriesHit(id=106843, title=title, year=1976, cover_id=123)
    second = SeriesHit(id=130706, title=title, year=2017)
    reader.series.return_value = SeriesPage(
        items=(first, second, SeriesHit(id=44, title="Different title")), total=3
    )
    reader.standard_series.return_value = SeriesPage(
        items=(
            second.model_copy(update={"issue_count": 23}),
            first.model_copy(update={"issue_count": 265}),
            SeriesHit(id=44, title="Different title", issue_count=1),
            SeriesHit(id=345, title=title, issue_count=14),
        ),
        total=4,
    )
    query = "Spectacular Spider-Man #1000"
    result = await discovery.search(query)
    reader.standard_series.assert_not_awaited()
    assert not (await discovery.search(query, cached_only=True)).count_ticket
    assert result.count_ticket
    assert await discovery.series_counts("bad") == {}
    assert await discovery.thumbnail(22) is None
    reader.thumbnail.assert_not_awaited()
    reader.thumbnail.return_value = b"pixels"
    assert await discovery.thumbnail(123) == b"pixels"
    expected = {106843: 265, 130706: 23}
    assert await asyncio.gather(
        *(discovery.series_counts(result.count_ticket) for _ in range(2))
    ) == [expected, expected]
    reader.standard_series.assert_awaited_once_with("Spectacular Spider-Man")
    cached = await discovery.search(query, cached_only=True)
    assert [g.series.issue_count for g in cached.groups] == [265, 23, None]
    reader.catalog.assert_not_awaited()
    now = 86400
    assert await discovery.series_counts(result.count_ticket) == {}
    assert await discovery.thumbnail(123) is None
    reader.thumbnail.assert_awaited_once_with(123)


async def test_count_accepts_title_words_in_any_order_but_not_partial_or_changed_series():
    reader = reader_with_editions()
    discovery = LocgDiscovery(reader)
    holiday = SeriesHit(id=195111, title="Spider-Man: Holiday Spectacular", year=2025)
    other = SeriesHit(id=113459, title="Spider-Man Spectacular", year=2014)
    wrong_year = SeriesHit(id=11, title=other.title, year=1994)
    wrong_title = SeriesHit(id=12, title=holiday.title, year=2014)
    unrelated = SeriesHit(id=13, title="Spectacular Spider", year=2003)
    reader.series.return_value = SeriesPage(
        items=(holiday, other, wrong_year, wrong_title, unrelated), total=5
    )
    reader.standard_series.return_value = SeriesPage(
        items=(
            holiday.model_copy(update={"issue_count": 1}),
            other.model_copy(update={"issue_count": 1}),
            wrong_year.model_copy(update={"year": 1990, "issue_count": 2}),
            wrong_title.model_copy(update={"title": other.title, "issue_count": 9}),
            unrelated.model_copy(update={"issue_count": 1}),
        ),
        total=5,
    )
    result = await discovery.search("Spectacular Spider-Man")
    assert await discovery.series_counts(result.count_ticket) == {195111: 1, 113459: 1}


async def test_unavailable_counts_do_not_remove_editions_or_retry_on_pagination():
    reader = reader_with_editions()
    reader.standard_series.side_effect = TimeoutError
    discovery = LocgDiscovery(reader)
    result = await discovery.search("Example")
    selection = discovery.selection("Example", 33, 122)
    assert await discovery.series_counts(result.count_ticket) == {}
    assert await discovery.series_counts(result.count_ticket) == {}
    reader.standard_series.assert_awaited_once()
    assert discovery.selection("Example", 33, 122) == selection
    assert not (await discovery.search("Example")).count_ticket


async def test_cache_is_shared_among_tabs_until_expiry_then_rechecks_group_first():
    now = 0
    reader = reader_with_editions()
    source = LocgDiscovery(reader, clock=lambda: now)
    first, second = await asyncio.gather(
        source.search("Example  series"), source.search("EXAMPLE series")
    )
    assert first == second
    reader.series.assert_awaited_once_with("Example series")
    reader.publications.assert_awaited_once_with("", 33)
    assert first.groups[0].publications.items[0].format_label == "Annual"
    now += 86399
    assert await source.search("Example series", cached_only=True) == first
    now += 1
    assert not (await source.search("Example series", cached_only=True)).groups
    assert not (await source.search("Example series", selected=33)).groups
    reader.series.assert_awaited_once()
    reader.publications.assert_awaited_once()
    assert await source.search("Example series") == first
    assert reader.series.await_count == reader.publications.await_count == 2


async def test_partial_single_parent_requires_explicit_choice_and_rejects_wrong_response():
    reader = reader_with_editions()
    reader.series.return_value = SeriesPage(
        items=(SeriesHit(id=34, title="Another"),), more=True, total=4
    )
    source = LocgDiscovery(reader)
    first = await source.search("Another")
    assert first.groups[0].publications is None and first.notice
    reader.publications.assert_not_awaited()
    result = await source.search("Another", selected=34)
    assert result.groups[0].failed and not result.groups[0].publications
    await source.search("Another", selected=34)
    reader.publications.assert_awaited_once()


async def test_quick_does_not_queue_behind_a_full_lookup():
    started = asyncio.Event()
    finish = asyncio.Event()

    async def read(query):
        started.set()
        await finish.wait()
        return SeriesPage(items=(), total=0)

    reader = AsyncMock()
    reader.series.side_effect = read
    source = LocgDiscovery(reader)
    run = asyncio.create_task(source.search("Books"))
    try:
        await asyncio.wait_for(started.wait(), 2)
        result = await asyncio.wait_for(source.search("Books", cached_only=True), 2)
        assert not result.groups and "cached" in result.notice
    finally:
        finish.set()
        await run
    assert not (await source.search("Books", cached_only=True)).notice
    reader.series.assert_awaited_once()
    reader.publications.assert_not_awaited()


def test_never_promote_duplicate_ids_or_incomplete_series_and_variants():
    row = SeriesHit(id=22, title="Book")
    with pytest.raises(ValidationError):
        SeriesPage(items=(row, row), total=2)
    with pytest.raises(ValidationError):
        SeriesPage(items=(row,), total=2)
    with pytest.raises(ValidationError):
        SeriesHit(id=True, title="Book")
    assert Publication(id=1, title="Book Annual #1", variant_of=2).format_label is None
    assert Publication(id=2, title="Book #4").format_label is None


async def test_spectacular_series_year_selects_one_parent_without_searching_all():
    reader = reader_with_editions()
    reader.series.return_value = SeriesPage(
        total=3,
        items=(
            SeriesHit(id=106843, title="Peter Parker, The Spectacular Spider-Man", year=1976),
            SeriesHit(id=113975, title="The Spectacular Spider-Man", year=2003),
            SeriesHit(id=205118, title="Spectacular Spider-Man", year=2026),
        ),
    )
    reader.publications.return_value = PublicationPage(
        series_id=106843,
        total=2,
        items=(
            Publication(id=1269980, title="Spider-Man: Tombstone TP", year=2016),
            Publication(id=9131939, title="Spider-Man: Tombstone TP", variant_of=1269980),
        ),
    )
    source = LocgDiscovery(reader)
    await source.search("Spectacular Spider-Man")
    reader.publications.assert_not_awaited()
    result = await source.search("Spectacular Spider-Man", year=1976)
    assert result.groups[0].editions == (
        (reader.publications.return_value.items[0], "Trade paperback"),
    )
    assert await source.search("Spectacular Spider-Man", year=1976, cached_only=True) == result
    assert await source.search("Spectacular Spider-Man", year=1976) == result
    reader.series.assert_awaited_once()
    reader.publications.assert_awaited_once_with("", 106843)
