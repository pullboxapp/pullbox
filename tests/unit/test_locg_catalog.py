"""Read-only series previews: pages belong to the selected search, not to a keyword."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from pullbox.providers.metadata.locg import (
    CatalogPage,
    CatalogPreviewError,
    LocgDiscovery,
    LocgPausedError,
    Publication,
    SeriesHit,
    SeriesPage,
)


def page_one():
    return CatalogPage(
        series_id=42,
        offset=0,
        more=True,
        total=5,
        items=(
            Publication(id=102, title="Book #2"),
            Publication(id=501, title="Book #1", variant_of=101),
            Publication(id=222, title="Book Annual #1"),
        ),
    )


def page_two():
    return CatalogPage(
        series_id=42,
        offset=3,
        total=5,
        items=(
            Publication(id=101, title="Book #1"),
            Publication(id=333, title="Book Vol. 1 TP"),
        ),
    )


async def setup_source(clock=lambda: 0):
    reader = AsyncMock()
    reader.series.return_value = SeriesPage(
        total=2, items=(SeriesHit(id=42, title="Book"), SeriesHit(id=43, title="Other"))
    )
    reader.catalog.side_effect = [page_one(), page_two()]
    source = LocgDiscovery(reader, clock=clock)
    await source.search("Book annual")
    reader.catalog.assert_not_awaited()
    return source, reader


@pytest.mark.parametrize("label", ["Book One", "Book 1", "Volume One", "Vol. 01"])
@pytest.mark.parametrize("suffix", [" TP", ""])
async def test_book_labels_are_numbered_for_add_and_link(label, suffix):
    source, reader = await setup_source()
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=42,
            offset=0,
            total=3,
            items=(
                Publication(id=3, title=f"Book \u2013 Book Three{suffix}", slug="three"),
                Publication(id=2, title=f"Book \u2013 Book Two{suffix}", slug="two"),
                Publication(id=1, title=f"Book \u2013 {label}{suffix}", slug="one"),
            ),
        )
    ]
    await source.catalog("Book annual", 42, 1)
    selection = source.selection("Book annual", 42)
    assert selection.volume_format == ("Trade paperback" if suffix else "Volume")
    assert {r.text: r.id for r in selection.issues} == {"1": 1, "2": 2, "3": 3}
    linked = await source.linking_publications(selection.series)
    assert {key: row.id for key, row in linked.items()} == {"1": 1, "2": 2, "3": 3}


@pytest.mark.parametrize(
    "other",
    [
        "Unrelated Vol. 2 TP",
        "Book Vol. 1 HC",
        "Book Annual #2",
        "Book 2020 TP",
        "Book Vol. 2-3 TP",
        "Book Vol. 2 Vol. 3 TP",
        "Book Book One HC",
        "Book Book Two-Three TP",
        "Book Book Two Vol. 3 TP",
        "Book Book Zero TP",
        "Book Book One and Two TP",
    ],
)
async def test_collection_requires_explicit_distinct_volumes_in_same_run(other):
    source, reader = await setup_source()
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=42,
            offset=0,
            total=2,
            items=(
                Publication(id=1, title="Book Vol. 1 TP", slug="one"),
                Publication(id=2, title=other, slug="other"),
            ),
        ),
    ]
    await source.catalog("Book annual", 42, 1)
    with pytest.raises(CatalogPreviewError):
        source.selection("Book annual", 42)
    assert not await source.linking_publications(SeriesHit(id=42, title="Book"), collected=True)


async def test_mixed_catalog_does_not_mix_collections_into_regular_issues():
    source, reader = await setup_source()
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=42,
            offset=0,
            total=3,
            more=True,
            items=(
                Publication(id=1, title="Book Vol. 1 TP", slug="one"),
                Publication(id=2, title="Book Vol. 2 TP", slug="two"),
            ),
        ),
        CatalogPage(series_id=42, offset=2, total=3, items=(Publication(id=3, title="Book #1"),)),
    ]
    await source.catalog("Book annual", 42, 1)
    with pytest.raises(CatalogPreviewError):
        source.selection("Book annual", 42)
    await source.catalog("Book annual", 42, 2)
    selected = source.selection("Book annual", 42)
    assert not selected.volume_format and [r.id for r in selected.issues] == [3]
    assert not await source.linking_publications(selected.series, collected=True)
    with pytest.raises(CatalogPreviewError):
        await source.refresh_catalog(selected.series, linked_volumes={}, revalidate=False)


async def test_preview_counts_bases_only_and_offsets_include_variants():
    source, reader = await setup_source()
    first, again = await asyncio.gather(*[source.catalog("Book annual", 42, 1) for _ in range(2)])
    assert first == again and first.has_next and not first.complete
    assert [item.id for item in first.items] == [102, 222]
    assert (first.issue_count, first.edition_count, first.variant_count) == (1, 1, 1)
    reader.catalog.assert_awaited_once_with(42, 0)
    last = await source.catalog("BOOK annual", 42, 2)
    assert last.complete and not last.has_next
    assert [item.id for item in last.items] == [101, 333]
    assert (last.issue_count, last.edition_count, last.variant_count) == (2, 2, 1)
    reader.catalog.assert_awaited_with(42, 3)
    previous = await source.catalog("Book annual", 42, 1)
    assert previous.has_next and previous.complete and previous.issue_count == 2
    assert reader.catalog.await_count == 2
    reader.publications.assert_not_awaited()


async def test_large_catalog_uses_local_pages_before_requesting_the_next_raw_offset():
    source, reader = await setup_source()
    issues = tuple(Publication(id=i, title=f"Book #{i}") for i in range(1, 202))
    variants = tuple(Publication(id=i, title="Book #1", variant_of=1) for i in range(301, 551))
    reader.catalog.side_effect = [
        CatalogPage(series_id=42, offset=0, total=452, more=True, items=variants + issues),
        CatalogPage(
            series_id=42, offset=451, total=452, items=(Publication(id=202, title="Book #202"),)
        ),
    ]
    first = await source.catalog("Book annual", 42, 1)
    assert first.items == issues[:200] and first.has_next and not first.complete
    assert first.issue_count == 201 and first.variant_count == 250
    second = await source.catalog("Book annual", 42, 2)
    assert second.items == issues[200:] and second.has_next and not second.complete
    reader.catalog.assert_awaited_once_with(42, 0)
    final = await source.catalog("Book annual", 42, 3)
    assert final.complete and not final.has_next and final.issue_count == 202
    assert final.items[0].id == 202
    assert (await source.catalog("Book annual", 42, 1)).items == first.items
    assert [c.args for c in reader.catalog.await_args_list] == [(42, 0), (42, 451)]


async def test_large_terminal_catalog_needs_no_second_request():
    source, reader = await setup_source()
    items = tuple(Publication(id=i, title=f"Book #{i}") for i in range(1, 401))
    reader.catalog.side_effect = [CatalogPage(series_id=42, offset=0, total=400, items=items)]
    first = await source.catalog("Book annual", 42, 1)
    last = await source.catalog("Book annual", 42, 2)
    assert first.complete and first.has_next and last.complete and not last.has_next
    assert first.items + last.items == items
    with pytest.raises(CatalogPreviewError):
        await source.catalog("Book annual", 42, 3)
    reader.catalog.assert_awaited_once_with(42, 0)


async def test_url_cannot_probe_a_different_or_expired_selection_or_skip_pages():
    now = 0
    source, reader = await setup_source(lambda: now)
    for query, key, page in [("Other", 42, 1), ("Book annual", 999, 1), ("Book annual", 42, 2)]:
        with pytest.raises(CatalogPreviewError):
            await source.catalog(query, key, page)
    reader.catalog.assert_not_awaited()
    await source.catalog("Book annual", 42, 1)
    now += 86401
    with pytest.raises(CatalogPreviewError, match="Search again"):
        await source.catalog("Book annual", 42, 2)
    reader.catalog.assert_awaited_once()


@pytest.mark.parametrize("change", ["series", "offset", "overlap", "total", "paging_mode"])
async def test_unverified_continuation_never_replaces_a_verified_page(change):
    source, reader = await setup_source()
    first = await source.catalog("Book annual", 42, 1)
    updates = {
        "series": {"series_id": 99},
        "offset": {"offset": 4},
        "overlap": {
            "items": (Publication(id=102, title="Book #2"), Publication(id=101, title="Book #1"))
        },
        "total": {"total": 6, "more": True},
        "paging_mode": {"lazy": True},
    }
    reader.catalog.side_effect = [page_two().model_copy(update=updates[change])]
    with pytest.raises(CatalogPreviewError):
        await source.catalog("Book annual", 42, 2)
    assert await source.catalog("Book annual", 42, 1) == first
    with pytest.raises(CatalogPreviewError):
        await source.catalog("Book annual", 42, 2)
    assert reader.catalog.await_count == 2


async def test_missing_parents_and_unconfirmed_totals_are_not_complete():
    source, reader = await setup_source()
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=42,
            offset=0,
            total=1,
            items=(Publication(id=501, title="Book #1", variant_of=101),),
        ),
        CatalogPage(series_id=43, offset=0, items=(Publication(id=3, title="Other #3"),)),
    ]
    orphan = await source.catalog("Book annual", 42, 1)
    assert not orphan.complete and not orphan.items and "variant" in orphan.notice
    unconfirmed = await source.catalog("Book annual", 43, 1)
    assert (
        not unconfirmed.complete and unconfirmed.issue_count == 1 and "total" in unconfirmed.notice
    )
    for series_id in (42, 43):
        with pytest.raises(CatalogPreviewError):
            source.selection("Book annual", series_id)


async def test_only_numbered_primaries_from_all_five_lazy_pages_are_addable():
    source, reader = await setup_source()
    numbers = [1000, *range(263, 0, -1), -1]
    rows = [Publication(id=1000 + i, title=f"Book #{number}") for i, number in enumerate(numbers)]
    rows.extend(Publication(id=2000 + i, title=f"Book Annual #{i}") for i in range(1, 15))
    rows.extend(Publication(id=3000 + i, title=f"Book Vol. {i} TP") for i in range(1, 6))
    rows.extend(Publication(id=4000 + i, title="Book #1", variant_of=1263) for i in range(453))
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=42,
            offset=start,
            items=tuple(rows[start : start + 150]),
            lazy=True,
            more=start + 150 < len(rows),
        )
        for start in range(0, len(rows), 150)
    ]
    for page in range(1, 6):
        with pytest.raises(CatalogPreviewError):
            source.selection("Book annual", 42)
        last = await source.catalog("Book annual", 42, page)
    assert not last.has_next and not last.complete
    assert (last.issue_count, last.edition_count, last.variant_count) == (265, 19, 453)
    selected = source.selection("Book annual", 42)
    assert [item.text for item in selected.issues] == [str(number) for number in numbers]
    assert [item.id for item in selected.issues] == list(range(1000, 1265))
    assert reader.catalog.await_count == 5
    reader.publications.assert_not_awaited()


async def test_explicit_retry_after_pause_uses_the_same_cursor():
    source, reader = await setup_source()
    reader.catalog.side_effect = [page_one(), LocgPausedError(900), page_two()]
    await source.catalog("Book annual", 42, 1)
    with pytest.raises(LocgPausedError):
        await source.catalog("Book annual", 42, 2)
    assert (await source.catalog("Book annual", 42, 2)).complete
    assert [c.args for c in reader.catalog.await_args_list] == [(42, 0), (42, 3), (42, 3)]


async def test_failed_preview_retains_its_safe_reason_without_retrying():
    source, reader = await setup_source()
    reader.catalog.side_effect = CatalogPreviewError("LOCG returned HTTP 403.")
    for _ in range(2):
        with pytest.raises(CatalogPreviewError, match="HTTP 403"):
            await source.catalog("Book annual", 42, 1)
    reader.catalog.assert_awaited_once()
