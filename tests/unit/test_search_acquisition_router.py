"""Routing tests shared by wanted and series search workflows."""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from pullbox.core.acquisition import AcquisitionProtocol
from pullbox.core.exceptions import ProviderError
from pullbox.models.blocklist import BlocklistEntry
from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    DirectArtifactAttempt,
    DirectArtifactFailureClass,
    DirectArtifactHostKind,
    DirectArtifactRouteKind,
    DirectArtifactState,
    DirectProviderConfig,
    DirectProviderState,
    DirectProviderTrustLevel,
)
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.search_log import SearchLog, SearchType
from pullbox.models.series import Series, SeriesStatus, SeriesType
from pullbox.providers.base import ReleaseResult
from pullbox.providers.direct.contract import DirectCandidate, DirectParsedCandidate
from pullbox.services.direct_acquisition_planner_service import DirectAcquisitionPlanningError
from pullbox.services.direct_search_coordinator import (
    DirectSearchOutcome,
    DirectSearchProvider,
    DirectValidatedCandidate,
    search_direct_issue_target,
)
from pullbox.services.intervention_service import InterventionService
from pullbox.services.release_validator import ReleaseValidator
from pullbox.services.search_acquisition_router import route_search_acquisition
from pullbox.services.search_targets import IssueSearchOutcome, IssueSearchTarget
from pullbox.services.submission_guard import UNCONFIRMED
from tests.sqlite_schema import create_test_schema

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


