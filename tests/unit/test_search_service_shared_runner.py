"""Focused coverage for the shared issue-search runner."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import MethodType, SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from pullbox.core.exceptions import NotFoundError
from pullbox.models.config import SystemConfig
from pullbox.models.indexer import IndexerConfig, IndexerType
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import MatchConfidence
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.series import Series, SeriesStatus, SeriesStatusOverride, SeriesType
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcResolutionState,
)
from pullbox.providers.base import ProviderRegistry, ReleaseResult
from pullbox.services import search_service
from pullbox.services.search_acquisition_router import route_search_acquisition
from pullbox.services.search_issue_runner import SearchAttempts
from pullbox.services.search_service import (
    IssueSearchOutcome,
    IssueSearchTarget,
    SearchQuery,
    SearchService,
    _dedupe_release_results,
    _select_best_validation,
    build_search_runtime,
    load_issue_search_target,
    load_series_wanted_search_targets,
    load_wanted_issue_search_targets,
)
from tests.sqlite_schema import create_test_schema

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator


def _make_release(
    title: str,
    *,
    indexer_name: str = "NZBgeek",
    download_url: str | None = None,
    grabs: int | None = 50,
    seeders: int | None = None,
    is_torrent: bool = False,
) -> ReleaseResult:
    return ReleaseResult(
        title=title,
        indexer_name=indexer_name,
        download_url=download_url or f"https://example.com/{title.replace(' ', '_')}",
        size_bytes=100_000_000,
        age_days=5,
        seeders=seeders,
        leechers=2 if is_torrent else None,
        grabs=grabs if not is_torrent else None,
        is_torrent=is_torrent,
        category="7030",
        published_at=None,
    )


def _make_target(
    *,
    issue_id: int = 11,
    series_id: int = 7,
    series_title: str = "Absolute Superman",
    issue_number: float = 1.0,
    issue_type: IssueType = IssueType.ISSUE,
    issue_title: str | None = "Issue #1",
    series_year: int | None = 2025,
    release_year: int | None = None,
    alternate_names: list[str] | None = None,
) -> IssueSearchTarget:
    return IssueSearchTarget(
        issue_id=issue_id,
        series_id=series_id,
        series_title=series_title,
        issue_number=issue_number,
        issue_type=issue_type,
        issue_title=issue_title,
        series_year=series_year,
        release_year=release_year,
        alternate_names=alternate_names,
    )


def _make_outcome(
    target: IssueSearchTarget,
    release: ReleaseResult | None = None,
    *,
    mode: str = "fast",
) -> IssueSearchOutcome:
    validation = None
    if release is not None:
        validation = SimpleNamespace(
            review_reason=None,
            matching_type=None,
            release_language=None,
            release=release,
            confidence=MatchConfidence.HIGH,
        )
    return IssueSearchOutcome(
        target=target,
        mode=mode,
        query_count=1,
        raw_results=[release] if release is not None else [],
        filtered_results=[release] if release is not None else [],
        matched=[validation] if validation is not None else [],
        rejected=[],
        best_release=release,
        best_validation=validation,
        search_details={"results_count": 1 if release is not None else 0},
        elapsed_ms=0,
        used_fallback=False,
    )


@pytest.fixture
async def db_factory() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await create_test_schema(conn)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


@pytest.fixture(autouse=True)
def clear_shared_search_query_cache() -> Generator[None]:
    search_service._SHARED_QUERY_CACHE.clear()
    search_service._SHARED_QUERY_INFLIGHT.clear()
    yield
    search_service._SHARED_QUERY_CACHE.clear()
    search_service._SHARED_QUERY_INFLIGHT.clear()


async def _seed_search_rows(
    factory: async_sessionmaker[AsyncSession],
) -> dict[str, int]:
    async with factory() as session:
        monitored = Series(
            comicvine_id=101,
            title="Absolute Superman",
            sort_title="absolute superman",
            year_start=2025,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=True,
            issue_count=2,
            alternate_names=["AS"],
        )
        unmonitored = Series(
            comicvine_id=102,
            title="Ignored Series",
            sort_title="ignored series",
            year_start=2024,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=False,
            issue_count=1,
        )
        session.add_all([monitored, unmonitored])
        await session.flush()

        wanted = Issue(
            series_id=monitored.id,
            comicvine_id=201,
            issue_number=9.0,
            title="Vol. 1: All Weather Turns To Storm",
            release_date=date(2024, 12, 4),
            status=IssueStatus.WANTED,
            issue_type=IssueType.TPB,
        )
        skipped = Issue(
            series_id=monitored.id,
            comicvine_id=202,
            issue_number=10.0,
            title="Issue #10",
            status=IssueStatus.SKIPPED,
            issue_type=IssueType.ISSUE,
        )
        stale = Issue(
            series_id=unmonitored.id,
            comicvine_id=203,
            issue_number=1.0,
            title="Issue #1",
            status=IssueStatus.WANTED,
            issue_type=IssueType.ISSUE,
        )
        session.add_all([wanted, skipped, stale])
        await session.commit()
        return {
            "monitored_series_id": monitored.id,
            "wanted_issue_id": wanted.id,
            "skipped_issue_id": skipped.id,
            "stale_issue_id": stale.id,
        }


async def test_legacy_binding_only_target_needs_verified_catalog_edition(db_factory, monkeypatch):
    from pullbox.core.metadata_identity import (
        IdentityEvidenceKind,
        IdentityNamespace,
        MetadataSource,
    )
    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.core.publisher_relationships import CatalogPublisher
    from pullbox.models.metadata_identity import SeriesExternalIdentity
    from pullbox.services import search_targets
    from pullbox.services.search_matching import matching_type

    ids = await _seed_search_rows(db_factory)
    async with db_factory() as session:
        series = await session.get(Series, ids["monitored_series_id"])
        issue = await session.get(Issue, ids["wanted_issue_id"])
        series.title = "House of M Companion Omnibus"
        issue.issue_type = IssueType.HC
        link = SeriesExternalIdentity(
            series_id=series.id,
            identity_namespace=IdentityNamespace.COMICVINE,
            external_id="101",
            verification_state=IdentityVerificationState.VERIFIED,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
        session.add(link)
        await session.commit()
        catalog = {101: CatalogPublisher(series.title, 2025, 2, "Marvel Comics")}
        reader = SimpleNamespace(available=True, series_publishers=AsyncMock(return_value=catalog))
        policy = SimpleNamespace(
            source=MetadataSource.COMICVINE_LOCAL, enabled=True, configuration_status=None
        )
        monkeypatch.setattr(search_targets, "get_catalog_reader", lambda: reader)
        monkeypatch.setattr(
            search_targets, "read_source_policies", AsyncMock(return_value=[policy])
        )

        async def load():
            return await load_issue_search_target(session, issue.id)

        target = await load()
        assert target.issue_type == IssueType.HC
        assert matching_type(target) == target.discovery_type == IssueType.OMNIBUS
        assert target.publication.sources["edition_types"] == "comicvine_local"
        reader.series_publishers.assert_awaited_once_with([101])
        catalog[101] = CatalogPublisher("House of M Omnibus", 2025, 2, "Marvel Comics")
        assert matching_type(await load()) == IssueType.HC
        catalog[101] = CatalogPublisher(series.title, 2024, 2, "Marvel Comics")
        assert matching_type(await load()) == IssueType.HC
        catalog[101] = CatalogPublisher(series.title, 2025, 2, "Marvel Comics")
        policy.enabled = False
        assert matching_type(await load()) == IssueType.HC
        policy.enabled = True
        link.verification_state = IdentityVerificationState.STALE
        await session.commit()
        assert matching_type(await load()) == IssueType.HC


@pytest.mark.asyncio
async def test_load_issue_and_wanted_targets_filter_and_shape(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    ids = await _seed_search_rows(db_factory)

    async with db_factory() as session:
        target = await load_issue_search_target(session, ids["wanted_issue_id"])
        assert target is not None
        assert target.series_title == "Absolute Superman"
        assert target.issue_type == IssueType.TPB
        assert target.release_year == 2024
        assert target.alternate_names == ["AS"]
        assert target.series_issue_count == 2

        assert await load_issue_search_target(session, 99999) is None

        series_targets = await load_series_wanted_search_targets(
            session,
            ids["monitored_series_id"],
        )
        assert [item.issue_id for item in series_targets] == [ids["wanted_issue_id"]]

        wanted_targets = await load_wanted_issue_search_targets(session, limit=10)
        assert [item.issue_id for item in wanted_targets] == [ids["wanted_issue_id"]]


@pytest.mark.parametrize(
    "override", [None, SeriesStatusOverride.ENDED, SeriesStatusOverride.CONTINUING]
)
async def test_all_target_loaders_preserve_issue_dates_and_effective_series_status(
    db_factory: async_sessionmaker[AsyncSession], override: SeriesStatusOverride | None
) -> None:
    from pullbox.services.search_targets import load_wanted_issue_search_targets_by_ids

    ids = await _seed_search_rows(db_factory)
    async with db_factory() as session:
        series = await session.get(Series, ids["monitored_series_id"])
        issue = await session.get(Issue, ids["wanted_issue_id"])
        assert series is not None and issue is not None
        series.status_override = override
        issue.store_date = date(2023, 12, 31)
        await session.commit()
        target = await load_issue_search_target(session, issue.id)
        assert target is not None
        targets = [
            target,
            *(await load_series_wanted_search_targets(session, series.id)),
            *(await load_wanted_issue_search_targets(session, limit=10)),
            *(await load_wanted_issue_search_targets_by_ids(session, [issue.id])),
        ]
        assert len(targets) == 4
        for loaded in targets:
            assert loaded.year_context.publication_years == (2023, 2024)
            assert loaded.year_context.series_year == 2025
            assert loaded.year_context.series_continuing is (
                override is not SeriesStatusOverride.ENDED
            )


@pytest.mark.asyncio
async def test_global_wanted_targets_include_one_issue_from_multiple_monitored_arcs(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with db_factory() as session:
        series = Series(
            comicvine_id=111,
            title="Unmonitored Canonical Series",
            sort_title="unmonitored canonical series",
            year_start=2026,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=False,
            issue_count=1,
        )
        session.add(series)
        await session.flush()
        issue = Issue(
            series_id=series.id,
            comicvine_id=211,
            issue_number=1.0,
            issue_number_text="1",
            # Arc monitoring is independent from canonical series monitoring;
            # importing the membership need not rewrite the series-owned state.
            status=IssueStatus.SKIPPED,
            issue_type=IssueType.ISSUE,
        )
        enabled = StoryArc(
            name="Enabled Arc",
            monitored=True,
            search_missing=False,
        )
        also_enabled = StoryArc(
            name="Also Enabled Arc",
            monitored=True,
            search_missing=False,
        )
        disabled = StoryArc(
            name="Disabled Arc",
            monitored=False,
            search_missing=True,
        )
        session.add_all([issue, enabled, also_enabled, disabled])
        await session.flush()
        session.add_all(
            [
                IssueStoryArc(
                    issue_id=issue.id,
                    story_arc_id=arc.id,
                    sequence_number=index,
                    source_ordinal=index,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                    sync_eligible=True,
                )
                for index, arc in enumerate((enabled, also_enabled, disabled), start=1)
            ]
        )
        await session.commit()

        targets = await load_wanted_issue_search_targets(session, limit=10)

        enabled.monitored = False
        also_enabled.monitored = False
        await session.flush()
        targets_after_disabling = await load_wanted_issue_search_targets(session, limit=10)

    assert [target.issue_id for target in targets] == [issue.id]
    assert targets_after_disabling == []
    assert issue.status == IssueStatus.SKIPPED


@pytest.mark.asyncio
async def test_arc_monitoring_searches_released_members_without_legacy_flags(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    today = date.today()
    async with db_factory() as session:
        series = Series(
            comicvine_id=112,
            title="Upcoming Arc Series",
            sort_title="upcoming arc series",
            year_start=today.year,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=False,
            issue_count=3,
        )
        session.add(series)
        await session.flush()
        upcoming = Issue(
            series_id=series.id,
            comicvine_id=212,
            issue_number=1.0,
            issue_number_text="1",
            status=IssueStatus.SKIPPED,
            issue_type=IssueType.ISSUE,
            release_date=today + timedelta(days=7),
        )
        released = Issue(
            series_id=series.id,
            comicvine_id=213,
            issue_number=2.0,
            issue_number_text="2",
            status=IssueStatus.SKIPPED,
            issue_type=IssueType.ISSUE,
            release_date=today + timedelta(days=60),
            store_date=today,
        )
        undated = Issue(
            series_id=series.id,
            comicvine_id=214,
            issue_number=3.0,
            issue_number_text="3",
            status=IssueStatus.SKIPPED,
            issue_type=IssueType.ISSUE,
        )
        arc = StoryArc(
            name="Upcoming Only Arc",
            monitored=True,
            search_missing=False,
            include_upcoming=True,
        )
        session.add_all([upcoming, released, undated, arc])
        await session.flush()
        session.add_all(
            [
                IssueStoryArc(
                    issue_id=issue.id,
                    story_arc_id=arc.id,
                    sequence_number=index,
                    source_ordinal=index,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                )
                for index, issue in enumerate((upcoming, released, undated), start=1)
            ]
        )
        await session.commit()

        targets = await load_wanted_issue_search_targets(session, limit=10)

    assert [target.issue_id for target in targets] == [released.id, undated.id]


@pytest.mark.asyncio
async def test_global_wanted_targets_skip_pending_intervention_matches(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with db_factory() as session:
        series = Series(
            comicvine_id=301,
            title="Fair Sweep",
            sort_title="fair sweep",
            year_start=2026,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=True,
            issue_count=2,
        )
        session.add(series)
        await session.flush()
        pending_issue = Issue(
            series_id=series.id,
            comicvine_id=401,
            issue_number=1.0,
            title="Issue #1",
            status=IssueStatus.WANTED,
            issue_type=IssueType.ISSUE,
        )
        next_issue = Issue(
            series_id=series.id,
            comicvine_id=402,
            issue_number=2.0,
            title="Issue #2",
            status=IssueStatus.WANTED,
            issue_type=IssueType.ISSUE,
        )
        session.add_all([pending_issue, next_issue])
        await session.flush()
        session.add(
            PendingMatch(
                issue_id=pending_issue.id,
                release_title="Fair Sweep 001",
                download_url="https://example.test/fair-sweep-001",
                confidence="medium",
                status=PendingMatchStatus.PENDING,
            )
        )
        await session.commit()

        targets = await load_wanted_issue_search_targets(session, limit=10)

    assert [target.issue_id for target in targets] == [next_issue.id]


@pytest.mark.asyncio
async def test_global_wanted_targets_resume_after_cursor(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with db_factory() as session:
        first_series = Series(
            comicvine_id=501,
            title="First Sweep",
            sort_title="first sweep",
            year_start=2026,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=True,
            issue_count=2,
        )
        second_series = Series(
            comicvine_id=502,
            title="Second Sweep",
            sort_title="second sweep",
            year_start=2026,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=True,
            issue_count=1,
        )
        session.add_all([first_series, second_series])
        await session.flush()
        first_issue = Issue(
            series_id=first_series.id,
            comicvine_id=601,
            issue_number=1.0,
            title="Issue #1",
            status=IssueStatus.WANTED,
            issue_type=IssueType.ISSUE,
        )
        second_issue = Issue(
            series_id=first_series.id,
            comicvine_id=602,
            issue_number=2.0,
            title="Issue #2",
            status=IssueStatus.WANTED,
            issue_type=IssueType.ISSUE,
        )
        third_issue = Issue(
            series_id=second_series.id,
            comicvine_id=603,
            issue_number=1.0,
            title="Issue #1",
            status=IssueStatus.WANTED,
            issue_type=IssueType.ISSUE,
        )
        session.add_all([first_issue, second_issue, third_issue])
        await session.commit()

        targets = await load_wanted_issue_search_targets(
            session,
            limit=2,
            after=(first_series.id, first_issue.issue_number, first_issue.id),
        )

    assert [target.issue_id for target in targets] == [second_issue.id, third_issue.id]


@pytest.mark.parametrize(
    ("title", "kind", "number", "expected"),
    [
        ("The Immortal Thor Annual", IssueType.ANNUAL, 1, "Immortal Thor Annual 001"),
        ("An Unusual Tale", IssueType.ISSUE, 2, "Unusual Tale 002"),
        ("A Small Town", IssueType.ISSUE, 3, "Small Town 003"),
        (
            "Batman: The Long Halloween - The Last Halloween Batman Day Special Edition",
            IssueType.SPECIAL,
            0,
            "Batman The Long Halloween - The Last Halloween 000",
        ),
        ("Monstress", IssueType.TPB, 1, "Monstress v01"),
        ("The Ultimates by Deniz Camp", IssueType.VOLUME, 4, "Ultimates by Deniz Camp Vol 04"),
    ],
)
def test_deep_search_adds_bounded_title_and_volume_variants(title, kind, number, expected):
    target = _make_target(
        series_title=title, issue_type=kind, issue_number=number, issue_title=None
    )
    service = SearchService(ProviderRegistry())
    fast = service._build_issue_queries(target, mode="fast")
    deep = service._build_issue_queries(target, mode="deep")
    assert len(fast) <= 6 and len(deep) <= 12
    assert expected not in {q.series_title for q in fast}
    assert expected in {q.series_title for q in deep}
    assert target.series_title == title


def test_discovery_does_not_add_a_second_year_or_erase_identity_tokens():
    service = SearchService(ProviderRegistry())
    annual = _make_target(
        series_title="Batman/Superman: World's Finest 2024 Annual",
        issue_type=IssueType.ANNUAL,
        series_year=2022,
        release_year=2024,
        issue_title=None,
    )
    for mode in ("fast", "deep"):
        titles = [q.series_title for q in service._build_issue_queries(annual, mode=mode)]
        assert all(t.count("2024") == 1 and "2022" not in t for t in titles)
    special = replace(annual, series_title="The Event Special Edition", issue_number_text="1AU")
    titles = [q.series_title for q in service._build_issue_queries(special, mode="deep")]
    assert "Event Special Edition Annual 1AU" in titles
    assert not any(t.endswith(" 001") or t == "Event 1AU" for t in titles)
    volume = replace(annual, series_title="2000 AD", issue_type=IssueType.ISSUE)
    assert "2000 AD 2022" in {
        q.series_title for q in service._build_issue_queries(volume, mode="deep")
    }


def test_promotional_suffix_repeats_the_event_not_an_edition_identifier():
    target = _make_target(
        series_title="Superman: The Anniversary Superman Day Special Edition",
        issue_number=0,
        issue_type=IssueType.SPECIAL,
        issue_title=None,
    )
    service = SearchService(ProviderRegistry())
    terms = [q.series_title for q in service._build_issue_queries(target, mode="deep")]
    assert "Superman The Anniversary 000" in terms
    assert "Superman The Anniversary Superman Day Special Edition 000" in terms
    other = replace(target, series_title="Judgment Day Special Edition")
    assert not any(
        q.series_title == "Judgment 000" for q in service._build_issue_queries(other, mode="deep")
    )


@pytest.mark.parametrize(
    ("kind", "title", "limits", "suspect_mb", "plausible_mb"),
    [
        (IssueType.TPB, "Monstress v01 (2016)", {}, 1, 497),
        (IssueType.HC, "Monstress HC (2016)", {"warn_collection_mb": 100}, 75, 150),
        (IssueType.ISSUE, "Monstress 001 (2016)", {"warn_issue_mb": 200}, 250, 65),
    ],
)
async def test_duplicates_prefer_plausible_sizes_within_and_across_passes(
    db_factory, monkeypatch, kind, title, limits, suspect_mb, plausible_mb
):
    service = SearchService(ProviderRegistry())
    target = _make_target(
        series_title="Monstress", issue_type=kind, series_year=2016, issue_title=None
    )
    popular = replace(
        _make_release(title, grabs=999, download_url="https://example.com/suspect"),
        size_bytes=suspect_mb * 1024**2,
    )
    plausible = replace(
        _make_release(title, grabs=1, download_url="https://example.com/plausible"),
        size_bytes=plausible_mb * 1024**2,
    )
    better = replace(plausible, download_url="https://example.com/better", grabs=2)
    batch = [popular, plausible]

    async def search(query, **kwargs):
        return batch

    monkeypatch.setattr(service, "_search_indexers", search)
    attempts = SearchAttempts()
    async with db_factory() as session:
        fast = await service.search_issue_target(
            session, target, mode="fast", attempts=attempts, validator_kwargs=limits
        )
        assert fast.raw_results == [plausible]
        batch[:] = [popular]
        deep = await service.search_issue_target(
            session, target, mode="deep", attempts=attempts, validator_kwargs=limits
        )
        assert deep.raw_results == [plausible]
        batch[:] = [better, plausible, popular]
        rerun = await service.search_issue_target(session, target, validator_kwargs=limits)
        assert rerun.raw_results == [better]


@pytest.mark.parametrize(
    ("year", "number", "kind", "ambiguous"),
    [
        (2002, "10", IssueType.ISSUE, True),
        (2025, "10", IssueType.ISSUE, False),
        (2002, "10A", IssueType.ISSUE, False),
        (2002, "10", IssueType.ANNUAL, False),
    ],
)
async def test_library_run_requires_an_overlapping_exact_issue(
    db_factory, year, number, kind, ambiguous
):
    ids = await _seed_search_rows(db_factory)
    async with db_factory() as session:
        peer = await session.get(Issue, ids["stale_issue_id"])
        series = await session.get(Series, peer.series_id)
        series.year_start = year
        series.alternate_names = ["Absolute Superman"]
        peer.issue_number = 10
        peer.issue_number_text = number
        peer.issue_type = kind
        await session.flush()
        target = await load_issue_search_target(session, ids["skipped_issue_id"])
        assert target.multiple_series_runs is ambiguous


async def test_other_library_run_keeps_undated_fast_hit_for_review_and_continues(
    db_factory, monkeypatch
):
    ids = await _seed_search_rows(db_factory)
    service = SearchService(ProviderRegistry())
    async with db_factory() as session:
        other = await session.get(Issue, ids["stale_issue_id"])
        assert other is not None
        series = await session.get(Series, other.series_id)
        assert series is not None
        series.title = "The Absolute Superman"
        series.year_start = 2002
        other.issue_number = 10
        other.issue_number_text = "10"
        await session.commit()
        target = await load_issue_search_target(session, ids["skipped_issue_id"])
        assert target is not None
        unknown = _make_release("Absolute Superman 010")
        correct = _make_release("Absolute Superman 010 (2025)")
        batch = AsyncMock(side_effect=[([unknown], {}, []), ([correct], {}, [])])
        monkeypatch.setattr(service, "_run_query_batch_with_provenance", batch)
        outcome = await service.search_issue_target_quick_first(session, target)
    assert outcome.best_release == correct
    assert [v.release for v in outcome.matched if v.review_reason] == [unknown]
    assert batch.await_count == 2


async def test_review_only_special_does_not_hide_labeled_deep_match(db_factory, monkeypatch):
    service = SearchService(ProviderRegistry())
    target = _make_target(
        series_title="Batman: The Long Halloween - The Last Halloween Batman Day Special Edition",
        issue_type=IssueType.SPECIAL,
        issue_number=0,
        series_year=2024,
        issue_title=None,
    )
    single = _make_release("Batman - The Long Halloween - The Last Halloween 000 (2024)")
    special = _make_release(f"{target.series_title} 000 (2024)")
    batch = AsyncMock(side_effect=[([single], {}, []), ([special], {}, [])])
    monkeypatch.setattr(service, "_run_query_batch_with_provenance", batch)
    async with db_factory() as session:
        outcome = await service.search_issue_target_quick_first(session, target)
    assert outcome.best_release == special
    assert [v.release for v in outcome.matched if v.review_reason] == [single]
    assert batch.await_count == 2


async def test_rejected_results_trigger_unique_review_only_fallback(db_factory, monkeypatch):
    service = SearchService(ProviderRegistry(), ignore_indexer_backoff=True)
    target = _make_target()
    wrong = _make_release("Absolute Superman 014 (2025)")
    correct = _make_release("Absolute Superman 001 (2025)")
    sent = []

    async def search(query, **kwargs):
        sent.append(query.series_title)
        return [correct] if query.series_title == "Absolute Superman" else [wrong]

    monkeypatch.setattr(service, "_search_indexers", search)
    async with db_factory() as session:
        for _ in range(2):
            sent.clear()
            outcome = await service.search_issue_target_quick_first(session, target)
            assert outcome.used_fallback
            assert sent[-1] == "Absolute Superman"
            assert len(set(sent)) == len(sent) == outcome.query_count
            assert [v.release for v in outcome.rejected] == [wrong]
            assert [v.release for v in outcome.matched] == [correct]
            assert outcome.matched[0].review_reason
            assert outcome.search_details["search_passes"] == 3
            assert [d["query"] for d in outcome.search_details["query_diagnostics"]] == sent


async def test_successful_deep_pass_validates_once_and_skips_fallback(db_factory, monkeypatch):
    service = SearchService(ProviderRegistry())
    release = _make_release("Absolute Superman 001 (2025)")
    batch = AsyncMock(return_value=([release], {}, []))
    monkeypatch.setattr(service, "_run_query_batch_with_provenance", batch)
    validator = search_service.ReleaseValidator()
    spy = MagicMock(wraps=validator)
    monkeypatch.setattr(search_service, "ReleaseValidator", lambda **kwargs: spy)
    async with db_factory() as session:
        outcome = await service.search_issue_target(
            session,
            _make_target(),
            mode="deep",
            auto_fallback=True,
            source_priority=["usenet", "torrent"],
        )
    assert outcome.matched and not outcome.used_fallback
    batch.assert_awaited_once()
    spy.validate_all_results.assert_called_once()


async def test_empty_collection_does_not_resend_plain_title_as_fallback(db_factory, monkeypatch):
    service = SearchService(ProviderRegistry(), ignore_indexer_backoff=True)
    target = _make_target(series_title="Monstress", issue_type=IssueType.TPB, issue_title=None)
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(service, "_search_indexers", search)
    async with db_factory() as session:
        outcome = await service.search_issue_target_quick_first(session, target)
    sent = [call.args[0].series_title for call in search.await_args_list]
    assert "Monstress" in sent
    assert len(sent) == len(set(sent)) == outcome.query_count
    assert not outcome.used_fallback


def test_issue_query_builders_cover_fast_deep_and_fallback_variants() -> None:
    service = SearchService(ProviderRegistry())
    standard_target = _make_target(
        series_title="Absolute Flash",
        issue_number=1.0,
        issue_type=IssueType.ISSUE,
    )
    collection_target = _make_target(
        issue_type=IssueType.TPB,
        issue_title="Vol. 1: All Weather Turns To Storm",
        issue_number=1.0,
    )

    standard_fast_queries = service._build_issue_queries(standard_target, mode="fast")
    assert [(query.series_title, query.issue_number) for query in standard_fast_queries] == [
        ("Absolute Flash 1", None),
        ("Absolute Flash 01", None),
        ("Absolute Flash #01", None),
        ("Absolute Flash 001", None),
        ("Absolute Flash #001", None),
    ]

    fast_queries = service._build_issue_queries(collection_target, mode="fast")
    assert [(query.series_title, query.issue_number) for query in fast_queries] == [
        ("Absolute Superman Vol 1 All Weather Turns To Storm", None),
        ("Absolute Superman TPB 1", None),
        ("Absolute Superman Vol 1", None),
    ]

    deep_queries = service._build_issue_queries(collection_target, mode="deep")
    deep_titles = {query.series_title for query in deep_queries}
    assert "Absolute Superman TPB 1" in deep_titles
    assert "Absolute Superman Vol 1" in deep_titles
    assert "Absolute Superman" in deep_titles
    assert "Absolute Superman 2025" in deep_titles
    assert "Absolute Superman All Weather Turns To Storm" in deep_titles
    assert all(query.issue_number is None for query in deep_queries)

    generic_queries = service._build_issue_queries(
        collection_target,
        mode="deep",
        force_generic=True,
    )
    assert [query.series_title for query in generic_queries] == [
        "Absolute Superman 1",
        "Absolute Superman 01",
        "Absolute Superman #01",
        "Absolute Superman 001",
        "Absolute Superman #001",
    ]

    collection_fallback = service._build_auto_fallback_queries(collection_target)
    assert [query.series_title for query in collection_fallback] == ["Absolute Superman"]

    standard_fallback = service._build_auto_fallback_queries(_make_target())
    assert [query.series_title for query in standard_fallback] == ["Absolute Superman"]


def test_fast_wanted_queries_keep_typed_and_collection_searches_bounded() -> None:
    service = SearchService(ProviderRegistry())

    standard_queries = service._build_issue_queries(
        _make_target(
            series_title="Absolute Flash",
            issue_number=1.0,
            issue_type=IssueType.ISSUE,
        ),
        mode="fast",
    )
    annual_queries = service._build_issue_queries(
        _make_target(
            series_title="Batman Annual",
            issue_number=1.0,
            issue_type=IssueType.ANNUAL,
        ),
        mode="fast",
    )
    tpb_queries = service._build_issue_queries(
        _make_target(
            series_title="Absolute Superman",
            issue_number=1.0,
            issue_type=IssueType.TPB,
            issue_title="Vol. 1: All Weather Turns To Storm",
        ),
        mode="fast",
    )

    assert [query.series_title for query in standard_queries] == [
        "Absolute Flash 1",
        "Absolute Flash 01",
        "Absolute Flash #01",
        "Absolute Flash 001",
        "Absolute Flash #001",
    ]
    assert [(query.series_title, query.issue_number) for query in annual_queries] == [
        ("Batman Annual", 1.0)
    ]
    assert [(query.series_title, query.issue_number) for query in tpb_queries] == [
        ("Absolute Superman Vol 1 All Weather Turns To Storm", None),
        ("Absolute Superman TPB 1", None),
        ("Absolute Superman Vol 1", None),
    ]


def test_collection_queries_use_release_year_and_ignore_generic_issue_titles() -> None:
    service = SearchService(ProviderRegistry())
    immortal_thor = _make_target(
        series_title="Immortal Thor",
        issue_number=3.0,
        issue_type=IssueType.VOLUME,
        issue_title="Vol. 3: The End of All Songs",
        series_year=2024,
        release_year=2025,
    )
    generic_title = _make_target(
        series_title="Immortal Thor",
        issue_number=3.0,
        issue_type=IssueType.TPB,
        issue_title="HC/TPB",
        series_year=2024,
        release_year=2025,
    )

    title_queries = service._build_issue_queries(immortal_thor, mode="fast")
    generic_queries = service._build_issue_queries(generic_title, mode="fast")

    assert [query.series_title for query in title_queries] == [
        "Immortal Thor Vol 3 The End of All Songs",
        "Immortal Thor Vol 3",
        "Immortal Thor Volume 3",
    ]
    assert {query.year for query in title_queries} == {2025}
    assert [query.series_title for query in generic_queries] == [
        "Immortal Thor TPB 3",
        "Immortal Thor Vol 3",
    ]
    assert all("HC/TPB" not in query.series_title for query in generic_queries)


def test_deduping_and_min_score_filtering_cover_edge_cases() -> None:
    original = _make_release(
        "Absolute Superman 009",
        download_url="https://example.com/original",
        grabs=5,
    )
    better = _make_release(
        " Absolute Superman 009 ",
        download_url="https://example.com/better",
        grabs=25,
    )
    duplicate_url = _make_release(
        "Absolute Superman 009",
        download_url="https://example.com/better",
        grabs=100,
    )

    deduped = _dedupe_release_results([original, better, duplicate_url])
    assert deduped == [better]

    validation = SimpleNamespace(
        review_reason=None,
        matching_type=None,
        release_language=None,
        release=better,
        confidence=MatchConfidence.LOW,
    )
    assert _select_best_validation([validation], min_score=10_000) is None


@pytest.mark.asyncio
async def test_run_query_batch_and_search_targets_cover_concurrency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SearchService(ProviderRegistry())
    query_a = SearchQuery(series_title="Absolute Superman", issue_number=1.0)
    query_b = SearchQuery(series_title="Absolute Superman TPB", issue_number=None)
    overlapping = _make_release("Absolute Superman 001", download_url="https://example.com/a")
    better = _make_release(
        "Absolute Superman 001",
        download_url="https://example.com/b",
        grabs=99,
    )

    async def fake_search_indexers(
        query: SearchQuery,
        *,
        indexer_configs: dict[int, object] | None = None,
    ) -> list[ReleaseResult]:
        if query.series_title == "Absolute Superman":
            return [overlapping]
        return [better]

    monkeypatch.setattr(service, "_search_indexers", fake_search_indexers)
    combined = await service._run_query_batch([query_a, query_b])
    assert combined == [better]

    empty = await service.search_targets(
        object(),
        [],
        mode="fast",
        concurrency=3,
    )
    assert empty == []

    in_flight = 0
    max_in_flight = 0

    async def fake_search_issue_target(  # type: ignore[no-untyped-def]
        self,
        session,
        target,
        **kwargs,
    ) -> IssueSearchOutcome:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0)
        in_flight -= 1
        return _make_outcome(target)

    monkeypatch.setattr(
        service,
        "search_issue_target",
        MethodType(fake_search_issue_target, service),
    )
    targets = [_make_target(issue_id=issue_id) for issue_id in (1, 2, 3)]
    outcomes = await service.search_targets(
        object(),
        targets,
        mode="fast",
        concurrency=2,
    )
    assert [outcome.target.issue_id for outcome in outcomes] == [1, 2, 3]
    assert max_in_flight == 2


@pytest.mark.asyncio
async def test_search_targets_serialize_outcome_callbacks_without_serializing_searches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SearchService(ProviderRegistry())
    search_in_flight = 0
    max_search_in_flight = 0
    callback_in_flight = 0
    max_callback_in_flight = 0

    async def fake_search_issue_target(  # type: ignore[no-untyped-def]
        self,
        session,
        target,
        **kwargs,
    ) -> IssueSearchOutcome:
        nonlocal max_search_in_flight, search_in_flight
        search_in_flight += 1
        max_search_in_flight = max(max_search_in_flight, search_in_flight)
        await asyncio.sleep(0.01)
        search_in_flight -= 1
        return _make_outcome(target)

    async def process_outcome(outcome: IssueSearchOutcome) -> None:
        nonlocal callback_in_flight, max_callback_in_flight
        callback_in_flight += 1
        max_callback_in_flight = max(max_callback_in_flight, callback_in_flight)
        await asyncio.sleep(0.01)
        callback_in_flight -= 1

    monkeypatch.setattr(
        service,
        "search_issue_target",
        MethodType(fake_search_issue_target, service),
    )
    targets = [_make_target(issue_id=issue_id) for issue_id in (1, 2, 3)]

    await service.search_targets_quick_first(
        object(),
        targets,
        concurrency=3,
        on_outcome=process_outcome,
    )

    assert max_search_in_flight == 3
    assert max_callback_in_flight == 1


@pytest.mark.asyncio
async def test_slow_outcome_callback_does_not_consume_search_concurrency_slot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SearchService(ProviderRegistry())
    searched_issue_ids: list[int] = []
    all_searches_started = asyncio.Event()
    callback_started = asyncio.Event()
    release_callback = asyncio.Event()

    async def fake_search_issue_target(  # type: ignore[no-untyped-def]
        self,
        session,
        target,
        **kwargs,
    ) -> IssueSearchOutcome:
        searched_issue_ids.append(target.issue_id)
        if len(searched_issue_ids) == 4:
            all_searches_started.set()
        await asyncio.sleep(0)
        return _make_outcome(target, _make_release(f"Series {target.issue_id}"))

    async def process_outcome(outcome: IssueSearchOutcome) -> None:
        callback_started.set()
        await release_callback.wait()

    monkeypatch.setattr(
        service,
        "search_issue_target",
        MethodType(fake_search_issue_target, service),
    )
    targets = [_make_target(issue_id=issue_id) for issue_id in (1, 2, 3, 4)]
    search_task = asyncio.create_task(
        service.search_targets_quick_first(
            object(),
            targets,
            concurrency=2,
            on_outcome=process_outcome,
        )
    )

    await asyncio.wait_for(callback_started.wait(), timeout=1)
    try:
        await asyncio.wait_for(all_searches_started.wait(), timeout=0.1)
    finally:
        release_callback.set()
        await search_task

    assert sorted(searched_issue_ids) == [1, 2, 3, 4]


@pytest.mark.asyncio
async def test_search_targets_serialize_shared_session_filtering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SearchService(ProviderRegistry())
    query_in_flight = 0
    max_query_in_flight = 0
    filter_in_flight = 0
    max_filter_in_flight = 0

    async def run_query_batch(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        nonlocal max_query_in_flight, query_in_flight
        query_in_flight += 1
        max_query_in_flight = max(max_query_in_flight, query_in_flight)
        await asyncio.sleep(0.01)
        query_in_flight -= 1
        return [], {}, []

    async def filter_results(
        session: object, results: list[ReleaseResult], *, issue_id: int
    ) -> list[ReleaseResult]:
        nonlocal filter_in_flight, max_filter_in_flight
        assert issue_id in {1, 2, 3}
        filter_in_flight += 1
        max_filter_in_flight = max(max_filter_in_flight, filter_in_flight)
        await asyncio.sleep(0.01)
        filter_in_flight -= 1
        return results

    blocklist_service = __import__(
        "pullbox.services.blocklist_service",
        fromlist=["BlocklistService"],
    ).BlocklistService
    monkeypatch.setattr(service, "_run_query_batch_with_provenance", run_query_batch)
    monkeypatch.setattr(blocklist_service, "filter_results", filter_results)
    targets = [_make_target(issue_id=issue_id) for issue_id in (1, 2, 3)]

    await service.search_targets(
        object(),
        targets,
        mode="fast",
        concurrency=3,
    )

    assert max_query_in_flight == 3
    assert max_filter_in_flight == 1


@pytest.mark.asyncio
async def test_search_indexers_coalesces_identical_inflight_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SearchService(ProviderRegistry())
    query = SearchQuery(series_title="Absolute Flash #001", issue_number=None, year=2025)
    release = _make_release("Absolute Flash #001 (2025).cbz")
    call_count = 0

    async def fake_search_indexers(*args: object, **kwargs: object) -> list[ReleaseResult]:
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0)
        return [release]

    monkeypatch.setattr(search_service._search_indexers, "search_indexers", fake_search_indexers)

    first, second = await asyncio.gather(service.search(query), service.search(query))
    third = await service.search(query)

    assert first == [release]
    assert second == [release]
    assert third == [release]
    assert call_count == 1


@pytest.mark.asyncio
async def test_search_indexers_reuses_short_ttl_cache_across_configured_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_a = SearchService(ProviderRegistry())
    service_b = SearchService(ProviderRegistry())
    query = SearchQuery(series_title="Absolute Flash #001", issue_number=None, year=2025)
    release = _make_release("Absolute Flash #001 (2025).cbz")
    call_count = 0
    config = IndexerConfig(
        name="Local Prowlarr",
        indexer_type=IndexerType.PROWLARR,
        url="http://prowlarr:9696",
        api_key="test",
        enabled=True,
        priority=1,
        categories="7030",
    )
    config.disabled_until = None
    indexer_configs = cast("dict[int, IndexerConfig]", {1: config})

    async def fake_search_indexers(*args: object, **kwargs: object) -> list[ReleaseResult]:
        nonlocal call_count
        call_count += 1
        return [release]

    monkeypatch.setattr(search_service._search_indexers, "search_indexers", fake_search_indexers)

    first = await service_a.search(query, indexer_configs=indexer_configs)
    second = await service_b.search(query, indexer_configs=indexer_configs)

    assert first == [release]
    assert second == [release]
    assert call_count == 1


@pytest.mark.asyncio
async def test_search_indexers_coalesces_configured_inflight_across_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_a = SearchService(ProviderRegistry())
    service_b = SearchService(ProviderRegistry())
    query = SearchQuery(series_title="Absolute Batman #001", issue_number=None, year=2024)
    release = _make_release("Absolute Batman #001 (2024).cbz")
    call_count = 0
    config = IndexerConfig(
        name="Local Prowlarr",
        indexer_type=IndexerType.PROWLARR,
        url="http://prowlarr:9696",
        api_key="test",
        enabled=True,
        priority=1,
        categories="7030",
    )
    config.disabled_until = None
    indexer_configs = cast("dict[int, IndexerConfig]", {1: config})

    async def fake_search_indexers(*args: object, **kwargs: object) -> list[ReleaseResult]:
        nonlocal call_count
        call_count += 1
        await asyncio.sleep(0)
        return [release]

    monkeypatch.setattr(search_service._search_indexers, "search_indexers", fake_search_indexers)

    first, second = await asyncio.gather(
        service_a.search(query, indexer_configs=indexer_configs),
        service_b.search(query, indexer_configs=indexer_configs),
    )

    assert first == [release]
    assert second == [release]
    assert call_count == 1


@pytest.mark.asyncio
async def test_search_indexers_keeps_unconfigured_registries_cache_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service_a = SearchService(ProviderRegistry())
    service_b = SearchService(ProviderRegistry())
    query = SearchQuery(series_title="Absolute Flash #001", issue_number=None, year=2025)
    release = _make_release("Absolute Flash #001 (2025).cbz")
    call_count = 0

    async def fake_search_indexers(*args: object, **kwargs: object) -> list[ReleaseResult]:
        nonlocal call_count
        call_count += 1
        return [release]

    monkeypatch.setattr(search_service._search_indexers, "search_indexers", fake_search_indexers)

    first = await service_a.search(query)
    second = await service_b.search(query)

    assert first == [release]
    assert second == [release]
    assert call_count == 2


@pytest.mark.asyncio
async def test_query_variants_count_as_one_indexer_failure() -> None:
    indexer = AsyncMock()
    indexer.name = "NZBgeek"
    indexer.search = AsyncMock(side_effect=TimeoutError("Prowlarr restarted"))
    registry = ProviderRegistry()
    registry.register_indexer(1, indexer)
    config = IndexerConfig(
        name="NZBgeek",
        indexer_type=IndexerType.NEWZNAB,
        url="https://prowlarr.test/15",
        api_key="encrypted",
        failure_count=0,
    )
    config.disabled_until = None
    service = SearchService(registry)
    queries = [
        SearchQuery(series_title=query)
        for query in (
            "Infernal Hulk 1",
            "Infernal Hulk 01",
            "Infernal Hulk #01",
            "Infernal Hulk 001",
            "Infernal Hulk #001",
        )
    ]

    results = await service._run_query_batch(queries, indexer_configs={1: config})

    assert results == []
    assert indexer.search.await_count == 5
    assert config.failure_count == 1
    assert config.disabled_until is None


@pytest.mark.asyncio
async def test_manual_search_bypasses_backoff_and_automated_empty_cache() -> None:
    release = _make_release("Infernal Hulk 001 [2026] [Digital].cbz")
    indexer = AsyncMock()
    indexer.name = "NZBgeek"
    indexer.search = AsyncMock(return_value=[release])
    registry = ProviderRegistry()
    registry.register_indexer(1, indexer)
    config = IndexerConfig(
        name="NZBgeek",
        indexer_type=IndexerType.NEWZNAB,
        url="https://prowlarr.test/15",
        api_key="encrypted",
        priority=7,
        failure_count=3,
    )
    config.disabled_until = datetime.now(UTC) + timedelta(hours=2)
    indexer_configs = {1: config}
    query = SearchQuery(series_title="Infernal Hulk", issue_number=1, year=2026)

    automated = SearchService(registry)
    assert await automated.search(query, indexer_configs=indexer_configs) == []

    manual = SearchService(registry, ignore_indexer_backoff=True)
    results = await manual.search(query, indexer_configs=indexer_configs)

    assert results == [replace(release, indexer_id=1, ranking_priority=7)]
    assert getattr(results[0], "ranking_priority", None) == 7
    indexer.search.assert_awaited_once()
    assert config.failure_count == 0
    assert config.disabled_until is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["fast", "deep"])
@pytest.mark.parametrize("issue_number", [2487, 2489, 2490])
@pytest.mark.parametrize("release_year", [2026, None])
async def test_four_digit_issues_match_in_manual_and_automated_search(
    monkeypatch: pytest.MonkeyPatch, mode: str, issue_number: int, release_year: int | None
) -> None:
    from pullbox.services.blocklist_service import BlocklistService

    service = SearchService(ProviderRegistry())
    target = replace(
        _make_target(
            series_title="2000 AD",
            issue_number=float(issue_number),
            series_year=1977,
            release_year=release_year,
        ),
        series_continuing=True,
    )
    correct = _make_release(f"2000AD {issue_number} [2026] [Digital-Empire]")
    results = [
        _make_release(f"2000AD {issue_number + 1} [2026] [Digital-Empire]"),
        _make_release(f"2000AD Annual {issue_number} [2026] [Digital-Empire]"),
        _make_release(f"Another Series {issue_number} [2026] [Digital-Empire]"),
        correct,
    ]
    monkeypatch.setattr(BlocklistService, "filter_results", AsyncMock(return_value=results))
    monkeypatch.setattr(
        service, "_run_query_batch_with_provenance", AsyncMock(return_value=(results, {}, []))
    )
    outcome = await service.search_issue_target(MagicMock(), target, mode=mode)
    assert outcome.best_release is correct
    assert len(outcome.matched) == 1
    assert len(outcome.rejected) == 3
    matched = outcome.matched[0]
    expected_confidence = MatchConfidence.HIGH if release_year else MatchConfidence.MEDIUM
    assert matched.confidence is expected_confidence
    assert matched.series_similarity == 1.0
    assert matched.parsed.series_name == "2000AD"
    assert matched.parsed.issue_number == issue_number
    assert outcome.search_details["matched"][0]["parsed_issue"] == issue_number
    assert outcome.search_details["rejected_count"] == 3
    assert outcome.search_details["matched"][0]["year_match_basis"] == (
        "publication_year" if release_year else "series_window"
    )

    download_service = AsyncMock()
    intervention_service = AsyncMock()
    intervention_service.has_pending_for_issue.return_value = False
    routed = await route_search_acquisition(
        MagicMock(scalar=AsyncMock(return_value=None)),
        outcome=outcome,
        search_log_id=1,
        eval_kwargs={},
        type_thresholds={"issue": "high"},
        download_service=download_service,
        intervention_service=intervention_service,
        runner=None,
    )
    if release_year:
        assert routed.action_status == "downloading"
        assert routed.grabbed == 1
        download_service.send_to_client.assert_awaited_once()
        assert download_service.send_to_client.await_args.args[1] is correct
        intervention_service.create_pending_match.assert_not_awaited()
    else:
        assert routed.action_status == "queued"
        assert routed.queued == 1
        intervention_service.create_pending_match.assert_awaited_once()
        assert intervention_service.create_pending_match.await_args.args[2] is correct
        download_service.send_to_client.assert_not_awaited()


@pytest.mark.parametrize("mode", ["fast", "deep"])
@pytest.mark.parametrize("is_torrent", [False, True])
@pytest.mark.parametrize("wanted", ["13A", "13B", "13C"])
async def test_lettered_issues_match_exactly_in_manual_and_automatic_search(
    monkeypatch: pytest.MonkeyPatch, mode: str, is_torrent: bool, wanted: str
) -> None:
    from pullbox.services.blocklist_service import BlocklistService

    service = SearchService(ProviderRegistry())
    target = replace(
        _make_target(series_title="Gen13", issue_number=13, series_year=1996),
        issue_number_text=wanted,
    )
    results = [
        _make_release(f"Gen13 #{number} (1996)", is_torrent=is_torrent)
        for number in ["13", "13A", "13B", "13C"]
    ]
    monkeypatch.setattr(BlocklistService, "filter_results", AsyncMock(return_value=results))
    monkeypatch.setattr(
        service, "_run_query_batch_with_provenance", AsyncMock(return_value=(results, {}, []))
    )
    outcome = await service.search_issue_target(MagicMock(), target, mode=mode)
    assert len(outcome.matched) == 1
    assert outcome.matched[0].parsed.issue_number_text == wanted
    assert outcome.best_release is outcome.matched[0].release
    assert outcome.best_validation.confidence == MatchConfidence.HIGH
    assert len(outcome.rejected) == 3

    download_service = AsyncMock()
    intervention_service = AsyncMock()
    intervention_service.has_pending_for_issue.return_value = False
    routed = await route_search_acquisition(
        MagicMock(scalar=AsyncMock(return_value=None)),
        outcome=outcome,
        search_log_id=1,
        eval_kwargs={},
        type_thresholds={"issue": "high"},
        download_service=download_service,
        intervention_service=intervention_service,
        runner=None,
    )
    assert routed.action_status == "downloading"
    assert routed.grabbed == 1
    download_service.send_to_client.assert_awaited_once()
    assert download_service.send_to_client.await_args.args[1] is outcome.best_release
    intervention_service.create_pending_match.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("prefer_series", [True, False])
async def test_series_language_ranks_per_target_without_changing_the_shared_options(
    db_factory,
    monkeypatch,
    prefer_series,
):
    from pullbox.services.search_scoring import build_eval_kwargs
    from pullbox.services.search_source_selection import rank_search_sources

    service = SearchService(ProviderRegistry())
    options = build_eval_kwargs(
        {
            "preferred_language": "English",
            "search_prefer_series_language": str(prefer_series).lower(),
        }
    )
    original = options.copy()
    english = _make_release("Absolute Superman 001 (2025) [English]")
    french = _make_release("Absolute Superman 001 (2025) [French]")
    monkeypatch.setattr(
        service,
        "_run_query_batch_with_provenance",
        AsyncMock(return_value=([english, french], {}, [])),
    )
    async with db_factory() as session:
        for language in ("fr", None):
            target = replace(_make_target(), language=language)
            outcome = await service.search_issue_target(
                session,
                target,
                mode="fast",
                eval_kwargs=options,
            )
            expected = french if language and prefer_series else english
            assert outcome.best_release == expected
            reranked = rank_search_sources(
                replace(outcome, best_validation=None, best_release=None), options
            )
            assert reranked[0].release == expected
            assert options == original


async def test_only_generic_indexer_fallback_requires_review(db_factory, monkeypatch):
    from pullbox.api.v1.issues import build_interactive_results
    from pullbox.services.search_runtime import DEFAULT_TYPE_THRESHOLDS, should_auto_grab

    service = SearchService(ProviderRegistry())
    result = _make_release("Absolute Superman 001 (2025)")
    hit = ([result], {}, [])
    monkeypatch.setattr(
        service,
        "_run_query_batch_with_provenance",
        AsyncMock(side_effect=[hit, ([], {}, []), hit]),
    )
    async with db_factory() as session:
        for generic in (False, True):
            outcome = await service.search_issue_target(
                session,
                _make_target(),
                mode="deep",
                auto_fallback=True,
            )
            validation = outcome.best_validation
            assert outcome.used_fallback is generic
            assert bool(validation.review_reason) is generic
            assert (
                should_auto_grab(
                    validation.confidence,
                    IssueType.ISSUE,
                    DEFAULT_TYPE_THRESHOLDS,
                    validation=validation,
                )
                is not generic
            )
            rows, _ = build_interactive_results(outcome.matched, [], {})
            assert rows[0].auto_grabbable is not generic


@pytest.mark.asyncio
async def test_search_issue_target_uses_fallback_priority_and_best_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SearchService(ProviderRegistry())
    target = _make_target(
        issue_type=IssueType.ISSUE,
        issue_title="Issue #9",
        issue_number=9.0,
    )
    other = _make_release(
        "Absolute Superman 009",
        indexer_name="Other",
        download_url="https://example.com/other",
        grabs=10,
    )
    preferred = _make_release(
        "Absolute Superman 009",
        indexer_name="Preferred",
        download_url="https://example.com/preferred",
        grabs=10,
    )
    validations = [
        SimpleNamespace(
            review_reason=None,
            matching_type=None,
            release_language=None,
            release=other,
            confidence=MatchConfidence.LOW,
        ),
        SimpleNamespace(
            review_reason=None,
            matching_type=None,
            release_language=None,
            release=preferred,
            confidence=MatchConfidence.HIGH,
        ),
    ]

    monkeypatch.setattr(
        service,
        "_run_query_batch_with_provenance",
        AsyncMock(side_effect=[([], {}, []), ([other, preferred], {}, [])]),
    )
    monkeypatch.setattr(
        search_service,
        "build_search_details",
        lambda *args, **kwargs: {"details": "ok"},
    )
    monkeypatch.setattr(search_service, "log_type_detection", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        search_service.ReleaseValidator,
        "validate_all_results",
        lambda self, results, **kwargs: (validations, []),
    )
    blocklist_service = __import__(
        "pullbox.services.blocklist_service",
        fromlist=["BlocklistService"],
    ).BlocklistService
    monkeypatch.setattr(
        blocklist_service,
        "filter_results",
        AsyncMock(side_effect=lambda session, results, *, issue_id: results),
    )

    outcome = await service.search_issue_target(
        MagicMock(),
        target,
        mode="deep",
        source_priority=["Preferred", "Other"],
        auto_fallback=True,
    )

    assert outcome.used_fallback is True
    assert outcome.query_count == 7
    assert {release.indexer_name for release in outcome.raw_results} == {"Preferred", "Other"}
    assert outcome.best_validation is validations[1]
    assert outcome.best_release is preferred


@pytest.mark.asyncio
async def test_search_issue_target_logs_search_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SearchService(ProviderRegistry())
    target = _make_target(
        series_title="Absolute Flash",
        issue_number=1.0,
        issue_type=IssueType.ISSUE,
        series_year=2025,
    )
    matched_release = _make_release(
        "Absolute Flash #001 (2025) (Digital) (Zone-Empire).cbz",
        indexer_name="MyAnonamouse",
        is_torrent=True,
        seeders=42,
    )
    rejected_release = _make_release(
        "Absolute Batman 007 (2025) (Digital).cbz",
        indexer_name="NZBgeek",
    )
    fake_log = MagicMock()

    monkeypatch.setattr(
        service,
        "_run_query_batch_with_provenance",
        AsyncMock(return_value=([matched_release, rejected_release], {}, [])),
    )
    monkeypatch.setattr(search_service, "log_type_detection", lambda *args, **kwargs: None)
    monkeypatch.setattr(search_service, "logger", fake_log)
    blocklist_service = __import__(
        "pullbox.services.blocklist_service",
        fromlist=["BlocklistService"],
    ).BlocklistService
    monkeypatch.setattr(
        blocklist_service,
        "filter_results",
        AsyncMock(side_effect=lambda session, results, *, issue_id: results),
    )

    outcome = await service.search_issue_target(MagicMock(), target, mode="deep")

    assert outcome.matched
    assert outcome.rejected
    complete_log = next(
        call for call in fake_log.info.call_args_list if call.args[0] == "issue_search_complete"
    )
    assert complete_log.kwargs["best_match"]["title"] == matched_release.title
    assert complete_log.kwargs["best_match"]["reason_summary"] == "high confidence exact match"
    assert complete_log.kwargs["top_rejected"][0]["title"] == rejected_release.title
    assert complete_log.kwargs["top_rejected"][0]["reason"]


@pytest.mark.asyncio
async def test_search_issue_target_records_query_provenance_in_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SearchService(ProviderRegistry())
    target = _make_target(
        series_title="Absolute Flash",
        issue_number=1.0,
        issue_type=IssueType.ISSUE,
        series_year=2025,
    )
    release = _make_release(
        "Absolute Flash #001 (2025) (Digital) (Zone-Empire).cbz",
        indexer_name="MyAnonamouse",
        is_torrent=True,
        seeders=42,
    )

    async def fake_search_indexers(query: SearchQuery, **kwargs: object) -> list[ReleaseResult]:
        if query.series_title == "Absolute Flash #001":
            return [release]
        return []

    monkeypatch.setattr(service, "_search_indexers", fake_search_indexers)
    monkeypatch.setattr(search_service, "log_type_detection", lambda *args, **kwargs: None)
    blocklist_service = __import__(
        "pullbox.services.blocklist_service",
        fromlist=["BlocklistService"],
    ).BlocklistService
    monkeypatch.setattr(
        blocklist_service,
        "filter_results",
        AsyncMock(side_effect=lambda session, results, *, issue_id: results),
    )

    outcome = await service.search_issue_target(MagicMock(), target, mode="deep")

    assert outcome.matched
    assert outcome.search_details["matched"][0]["query"] == "Absolute Flash #001"
    assert outcome.search_details["best_match"]["query"] == "Absolute Flash #001"


@pytest.mark.asyncio
async def test_search_issue_target_records_query_timing_diagnostics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SearchService(ProviderRegistry())
    target = _make_target(
        series_title="Absolute Flash",
        issue_number=1.0,
        issue_type=IssueType.ISSUE,
        series_year=2025,
    )
    release = _make_release(
        "Absolute Flash #001 (2025) (Digital) (Zone-Empire).cbz",
        indexer_name="MyAnonamouse",
        is_torrent=True,
        seeders=42,
    )

    async def fake_search_indexers(query: SearchQuery, **kwargs: object) -> list[ReleaseResult]:
        timing_collector = kwargs.get("timing_collector")
        if isinstance(timing_collector, list):
            timing_collector.append(
                {
                    "query": query.series_title,
                    "indexer": "MyAnonamouse",
                    "status": "completed",
                    "elapsed_ms": 2,
                    "raw_count": 1,
                    "result_count": 1,
                    "filtered_count": 0,
                }
            )
        if query.series_title == "Absolute Flash #001":
            return [release]
        return []

    monkeypatch.setattr(service, "_search_indexers", fake_search_indexers)
    monkeypatch.setattr(search_service, "log_type_detection", lambda *args, **kwargs: None)
    blocklist_service = __import__(
        "pullbox.services.blocklist_service",
        fromlist=["BlocklistService"],
    ).BlocklistService
    monkeypatch.setattr(
        blocklist_service,
        "filter_results",
        AsyncMock(side_effect=lambda session, results, *, issue_id: results),
    )

    outcome = await service.search_issue_target(MagicMock(), target, mode="deep")

    diagnostics = outcome.search_details["query_diagnostics"]
    assert diagnostics[4]["query"] == "Absolute Flash #001"
    assert diagnostics[4]["result_count"] == 1
    assert diagnostics[4]["indexers"][0]["indexer"] == "MyAnonamouse"


@pytest.mark.asyncio
async def test_search_for_issue_and_search_wanted_delegate_to_shared_runner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = SearchService(ProviderRegistry())
    target = _make_target(issue_id=51)
    release = _make_release("Absolute Superman 051")
    outcome = _make_outcome(target, release, mode="deep")

    monkeypatch.setattr(search_service, "load_issue_search_target", AsyncMock(return_value=None))
    with pytest.raises(NotFoundError):
        await service.search_for_issue(MagicMock(), 999)

    monkeypatch.setattr(search_service, "load_issue_search_target", AsyncMock(return_value=target))
    monkeypatch.setattr(service, "search_issue_target", AsyncMock(return_value=outcome))
    results = await service.search_for_issue(
        MagicMock(),
        target.issue_id,
        source_priority=["Preferred"],
        auto_fallback=True,
    )
    assert results == [release]
    service.search_issue_target.assert_awaited_once()

    monkeypatch.setattr(
        search_service,
        "load_wanted_issue_search_targets",
        AsyncMock(return_value=[target]),
    )
    monkeypatch.setattr(service, "search_targets_quick_first", AsyncMock(return_value=[outcome]))
    results_map = await service.search_wanted(
        MagicMock(),
        limit=5,
        indexer_configs={1: MagicMock()},
    )
    assert results_map == {target.issue_id: [release]}
    service.search_targets_quick_first.assert_awaited_once()
    assert service.search_targets_quick_first.await_args.kwargs["enable_deep_fallback"] is True


@pytest.mark.asyncio
async def test_build_search_runtime_parses_config_and_respects_registry_flag(
    db_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry = ProviderRegistry()
    build_registry_mock = AsyncMock(return_value=(registry, {7: MagicMock()}))
    monkeypatch.setattr(
        __import__("pullbox.composition.providers", fromlist=["build_registry"]),
        "build_registry",
        build_registry_mock,
    )

    async with db_factory() as session:
        session.add_all(
            [
                SystemConfig(key="source_priority", value="not-json"),
                SystemConfig(key="search_type_thresholds", value='{"issue": "medium"}'),
                SystemConfig(key="search_size_warn_issue_mb", value="625"),
                SystemConfig(key="search_size_warn_collection_mb", value="80"),
                SystemConfig(key="indexer_failure_threshold", value="5"),
            ]
        )
        await session.commit()

        runtime = await build_search_runtime(session, include_download_clients=False)

    assert runtime is not None
    assert runtime.registry is registry
    assert runtime.indexer_configs.keys() == {7}
    assert runtime.source_priority is None
    assert runtime.type_thresholds["issue"] == "medium"
    assert runtime.eval_kwargs["min_size_mb"] == 30
    assert runtime.eval_kwargs["min_score"] == 20
    assert runtime.eval_kwargs["warn_issue_mb"] == 625
    assert runtime.eval_kwargs["warn_collection_mb"] == 80
    assert runtime.failure_threshold == 5
    assert build_registry_mock.await_args.kwargs["include_download_clients"] is False


async def test_build_search_runtime_can_support_direct_only_search(
    db_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    build_registry_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(
        __import__("pullbox.composition.providers", fromlist=["build_registry"]),
        "build_registry",
        build_registry_mock,
    )

    async with db_factory() as session:
        runtime = await build_search_runtime(
            session,
            include_download_clients=False,
            allow_empty_registry=True,
        )

    assert runtime is not None
    assert runtime.registry.get_indexer_items() == []
    assert runtime.indexer_configs == {}


async def test_build_search_runtime_loads_direct_providers_when_requested(
    db_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = SimpleNamespace(provider_identity="pullbox.getcomics")
    build_registry_mock = AsyncMock(return_value=None)
    load_direct_mock = AsyncMock(return_value=(provider,))
    monkeypatch.setattr(
        __import__("pullbox.composition.providers", fromlist=["build_registry"]),
        "build_registry",
        build_registry_mock,
    )
    monkeypatch.setattr(
        __import__(
            "pullbox.services.direct_search_coordinator",
            fromlist=["load_direct_search_providers"],
        ),
        "load_direct_search_providers",
        load_direct_mock,
    )

    async with db_factory() as session:
        runtime = await build_search_runtime(
            session,
            include_download_clients=False,
            include_direct_providers=True,
        )

    assert runtime is not None
    assert runtime.direct_providers == (provider,)
    load_direct_mock.assert_awaited_once()
