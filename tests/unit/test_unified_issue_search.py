"""Unified issue search keeps direct and legacy source behavior isolated."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from pullbox.models.direct_acquisition import DirectResolverKind
from pullbox.models.issue import IssueType
from pullbox.models.library import MatchConfidence
from pullbox.providers.base import ProviderRegistry, ReleaseResult
from pullbox.providers.direct.contract import DirectCandidate, DirectParsedCandidate
from pullbox.services.blocklist_service import BlocklistService
from pullbox.services.direct_resolver_service import ResolverAttemptProgress
from pullbox.services.direct_search_coordinator import (
    DirectSearchOutcome,
    DirectSearchProvider,
    DirectValidatedCandidate,
    _candidate_release,
    _validate_direct_candidate,
)
from pullbox.services.release_validator import ReleaseValidator
from pullbox.services.search_service import SearchService
from pullbox.services.search_source_selection import rank_search_sources
from pullbox.services.search_targets import IssueSearchTarget

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _target() -> IssueSearchTarget:
    return IssueSearchTarget(
        issue_id=71,
        series_id=17,
        series_title="Absolute Superman",
        issue_number=9,
        issue_type=IssueType.ISSUE,
        series_year=2025,
    )


def _provider() -> DirectSearchProvider:
    return DirectSearchProvider(
        provider_config_id=1,
        provider_identity="pullbox.getcomics",
        display_name="GetComics",
        endpoint="http://getcomics-provider:8780",
        bearer_token="provider-token-with-enough-length",
        allow_private_http=True,
    )


async def test_unified_search_runs_direct_and_indexers_concurrently(
    db_session: AsyncSession,
) -> None:
    indexer_started = asyncio.Event()
    direct_started = asyncio.Event()

    async def run_indexers(*_args: object, **_kwargs: object):
        indexer_started.set()
        await asyncio.wait_for(direct_started.wait(), timeout=1)
        return [], {}, []

    direct_outcome = DirectSearchOutcome((), (), (), 1, 4)

    async def run_direct(*_args: object, **_kwargs: object) -> DirectSearchOutcome:
        direct_started.set()
        await asyncio.wait_for(indexer_started.wait(), timeout=1)
        return direct_outcome

    service = SearchService(
        ProviderRegistry(),
        direct_providers=(_provider(),),
        direct_search_func=run_direct,
    )
    service._run_query_batch_with_provenance = run_indexers  # type: ignore[method-assign]

    outcome = await service.search_issue_target(db_session, _target(), mode="fast")

    assert outcome.direct_outcome is direct_outcome


async def test_quick_first_deep_fallback_searches_direct_provider_only_once(
    db_session: AsyncSession,
) -> None:
    direct_calls = 0
    indexer_calls = 0

    async def run_indexers(*_args: object, **_kwargs: object):
        nonlocal indexer_calls
        indexer_calls += 1
        return [], {}, []

    async def run_direct(*_args: object, **_kwargs: object) -> DirectSearchOutcome:
        nonlocal direct_calls
        direct_calls += 1
        return DirectSearchOutcome((), (), (), 1, 2)

    service = SearchService(
        ProviderRegistry(),
        direct_providers=(_provider(),),
        direct_search_func=run_direct,
    )
    service._run_query_batch_with_provenance = run_indexers  # type: ignore[method-assign]

    outcome = await service.search_issue_target_quick_first(db_session, _target())

    assert outcome.search_details["search_strategy"] == "quick_first_deep_fallback"
    assert indexer_calls == 3
    assert direct_calls == 1
    assert outcome.direct_outcome is not None


@pytest.mark.parametrize(
    ("series", "kind", "number", "subtitle", "year", "indexed", "expected", "direct_subtitle"),
    [
        (
            "Immortal Thor",
            IssueType.VOLUME,
            2,
            "All Trials Are One",
            2024,
            "Immortal.Thor.v02-All.Trials.Are.One.2024.Digital.Shan-Empire",
            "indexer",
            False,
        ),
        (
            "Immortal Thor",
            IssueType.VOLUME,
            2,
            "All Trials Are One",
            2024,
            "Immortal.Thor.v02-All.Trials.Are.One.2024.Digital.Shan-Empire",
            "direct",
            True,
        ),
        (
            "Monstress",
            IssueType.TPB,
            1,
            "Awakening",
            2016,
            "Monstress v01 - Awakening (2016) (digital) (dargh-Empire)",
            "direct",
            True,
        ),
    ],
)
async def test_collection_search_prefers_eligible_winner_before_source_priority(
    db_session: AsyncSession,
    series: str,
    kind: IssueType,
    number: int,
    subtitle: str,
    year: int,
    indexed: str,
    expected: str,
    direct_subtitle: bool,
) -> None:
    target = IssueSearchTarget(
        issue_id=72,
        series_id=18,
        series_title=series,
        issue_number=number,
        issue_type=kind,
        release_year=year,
        issue_title=f"Vol. {number}: {subtitle}" if kind == IssueType.VOLUME else None,
        series_year=year if kind == IssueType.VOLUME else None,
    )
    provider = _provider()
    suffix = f" \u2013 {subtitle}" if direct_subtitle else ""
    title = f"{series} Vol. {number}{suffix} (TPB) ({year})"
    candidate = DirectCandidate(
        provider_candidate_id="collected",
        source_reference="https://getcomics.org/post",
        display_title=title,
        raw_title=title,
        provider_confidence=0.98,
        parsed=DirectParsedCandidate(
            series_title=f"{series}{suffix}",
            volume=str(number),
            year=year,
            format="tpb",
            language="en",
            issue_numbers=[],
        ),
    )
    release = _candidate_release(provider, candidate)
    validation = _validate_direct_candidate(
        ReleaseValidator(), release=release, candidate=candidate, target=target
    )
    assert validation.is_match and not validation.review_reason
    direct = DirectValidatedCandidate(
        provider=provider, candidate=candidate, release=release, validation=validation
    )
    run_direct = AsyncMock(return_value=DirectSearchOutcome((direct,), (), (), 1, 2))
    usenet = ReleaseResult(
        title=indexed,
        indexer_name="Index",
        download_url="https://example.test/volume",
        size_bytes=150_000_000,
        age_days=1,
        seeders=None,
        leechers=None,
        grabs=10,
        is_torrent=False,
        category="7030",
    )
    # Thor's indexer result only appears in Deep, needed when Direct omits the
    # subtitle. Both Monstress sources compete in the same pass.
    batches = [([usenet], {}, [])]
    if kind == IssueType.VOLUME:
        batches.insert(0, ([], {}, []))
    service = SearchService(
        ProviderRegistry(), direct_providers=(provider,), direct_search_func=run_direct
    )
    service._run_query_batch_with_provenance = AsyncMock(side_effect=batches)
    priority = ["dc", "usenet", "direct", "torrent"]
    outcome = await service.search_issue_target_quick_first(
        db_session, target, source_priority=priority
    )
    run_direct.assert_awaited_once()
    assert outcome.mode == ("deep" if expected == "indexer" else "fast")
    ranked = rank_search_sources(outcome, {}, source_priority=priority)
    assert ranked[0].source_kind == expected
    if kind == IssueType.VOLUME and direct_subtitle:
        assert len(ranked) == 1 and ranked[0].validation.confidence == MatchConfidence.HIGH
        return
    assert [r.validation.confidence for r in ranked] == [
        MatchConfidence.HIGH,
        MatchConfidence.MEDIUM,
    ]
    assert ranked[1].validation.review_reason is None


async def test_collection_quick_first_does_not_stop_on_standard_issue_false_positive(
    db_session: AsyncSession,
) -> None:
    target = IssueSearchTarget(
        issue_id=72,
        series_id=18,
        series_title="Immortal Thor",
        issue_number=3,
        issue_type=IssueType.VOLUME,
        issue_title="Vol. 3: The End of All Songs",
        series_year=2024,
        release_year=2024,
    )
    wrong_issue = ReleaseResult(
        title="Immortal Thor 003 (2023) (Digital-HD) (Shan-Empire)",
        indexer_name="NZBgeek",
        download_url="https://example.test/wrong",
        size_bytes=100_000_000,
        age_days=1,
        seeders=None,
        leechers=None,
        grabs=10,
        is_torrent=False,
        category="7030",
        published_at=None,
    )
    correct_volume = replace(
        wrong_issue,
        title="Immortal Thor Vol. 3 - The End Of All Songs (TPB) (2025)",
        download_url="https://example.test/correct",
    )
    calls = 0

    async def run_indexers(*_args: object, **_kwargs: object):
        nonlocal calls
        calls += 1
        return ([wrong_issue] if calls == 1 else [correct_volume]), {}, []

    service = SearchService(ProviderRegistry())
    service._run_query_batch_with_provenance = run_indexers  # type: ignore[method-assign]

    outcome = await service.search_issue_target_quick_first(db_session, target)

    assert calls == 2
    assert outcome.search_details["search_strategy"] == "quick_first_deep_fallback"
    assert [item.release.download_url for item in outcome.matched] == [
        "https://example.test/correct"
    ]


async def test_unified_search_persists_secret_free_direct_resolver_diagnostics(
    db_session: AsyncSession,
) -> None:
    resolver_attempt = ResolverAttemptProgress(
        resolver_id=2,
        resolver_name="Byparr",
        resolver_kind=DirectResolverKind.BYPARR,
        attempt=2,
        total=3,
        scope="provider:pullbox.getcomics:search",
    )

    async def run_indexers(*_args: object, **_kwargs: object):
        return [], {}, []

    async def run_direct(*_args: object, **_kwargs: object) -> DirectSearchOutcome:
        return DirectSearchOutcome(
            (),
            (),
            (),
            1,
            12,
            resolver_attempts=(resolver_attempt,),
        )

    service = SearchService(
        ProviderRegistry(),
        direct_providers=(_provider(),),
        direct_search_func=run_direct,
    )
    service._run_query_batch_with_provenance = run_indexers  # type: ignore[method-assign]

    outcome = await service.search_issue_target(db_session, _target(), mode="fast")

    assert outcome.search_details["direct_search"] == {
        "providers_searched": 1,
        "elapsed_ms": 12,
        "failures": [],
        "resolver_attempts": [
            {
                "resolver_id": 2,
                "resolver_name": "Byparr",
                "resolver_kind": "byparr",
                "attempt": 2,
                "total": 3,
                "scope": "provider:pullbox.getcomics:search",
            }
        ],
    }


async def test_unified_search_applies_title_blocklist_to_direct_results(
    db_session: AsyncSession,
    monkeypatch,
) -> None:
    release = ReleaseResult(
        title="Blocked Direct Result 001 (2026)",
        indexer_name="GetComics",
        download_url="direct://candidate/blocked",
        size_bytes=None,
        age_days=None,
        seeders=None,
        leechers=None,
        grabs=None,
        is_torrent=False,
        category="Books/Comics",
        published_at=None,
    )
    direct_result = SimpleNamespace(
        release=release,
        candidate=SimpleNamespace(display_title=release.title),
        alternate_results=(),
    )

    async def run_indexers(*_args: object, **_kwargs: object):
        return [], {}, []

    async def run_direct(*_args: object, **_kwargs: object) -> DirectSearchOutcome:
        return DirectSearchOutcome((direct_result,), (), (), 1, 2)  # type: ignore[arg-type]

    async def filter_results(
        _session: AsyncSession,
        results: list[ReleaseResult],
        *,
        issue_id: int,
    ) -> list[ReleaseResult]:
        assert issue_id == _target().issue_id
        return [item for item in results if item is not release]

    monkeypatch.setattr(BlocklistService, "filter_results", filter_results)
    service = SearchService(
        ProviderRegistry(),
        direct_providers=(_provider(),),
        direct_search_func=run_direct,
    )
    service._run_query_batch_with_provenance = run_indexers  # type: ignore[method-assign]

    outcome = await service.search_issue_target(db_session, _target(), mode="fast")

    assert outcome.direct_outcome is not None
    assert outcome.direct_outcome.matched == ()


async def test_direct_search_filters_display_titles_and_alternate_routes(
    db_session: AsyncSession,
) -> None:
    from pullbox.models.blocklist import BlocklistReason

    def result(title: str) -> DirectValidatedCandidate:
        candidate = DirectCandidate(
            provider_candidate_id=title,
            source_reference="https://getcomics.org/post",
            display_title=title,
            raw_title="Absolute Superman 009 (2025)",
            provider_confidence=0.98,
            parsed=DirectParsedCandidate(
                series_title="Absolute Superman", year=2025, issue_numbers=["9"]
            ),
        )
        release = _candidate_release(_provider(), candidate)
        validation = _validate_direct_candidate(
            ReleaseValidator(), release=release, candidate=candidate, target=_target()
        )
        return DirectValidatedCandidate(_provider(), candidate, release, validation)

    blocked = result("Blocked")
    other = replace(result("Keep"), alternate_results=(blocked,))
    await BlocklistService.add_entry(db_session, "Blocked", BlocklistReason.MANUAL)
    service = SearchService(
        ProviderRegistry(),
        direct_providers=(_provider(),),
        direct_search_func=AsyncMock(
            return_value=DirectSearchOutcome((blocked, other), (), (), 1, 1)
        ),
    )
    service._run_query_batch_with_provenance = AsyncMock(return_value=([], {}, []))  # type: ignore[method-assign]
    outcome = await service.search_issue_target(db_session, _target(), mode="fast")
    assert outcome.direct_outcome is not None
    assert [row.candidate.display_title for row in outcome.direct_outcome.matched] == ["Keep"]
    assert not outcome.direct_outcome.matched[0].alternate_results