@pytest.fixture
async def db_factory() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await create_test_schema(connection)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def _seed(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[IssueSearchTarget, DirectSearchProvider, int]:
    async with factory() as session:
        series = Series(
            comicvine_id=7001,
            title="Batman",
            sort_title="batman",
            year_start=2016,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=True,
        )
        session.add(series)
        await session.flush()
        issue = Issue(
            series_id=series.id,
            comicvine_id=8001,
            issue_number=1,
            issue_type=IssueType.ISSUE,
            status=IssueStatus.WANTED,
        )
        config = DirectProviderConfig(
            provider_id="pullbox.getcomics",
            display_name="GetComics",
            endpoint="http://provider:8780",
            enabled=True,
            priority=10,
            state=DirectProviderState.HEALTHY,
            trust_level=DirectProviderTrustLevel.VERIFIED_PULLBOX,
        )
        session.add_all([issue, config])
        await session.flush()
        log = SearchLog(
            issue_id=issue.id,
            series_title=series.title,
            issue_number=issue.issue_number,
            search_type=SearchType.AUTOMATED,
        )
        session.add(log)
        await session.commit()
        return (
            IssueSearchTarget(
                issue_id=issue.id,
                series_id=series.id,
                series_title=series.title,
                issue_number=issue.issue_number,
                issue_type=issue.issue_type,
                series_year=series.year_start,
            ),
            DirectSearchProvider(
                provider_config_id=config.id,
                provider_identity=config.provider_id,
                display_name=config.display_name,
                endpoint=config.endpoint,
                bearer_token="provider-token-with-enough-length",
            ),
            log.id,
        )


def _outcome(target: IssueSearchTarget, provider: DirectSearchProvider) -> IssueSearchOutcome:
    release = ReleaseResult(
        title="Batman 001 (2016) (Digital).cbz",
        indexer_name="GetComics",
        download_url="direct://candidate/opaque",
        size_bytes=None,
        age_days=None,
        seeders=None,
        leechers=None,
        grabs=None,
        is_torrent=False,
        category="Books/Comics",
        published_at=None,
    )
    validation = ReleaseValidator().validate_all_results(
        [release],
        wanted_series=target.series_title,
        wanted_issue=target.issue_number,
        wanted_year=target.series_year,
    )[0][0]
    result = DirectValidatedCandidate(
        provider=provider,
        candidate=DirectCandidate(
            provider_candidate_id="candidate-1",
            source_reference="https://getcomics.org/post",
            display_title=release.title,
            raw_title=release.title,
            parsed=DirectParsedCandidate(
                series_title=target.series_title,
                issue_numbers=["1"],
                year=target.series_year,
                format="cbz",
                quality="digital",
            ),
            provider_confidence=0.99,
        ),
        release=release,
        validation=validation,
    )
    return IssueSearchOutcome(
        target=target,
        mode="fast",
        query_count=1,
        raw_results=[],
        filtered_results=[],
        matched=[],
        rejected=[],
        best_release=None,
        best_validation=None,
        search_details={},
        elapsed_ms=1,
        direct_outcome=DirectSearchOutcome(
            matched=(result,),
            rejected=(),
            failures=(),
            providers_searched=1,
            elapsed_ms=1,
        ),
    )


def _outcome_with_indexer_fallback(
    target: IssueSearchTarget,
    provider: DirectSearchProvider,
) -> IssueSearchOutcome:
    outcome = _outcome(target, provider)
    release = ReleaseResult(
        title="Batman 001 (2016) (Digital).cbz",
        indexer_name="Fallback Indexer",
        download_url="https://indexer.example/download/1",
        size_bytes=None,
        age_days=None,
        seeders=None,
        leechers=None,
        grabs=None,
        is_torrent=False,
        category="Books/Comics",
        published_at=None,
    )
    validation = ReleaseValidator().validate_all_results(
        [release],
        wanted_series=target.series_title,
        wanted_issue=target.issue_number,
        wanted_year=target.series_year,
    )[0][0]
    return replace(
        outcome,
        raw_results=[release],
        filtered_results=[release],
        matched=[validation],
        best_release=release,
        best_validation=validation,
    )


def _outcome_with_indexer_queue_fallback(target: IssueSearchTarget) -> IssueSearchOutcome:
    usenet = ReleaseResult(
        title="Batman 001 (2016) (Digital).cbz",
        indexer_name="Usenet Indexer",
        download_url="https://indexer.example/download/usenet",
        size_bytes=100_000_000,
        age_days=1,
        seeders=None,
        leechers=None,
        grabs=10,
        is_torrent=False,
        category="Books/Comics",
        published_at=None,
        ranking_priority=5,
    )
    torrent = replace(
        usenet,
        indexer_name="Torrent Indexer",
        download_url="https://indexer.example/download/torrent",
        seeders=20,
        grabs=None,
        protocol=AcquisitionProtocol.TORRENT,
    )
    validations = ReleaseValidator().validate_all_results(
        [torrent, usenet],
        wanted_series=target.series_title,
        wanted_issue=target.issue_number,
        wanted_year=target.series_year,
    )[0]
    usenet_validation = next(item for item in validations if not item.release.is_torrent)
    return IssueSearchOutcome(
        target=target,
        mode="fast",
        query_count=1,
        raw_results=[torrent, usenet],
        filtered_results=[torrent, usenet],
        matched=validations,
        rejected=[],
        best_release=usenet,
        best_validation=usenet_validation,
        search_details={},
        elapsed_ms=1,
    )


async def test_wrong_year_direct_issue_is_not_queued_grabbed_or_blocklisted(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, provider, log_id = await _seed(db_factory)
    target = replace(target, release_year=2017)
    outcome = _outcome(target, provider)
    assert outcome.direct_outcome is not None
    candidate = outcome.direct_outcome.matched[0].candidate
    wrong_title = "Batman 001 (2026).cbz"
    client = AsyncMock()
    client.search.return_value = SimpleNamespace(
        candidates=[
            candidate.model_copy(
                update={
                    "raw_title": wrong_title,
                    "display_title": wrong_title,
                    "parsed": candidate.parsed.model_copy(update={"year": 2026}),
                }
            )
        ]
    )
    direct = await search_direct_issue_target(target, [provider], client_factory=lambda **_: client)
    intervention, planner = AsyncMock(), AsyncMock()
    async with db_factory() as session:
        result = await route_search_acquisition(
            session,
            outcome=replace(outcome, direct_outcome=direct),
            search_log_id=log_id,
            eval_kwargs={},
            type_thresholds={"issue": "low"},
            download_service=AsyncMock(),
            intervention_service=intervention,
            runner=None,
            planner=planner,
        )
        await session.commit()
        attempt = (await session.scalars(select(DirectAcquisitionAttempt))).one()
        assert attempt.candidate_snapshot["semantic_decision"]["is_match"] is False
        assert await session.scalar(select(BlocklistEntry.id)) is None
    assert (result.action_status, result.grabbed, result.queued) == ("no_match", 0, 0)
    intervention.create_direct_pending_match.assert_not_awaited()
    planner.assert_not_awaited()


@pytest.mark.parametrize(
    "difference", ["none", "candidate", "coverage", "provider", "resolved", "recovery"]
)
async def test_repeated_direct_search_reuses_only_identical_open_semantic_review(
    db_factory: async_sessionmaker[AsyncSession], difference: str
) -> None:
    target, provider, log_id = await _seed(db_factory)
    outcome = _outcome(target, provider)
    runner = SimpleNamespace(dispatch=AsyncMock())
    async with db_factory() as session:
        first = await route_search_acquisition(
            session,
            outcome=outcome,
            search_log_id=log_id,
            eval_kwargs={},
            type_thresholds={"issue": "never"},
            download_service=AsyncMock(),
            intervention_service=InterventionService(),
            runner=runner,
        )
        assert first.queued == 1
        original = (await session.scalars(select(PendingMatch))).one()
        assert "automatic" in original.match_details["review_notes"][0].lower()
        assert "disabled" in original.match_details["review_notes"][0].lower()
        comparison = original.match_details["comparison"]
        assert comparison["issue"]["detected"] == "#1"
        assert comparison["series"]["expected"] == "Batman"
        assert "https://" not in str(comparison)
        owner = (await session.scalars(select(DirectAcquisitionAttempt))).one()
        if difference == "candidate":
            owner.provider_candidate_id = "different-edition-same-display-title"
        elif difference == "coverage":
            owner.requested_coverage = {"issue_numbers": ["1", "2"]}
        elif difference == "provider":
            owner.provider_identity = "another-provider"
        elif difference == "resolved":
            original.status = PendingMatchStatus.EXPIRED
        elif difference == "recovery":
            owner.failure_code = "metadata_review_required"
        original_details = dict(original.match_details)
        other_log = SearchLog(
            issue_id=target.issue_id,
            series_title=target.series_title,
            issue_number=target.issue_number,
            search_type=SearchType.AUTOMATED,
        )
        session.add(other_log)
        await session.commit()
    async with db_factory() as session:
        second = await route_search_acquisition(
            session,
            outcome=outcome,
            search_log_id=other_log.id,
            eval_kwargs={},
            type_thresholds={"issue": "never"},
            download_service=AsyncMock(),
            intervention_service=InterventionService(),
            runner=runner,
        )
        await session.commit()
    async with db_factory() as session:
        rows = (await session.scalars(select(PendingMatch).order_by(PendingMatch.id))).all()
        attempts = (
            await session.scalars(
                select(DirectAcquisitionAttempt).order_by(DirectAcquisitionAttempt.id)
            )
        ).all()
        assert len(attempts) == 2
        assert rows[0].id == original.id and rows[0].match_details == original_details
        assert attempts[0].state == DirectAcquisitionState.INTERVENTION
        if difference == "none":
            assert (second.queued, second.action_status) == (0, "pending_exists")
            assert len(rows) == 1 and rows[0].status == PendingMatchStatus.PENDING
            assert attempts[1].state == DirectAcquisitionState.CANCELLED
            assert attempts[1].progress_snapshot["superseded_by_pending_id"] == original.id
        else:
            assert (second.queued, second.action_status) == (1, "intervention")
            assert len(rows) == 2 and rows[1].status == PendingMatchStatus.PENDING
        assert not (await session.scalars(select(BlocklistEntry))).all()
        assert not (await session.scalars(select(DirectArtifactAttempt))).all()
        runner.dispatch.assert_not_awaited()


@pytest.mark.parametrize("scope", ["wanted", "series"])
async def test_search_history_records_the_actual_source_and_review(db_factory, monkeypatch, scope):
    from pullbox.services.airdcpp_search_types import (
        DcClientSearchStatus,
        DcClientSearchSummary,
        DcSearchOutcome,
    )
    from pullbox.tasks import search_task

    target, provider, log_id = await _seed(db_factory)
    outcome = _outcome_with_indexer_fallback(target, provider)
    outcome = replace(
        outcome,
        dc_outcome=DcSearchOutcome(
            (),
            (),
            (
                DcClientSearchSummary(
                    7, "internal-identity", "Office", DcClientSearchStatus.ZERO_HUBS, 0, 0, 0, 4
                ),
            ),
            0,
            0,
            0,
            4,
            True,
        ),
    )
    outcome.search_details["query_diagnostics"] = [
        {
            "indexers": [
                {"indexer": "Indexer B", "status": "failed", "error": "opaque-transport-message"}
            ]
        }
    ]
    monkeypatch.setattr(search_task, "wanted_target_still_eligible", AsyncMock(return_value=True))
    runtime = search_task.SearchRuntime(
        AsyncMock(), {}, ["direct", "torrent", "usenet"], {}, {}, {"issue": "never"}, 3
    )
    async with db_factory() as session:
        kwargs = dict(
            session=session,
            pending_log_id=log_id,
            runtime=runtime,
            download_svc=AsyncMock(),
            intervention_svc=InterventionService(download_service=AsyncMock()),
        )
        if scope == "wanted":
            result = await search_task._persist_wanted_search_outcome(outcome=outcome, **kwargs)
        else:
            import structlog

            result = await search_task._persist_series_search_outcome(
                primary_outcome=outcome, fallback_outcome=None, log=structlog.get_logger(), **kwargs
            )
        assert result == (0, 1, 0)
        record = await session.get(SearchLog, log_id)
        pending = (await session.scalars(select(PendingMatch))).one()
        details = record.details
        assert details["pending_match_id"] == pending.id
        assert details["best_match"]["indexer"] == "GetComics"
        assert details["best_match"]["source_kind"] == "direct"
        assert details["results_count"] == record.results_found == 2
        assert details["validated_count"] == 2
        assert {key: v["found"] for key, v in details["source_counts"].items()} == {
            "indexer": 1,
            "direct": 1,
            "dc": 0,
        }
        assert "zero_hubs" in str(details["source_warnings"])
        assert "Indexer B" in str(details["source_warnings"])
        assert "internal-identity" not in str(details)
        assert "opaque-transport-message" not in str(details)
        assert "opaque" not in str(details)


async def test_direct_result_below_threshold_becomes_durable_intervention(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, provider, search_log_id = await _seed(db_factory)
    download_service = AsyncMock()
    intervention_service = AsyncMock()
    runner = SimpleNamespace(dispatch=AsyncMock())

    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome(target, provider),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "never"},
            download_service=download_service,
            intervention_service=intervention_service,
            runner=runner,
        )
        await session.commit()

    assert routed.grabbed == 0
    assert routed.queued == 1
    assert routed.action_status == "intervention"
    assert routed.source_kind == "direct"
    download_service.send_to_client.assert_not_awaited()
    intervention_service.create_pending_match.assert_not_awaited()
    intervention_service.create_direct_pending_match.assert_awaited_once()
    direct_args = intervention_service.create_direct_pending_match.await_args.args
    assert direct_args[1:3] == (target.issue_id, 1)
    runner.dispatch.assert_not_awaited()
    async with db_factory() as session:
        attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    assert attempt.state is DirectAcquisitionState.INTERVENTION
    assert attempt.failure_class is DirectArtifactFailureClass.USER_ACTION
    assert attempt.failure_code == "semantic_review_required"
    assert attempt.progress_snapshot["stage"] == "intervention"


@pytest.mark.asyncio
async def test_direct_planning_failure_creates_visible_intervention(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, provider, search_log_id = await _seed(db_factory)
    intervention_service = AsyncMock()
    planner = AsyncMock(
        side_effect=DirectAcquisitionPlanningError(
            "artifact_host_auth_required",
            "An enabled account is required.",
        )
    )

    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome(target, provider),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=AsyncMock(),
            intervention_service=intervention_service,
            runner=SimpleNamespace(dispatch=AsyncMock()),
            source_priority=["direct", "torrent", "usenet"],
            planner=planner,
        )

    assert routed.action_status == "intervention"
    intervention_service.create_direct_pending_match.assert_awaited_once()
    assert intervention_service.create_direct_pending_match.await_args.kwargs["review_notes"] == (
        "An enabled account is required.",
    )


@pytest.mark.asyncio
async def test_automatic_direct_routing_uses_hidden_provider_fallback(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, provider, search_log_id = await _seed(db_factory)
    alternate_provider = replace(
        provider,
        provider_config_id=2,
        provider_identity="pullbox.libgen",
        display_name="LibGen",
        endpoint="http://libgen:8780",
    )
    outcome = _outcome(target, provider)
    assert outcome.direct_outcome is not None
    primary = outcome.direct_outcome.matched[0]
    alternate = replace(
        primary,
        provider=alternate_provider,
        candidate=primary.candidate.model_copy(update={"provider_candidate_id": "candidate-2"}),
    )
    outcome = replace(
        outcome,
        direct_outcome=replace(
            outcome.direct_outcome,
            matched=(replace(primary, alternate_results=(alternate,)),),
            providers_searched=2,
        ),
    )
    planner = AsyncMock(
        side_effect=[
            DirectAcquisitionPlanningError(
                "provider_unavailable",
                "The preferred provider is unavailable.",
                failure_class=DirectArtifactFailureClass.PROVIDER_UNAVAILABLE,
                intervention=False,
            ),
            SimpleNamespace(
                attempt=SimpleNamespace(id=2),
                selected_artifact=SimpleNamespace(id=22),
                initial_source=None,
            ),
        ]
    )
    runner = SimpleNamespace(dispatch=AsyncMock())

    async with db_factory() as session:
        session.add(
            DirectProviderConfig(
                id=2,
                provider_id=alternate_provider.provider_identity,
                display_name=alternate_provider.display_name,
                endpoint=alternate_provider.endpoint,
                enabled=True,
                priority=20,
                state=DirectProviderState.HEALTHY,
                trust_level=DirectProviderTrustLevel.VERIFIED_PULLBOX,
            )
        )
        await session.commit()
        routed = await route_search_acquisition(
            session,
            outcome=outcome,
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=AsyncMock(),
            intervention_service=AsyncMock(),
            runner=runner,
            source_priority=["direct", "torrent", "usenet"],
            planner=planner,
        )

    assert [call.kwargs["acquisition_id"] for call in planner.await_args_list] == [1, 2]
    runner.dispatch.assert_awaited_once_with(2, 22, initial_source=None)
    assert routed.action_status == "downloading"
    assert routed.acquisition_id == 2


@pytest.mark.asyncio
async def test_non_intervention_direct_failure_falls_back_to_ranked_indexer(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, provider, search_log_id = await _seed(db_factory)
    download_service = AsyncMock()
    intervention_service = AsyncMock()
    planner = AsyncMock(
        side_effect=DirectAcquisitionPlanningError(
            "source_quota_limited",
            "Source quota is exhausted.",
            failure_class=DirectArtifactFailureClass.PROVIDER_UNAVAILABLE,
            intervention=False,
        )
    )

    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome_with_indexer_fallback(target, provider),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=download_service,
            intervention_service=intervention_service,
            runner=SimpleNamespace(dispatch=AsyncMock()),
            source_priority=["direct", "torrent", "usenet"],
            planner=planner,
        )

    assert routed.action_status == "downloading"
    assert routed.source_kind == "indexer"
    assert routed.notices == ("GetComics quota exhausted; continuing with other sources.",)
    assert routed.best_match and routed.best_match["indexer"] == "Fallback Indexer"
    download_service.send_to_client.assert_awaited_once()
    intervention_service.create_direct_pending_match.assert_not_awaited()


@pytest.mark.asyncio
async def test_search_cannot_bypass_a_previous_unconfirmed_download(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, provider, search_log_id = await _seed(db_factory)
    service, intervention, runner = AsyncMock(), AsyncMock(), AsyncMock()
    async with db_factory() as session:
        row = DownloadHistory(
            issue_id=target.issue_id,
            title="Earlier release",
            download_client=DownloadClientType.SABNZBD,
            download_url="https://indexer.invalid/earlier",
            state=DownloadState.QUEUED,
            error_message=UNCONFIRMED,
        )
        session.add(row)
        await session.commit()
        routed = await route_search_acquisition(
            session,
            outcome=_outcome_with_indexer_fallback(target, provider),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=service,
            intervention_service=intervention,
            runner=runner,
            source_priority=["direct", "usenet", "torrent"],
        )
    assert routed.action_status == "unconfirmed" and routed.download_id == row.id
    service.send_to_client.assert_not_awaited()
    runner.dispatch.assert_not_awaited()
    intervention.create_pending_match.assert_not_awaited()


@pytest.mark.asyncio
async def test_unconfirmed_indexer_stops_before_another_source(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, _provider, search_log_id = await _seed(db_factory)
    service = AsyncMock()
    service.send_to_client.return_value = SimpleNamespace(id=61, state=DownloadState.QUEUED)
    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome_with_indexer_queue_fallback(target),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=service,
            intervention_service=AsyncMock(),
            runner=None,
            source_priority=["usenet", "torrent", "direct"],
        )
    assert routed.action_status == "unconfirmed" and routed.download_id == 61
    assert not routed.grabbed and not routed.queued
    service.send_to_client.assert_awaited_once()


@pytest.mark.asyncio
async def test_failed_indexer_queue_falls_back_to_next_source(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, _provider, search_log_id = await _seed(db_factory)
    download_service = AsyncMock()
    download_service.send_to_client.side_effect = [
        SimpleNamespace(state=DownloadState.FAILED, error_message="NZB was rejected"),
        SimpleNamespace(state=DownloadState.SENT, error_message=None),
    ]

    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome_with_indexer_queue_fallback(target),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=download_service,
            intervention_service=AsyncMock(),
            runner=None,
            source_priority=["usenet", "torrent", "direct"],
        )

    assert routed.action_status == "downloading"
    assert routed.source_kind == "indexer"
    assert download_service.send_to_client.await_count == 2
    assert routed.notices == ("Usenet Indexer could not be queued; continuing with other sources.",)
    assert routed.best_match and routed.best_match["indexer"] == "Torrent Indexer"
    assert [call.args[1].protocol for call in download_service.send_to_client.await_args_list] == [
        AcquisitionProtocol.USENET,
        AcquisitionProtocol.TORRENT,
    ]


async def test_indexer_fallback_keeps_other_sources_once(db_factory):
    from pullbox.services.airdcpp_search_types import DcSearchOutcome
    from pullbox.services.search_history import history_snapshot
    from tests.unit.test_airdcpp_route_tokens import _candidate

    target, provider, _ = await _seed(db_factory)
    direct = _outcome(target, provider)
    primary = replace(
        direct, dc_outcome=DcSearchOutcome((), (_candidate(),), (), 1, 1, 0, 4, False)
    )
    fallback = _outcome_with_indexer_fallback(target, provider)
    snapshot = history_snapshot(fallback, other_pass=primary)
    assert snapshot["results_count"] == 3
    assert snapshot["direct_results_count"] == snapshot["dc_results_count"] == 1
    assert snapshot["rejected_count"] == 1


@pytest.mark.asyncio
async def test_missing_preferred_download_client_falls_back_to_next_source(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, _provider, search_log_id = await _seed(db_factory)
    download_service = AsyncMock()
    download_service.send_to_client.side_effect = [
        ProviderError("download", "No NZB download client configured"),
        SimpleNamespace(state=DownloadState.SENT, error_message=None),
    ]

    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome_with_indexer_queue_fallback(target),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=download_service,
            intervention_service=AsyncMock(),
            runner=None,
            source_priority=["usenet", "torrent", "direct"],
        )

    assert routed.action_status == "downloading"
    assert download_service.send_to_client.await_count == 2
    assert routed.notices == ("Usenet Indexer could not be queued; continuing with other sources.",)


@pytest.mark.asyncio
async def test_automatic_quota_reserve_skips_direct_and_preserves_manual_slots(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, provider, search_log_id = await _seed(db_factory)
    download_service = AsyncMock()
    planner = AsyncMock()
    async with db_factory() as session:
        config = await session.get(DirectProviderConfig, provider.provider_config_id)
        assert config is not None
        config.manifest_snapshot = {"capabilities": {"quota": True}}
        config.configuration_metadata = {
            "automatic_quota_reserve": 5,
            "quota_status": {
                "remaining": 5,
                "limit": 25,
                "window_seconds": 64_800,
                "reset_at": None,
                "observed_at": "2026-07-31T12:00:00+00:00",
            },
        }
        await session.commit()

        routed = await route_search_acquisition(
            session,
            outcome=_outcome_with_indexer_fallback(target, provider),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=download_service,
            intervention_service=AsyncMock(),
            runner=SimpleNamespace(dispatch=AsyncMock()),
            source_priority=["direct", "torrent", "usenet"],
            planner=planner,
        )

    assert routed.source_kind == "indexer"
    assert routed.notices == (
        "GetComics automatic reserve reached; reserved slots remain available for manual grabs.",
    )
    planner.assert_not_awaited()
    download_service.send_to_client.assert_awaited_once()


@pytest.mark.asyncio
async def test_non_intervention_direct_failure_without_fallback_does_not_queue_review(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, provider, search_log_id = await _seed(db_factory)
    intervention_service = AsyncMock()
    planner = AsyncMock(
        side_effect=DirectAcquisitionPlanningError(
            "source_authentication_required",
            "Source authentication is required.",
            failure_class=DirectArtifactFailureClass.PROVIDER_UNAVAILABLE,
            intervention=False,
        )
    )

    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome(target, provider),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=AsyncMock(),
            intervention_service=intervention_service,
            runner=SimpleNamespace(dispatch=AsyncMock()),
            planner=planner,
        )

    assert routed.grabbed == 0
    assert routed.queued == 0
    assert routed.action_status == "source_unavailable"
    intervention_service.create_direct_pending_match.assert_not_awaited()


async def test_ineligible_scope_never_creates_discoveries_or_queues_sources(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, provider, search_log_id = await _seed(db_factory)
    download_service = AsyncMock()
    intervention_service = AsyncMock()
    runner = SimpleNamespace(dispatch=AsyncMock())
    planner = AsyncMock()
    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome_with_indexer_fallback(target, provider),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=download_service,
            intervention_service=intervention_service,
            runner=runner,
            planner=planner,
            eligibility_check=AsyncMock(return_value=False),
        )
        assert list(await session.scalars(select(DirectAcquisitionAttempt))) == []
    assert (routed.grabbed, routed.queued, routed.action_status) == (0, 0, "no_longer_eligible")
    download_service.send_to_client.assert_not_awaited()
    intervention_service.create_pending_match.assert_not_awaited()
    intervention_service.create_direct_pending_match.assert_not_awaited()
    planner.assert_not_awaited()
    runner.dispatch.assert_not_awaited()


async def test_scope_revoked_during_direct_resolution_cancels_plan_before_dispatch(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, provider, search_log_id = await _seed(db_factory)
    runner = SimpleNamespace(dispatch=AsyncMock())
    download_service = AsyncMock()
    intervention_service = AsyncMock()

    async def plan(session: AsyncSession, *, acquisition_id: int):
        attempt = await session.get(DirectAcquisitionAttempt, acquisition_id)
        assert attempt is not None
        attempt.state = DirectAcquisitionState.PLANNED
        artifact = DirectArtifactAttempt(
            acquisition_attempt_id=attempt.id,
            sequence_no=0,
            artifact_identity="opaque-route",
            route_kind=DirectArtifactRouteKind.DIRECT,
            host_kind=DirectArtifactHostKind.GENERIC_HTTPS,
            state=DirectArtifactState.PLANNED,
            is_selected=True,
        )
        session.add(artifact)
        await session.commit()
        # Model a user action while provider resolution is in flight.
        async with db_factory() as changed:
            issue = await changed.get(Issue, target.issue_id)
            assert issue is not None
            issue.manual_skip = True
            await changed.commit()
        return SimpleNamespace(attempt=attempt, selected_artifact=artifact, initial_source=None)

    async with db_factory() as session:

        async def eligible() -> bool:
            return (
                await session.scalar(select(Issue.manual_skip).where(Issue.id == target.issue_id))
                is False
            )

        routed = await route_search_acquisition(
            session,
            outcome=_outcome_with_indexer_fallback(target, provider),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=download_service,
            intervention_service=intervention_service,
            runner=runner,
            source_priority=["direct", "torrent", "usenet"],
            planner=plan,
            eligibility_check=eligible,
        )
        await session.commit()
    assert routed.action_status == "no_longer_eligible"
    runner.dispatch.assert_not_awaited()
    download_service.send_to_client.assert_not_awaited()
    intervention_service.create_direct_pending_match.assert_not_awaited()
    async with db_factory() as session:
        attempt = await session.scalar(select(DirectAcquisitionAttempt))
        artifact = await session.scalar(select(DirectArtifactAttempt))
        config = await session.get(DirectProviderConfig, provider.provider_config_id)
        assert attempt is not None and artifact is not None and config is not None
        assert attempt.state is DirectAcquisitionState.CANCELLED
        assert artifact.state is DirectArtifactState.CANCELLED
        assert attempt.failure_class is DirectArtifactFailureClass.USER_ACTION
        assert attempt.failure_code == "no_longer_eligible"
        assert artifact.failure_class is DirectArtifactFailureClass.USER_ACTION
        assert attempt.completed_at is not None and artifact.completed_at is not None
        assert attempt.progress_snapshot["stage"] == "cancelled"
        assert config.state is DirectProviderState.HEALTHY


@pytest.mark.parametrize("intervention", [False, True])
async def test_scope_revoked_during_direct_failure_prevents_review_and_fallback(
    db_factory: async_sessionmaker[AsyncSession], intervention: bool
) -> None:
    target, provider, search_log_id = await _seed(db_factory)
    is_eligible = True
    download_service = AsyncMock()
    intervention_service = AsyncMock()
    runner = SimpleNamespace(dispatch=AsyncMock())

    async def eligible() -> bool:
        return is_eligible

    async def fail(session: AsyncSession, *, acquisition_id: int):
        nonlocal is_eligible
        attempt = await session.get(DirectAcquisitionAttempt, acquisition_id)
        assert attempt is not None
        # A real planner records its failure state before raising.
        attempt.state = (
            DirectAcquisitionState.INTERVENTION if intervention else DirectAcquisitionState.FAILED
        )
        attempt.failure_class = DirectArtifactFailureClass.PROVIDER_UNAVAILABLE
        attempt.failure_code = "provider_unavailable"
        is_eligible = False
        raise DirectAcquisitionPlanningError(
            "provider_unavailable", "Unavailable", intervention=intervention
        )

    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome_with_indexer_fallback(target, provider),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=download_service,
            intervention_service=intervention_service,
            runner=runner,
            source_priority=["direct", "torrent", "usenet"],
            planner=fail,
            eligibility_check=eligible,
        )
        await session.commit()
        attempt = await session.scalar(select(DirectAcquisitionAttempt))
        assert attempt is not None
        if intervention:
            assert attempt.state is DirectAcquisitionState.CANCELLED
            assert attempt.failure_class is DirectArtifactFailureClass.USER_ACTION
        else:
            assert attempt.state is DirectAcquisitionState.FAILED
            assert attempt.failure_code == "provider_unavailable"
    assert routed.action_status == "no_longer_eligible"
    download_service.send_to_client.assert_not_awaited()
    intervention_service.create_direct_pending_match.assert_not_awaited()
    runner.dispatch.assert_not_awaited()


async def test_eligibility_is_rechecked_before_fallback_after_indexer_network_failure(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, _provider, search_log_id = await _seed(db_factory)
    is_eligible = True

    async def eligible() -> bool:
        return is_eligible

    async def failed_send(*_args):
        nonlocal is_eligible
        is_eligible = False
        raise ProviderError("download", "No NZB client")

    download_service = AsyncMock()
    download_service.send_to_client.side_effect = failed_send
    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome_with_indexer_queue_fallback(target),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=download_service,
            intervention_service=AsyncMock(),
            runner=None,
            eligibility_check=eligible,
        )
    assert routed.action_status == "no_longer_eligible"
    download_service.send_to_client.assert_awaited_once()


async def test_eligible_scope_keeps_normal_indexer_acquisition(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, _provider, search_log_id = await _seed(db_factory)
    download_service = AsyncMock()
    download_service.send_to_client.return_value = SimpleNamespace(state=DownloadState.SENT)
    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome_with_indexer_queue_fallback(target),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=download_service,
            intervention_service=AsyncMock(),
            runner=None,
            eligibility_check=AsyncMock(return_value=True),
        )
    assert routed.action_status == "downloading"
    assert routed.grabbed == 1
    download_service.send_to_client.assert_awaited_once()


async def test_scope_revoked_after_discovery_does_not_leave_intervention_orphans(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, provider, search_log_id = await _seed(db_factory)
    intervention_service = AsyncMock()
    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome(target, provider),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "never"},
            download_service=AsyncMock(),
            intervention_service=intervention_service,
            runner=None,
            eligibility_check=AsyncMock(side_effect=[True, False]),
        )
        attempt = await session.scalar(select(DirectAcquisitionAttempt))
        assert attempt is not None
        assert attempt.state is DirectAcquisitionState.CANCELLED
        assert attempt.failure_class is DirectArtifactFailureClass.USER_ACTION
    assert routed.action_status == "no_longer_eligible"
    intervention_service.create_direct_pending_match.assert_not_awaited()


async def test_scope_revoked_during_pending_lookup_does_not_queue_new_review(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, _provider, search_log_id = await _seed(db_factory)
    is_eligible = True
    intervention_service = AsyncMock()

    async def eligible() -> bool:
        return is_eligible

    async def pending_lookup(*_args) -> bool:
        nonlocal is_eligible
        is_eligible = False
        return False

    intervention_service.has_pending_for_issue.side_effect = pending_lookup
    async with db_factory() as session:
        routed = await route_search_acquisition(
            session,
            outcome=_outcome_with_indexer_queue_fallback(target),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "never"},
            download_service=AsyncMock(),
            intervention_service=intervention_service,
            runner=None,
            eligibility_check=eligible,
        )
    assert routed.action_status == "no_longer_eligible"
    intervention_service.create_pending_match.assert_not_awaited()


async def test_eligible_scope_keeps_direct_dispatch_without_open_read_transaction(
    db_factory: async_sessionmaker[AsyncSession],
) -> None:
    target, provider, search_log_id = await _seed(db_factory)
    planner = AsyncMock(
        return_value=SimpleNamespace(
            attempt=SimpleNamespace(id=1),
            selected_artifact=SimpleNamespace(id=22),
            initial_source=None,
        )
    )
    async with db_factory() as session:

        async def eligible() -> bool:
            return (
                await session.scalar(select(Issue.manual_skip).where(Issue.id == target.issue_id))
                is False
            )

        async def dispatch(*_args, **_kwargs) -> bool:
            assert not session.in_transaction()
            return True

        runner = SimpleNamespace(dispatch=AsyncMock(side_effect=dispatch))
        routed = await route_search_acquisition(
            session,
            outcome=_outcome(target, provider),
            search_log_id=search_log_id,
            eval_kwargs={},
            type_thresholds={"issue": "high"},
            download_service=AsyncMock(),
            intervention_service=AsyncMock(),
            runner=runner,
            planner=planner,
            eligibility_check=eligible,
        )
    assert routed.action_status == "downloading"
    runner.dispatch.assert_awaited_once_with(1, 22, initial_source=None)
