"""AirDC++ search stays opt-in and routes acquisition through its native adapter."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock

import pytest

from pullbox.core.acquisition import AcquisitionProtocol
from pullbox.core.exceptions import ProviderError
from pullbox.models.issue import IssueType
from pullbox.providers.base import ReleaseResult
from pullbox.services.airdcpp_automatic_search import attach_automatic_airdcpp_search
from pullbox.services.airdcpp_search_types import (
    DcMetrics,
    DcRoute,
    DcSearchOutcome,
    DcValidatedCandidate,
)
from pullbox.services.release_validator import ReleaseValidator
from pullbox.services.search_acquisition_router import route_search_acquisition
from pullbox.services.search_targets import IssueSearchOutcome, IssueSearchTarget


def _outcome() -> IssueSearchOutcome:
    target = IssueSearchTarget(
        issue_id=1,
        series_id=2,
        series_title="Example Comic",
        issue_number=1,
        issue_type=IssueType.ISSUE,
        series_year=2026,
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
    )


def test_dc_route_availability_cannot_override_language_or_score_floor():
    from pullbox.services.search_source_selection import rank_search_sources

    def candidate(language, slots):
        release = ReleaseResult(
            f"Example Comic 001 (2026) [{language}].cbz",
            "DC",
            "airdcpp://client/7/opaque",
            100_000_000,
            1,
            None,
            None,
            None,
            protocol=AcquisitionProtocol.DC,
        )
        validation = ReleaseValidator().validate_all_results(
            [release], wanted_series="Example Comic", wanted_issue=1, wanted_year=2026
        )[0][0]
        return DcValidatedCandidate(
            release,
            validation,
            DcRoute(
                7,
                "airdcpp:7",
                44,
                language,
                datetime.now(UTC) + timedelta(minutes=1),
                "CUO74LMZUQMQCBR5UKTIFJPO32LVUH5VZBOL54Y",
                100_000_000,
            ),
            DcMetrics(3, slots, 3, 1_000_000),
        )

    english, french = candidate("English", 3), candidate("French", 1)
    outcome = replace(
        _outcome(),
        target=replace(_outcome().target, language="fr"),
        dc_outcome=DcSearchOutcome((english, french), (), (), 1, 2, 0, 1, False),
    )
    ranked = rank_search_sources(outcome, {"preferred_language": "en"})
    assert [r.dc_result for r in ranked] == [french, english]
    # The language penalty puts the English result at 70.5, versus 88.5 for French.
    ranked = rank_search_sources(outcome, {"min_score": 80})
    assert [r.dc_result for r in ranked] == [french]


@pytest.mark.asyncio
async def test_automatic_search_attaches_low_priority_evaluation_after_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dc_outcome = DcSearchOutcome((), (), (), 0, 0, 0, 3, False)
    coordinator = AsyncMock()
    coordinator.search.return_value = dc_outcome
    session = AsyncMock()
    operation = SimpleNamespace(config_id=7)
    monkeypatch.setattr(
        "pullbox.services.airdcpp_automatic_search.get_airdcpp_supervisor_registry",
        lambda: object(),
    )
    monkeypatch.setattr(
        "pullbox.services.airdcpp_automatic_search.get_airdcpp_search_coordinator",
        lambda: coordinator,
    )
    load_clients = AsyncMock(return_value=(operation,))
    monkeypatch.setattr(
        "pullbox.services.airdcpp_automatic_search.load_airdcpp_search_clients",
        load_clients,
    )

    attached = await attach_automatic_airdcpp_search(
        session,
        _outcome(),
        validator_kwargs={"min_series_similarity": 0.8},
    )

    session.commit.assert_awaited_once()
    load_clients.assert_awaited_once_with(session, ANY, automatic=True)
    coordinator.search.assert_awaited_once_with(
        (operation,),
        attached.target,
        manual=False,
        validator_kwargs={"min_series_similarity": 0.8},
    )
    assert attached.dc_outcome is dc_outcome
    assert attached.search_details["dc_results_count"] == 0
    assert attached.search_details["dc_elapsed_ms"] == 3


@pytest.mark.asyncio
async def test_automatic_search_is_noop_without_runtime_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = _outcome()
    session = AsyncMock()
    monkeypatch.setattr(
        "pullbox.services.airdcpp_automatic_search.get_airdcpp_supervisor_registry",
        lambda: None,
    )

    attached = await attach_automatic_airdcpp_search(session, original)

    assert attached is original
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_unavailable_automatic_dc_client_falls_back_to_indexer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = ReleaseResult(
        title="Example Comic 001 (2026).cbz",
        indexer_name="Dedicated Air",
        download_url="airdcpp://client/7/opaque",
        size_bytes=100_000_000,
        age_days=None,
        seeders=None,
        leechers=None,
        grabs=None,
        is_torrent=False,
        category=None,
        published_at=None,
        protocol=AcquisitionProtocol.DC,
    )
    target = _outcome().target
    validation = ReleaseValidator().validate_all_results(
        [release],
        wanted_series=target.series_title,
        wanted_issue=target.issue_number,
        wanted_year=target.series_year,
    )[0][0]
    candidate = DcValidatedCandidate(
        release=release,
        validation=validation,
        route=DcRoute(
            client_config_id=7,
            client_identity="airdcpp:7",
            search_instance_id=44,
            grouped_result_id="opaque-result",
            result_expires_at=datetime.now(UTC) + timedelta(minutes=1),
            tth="CUO74LMZUQMQCBR5UKTIFJPO32LVUH5VZBOL54Y",
            size_bytes=100_000_000,
        ),
        metrics=DcMetrics(2, 1, 2, 1_000_000),
    )
    fallback_release = replace(
        release,
        protocol=AcquisitionProtocol.USENET,
        download_url="https://indexer.test/test.nzb",
        indexer_name="Test NZB",
    )
    fallback_validation = replace(validation, release=fallback_release)
    outcome = replace(
        _outcome(),
        raw_results=[fallback_release],
        matched=[fallback_validation],
        dc_outcome=DcSearchOutcome((candidate,), (), (), 1, 1, 0, 1, False),
    )
    monkeypatch.setattr(
        "pullbox.services.airdcpp_search_acquisition.ready_dc_client",
        AsyncMock(side_effect=ProviderError("airdcpp", "Not ready")),
    )
    download = AsyncMock()
    intervention = AsyncMock()

    routed = await route_search_acquisition(
        AsyncMock(scalar=AsyncMock(return_value=None)),
        outcome=outcome,
        search_log_id=1,
        eval_kwargs={},
        type_thresholds={"issue": "high"},
        download_service=download,
        intervention_service=intervention,
        runner=None,
        source_priority=["dc", "usenet", "torrent", "direct"],
    )

    assert routed.source_kind == "indexer"
    assert routed.action_status == "downloading"
    assert routed.grabbed == 1
    assert routed.queued == 0
    assert routed.notices
    download.send_to_client.assert_awaited_once()
    intervention.create_pending_match.assert_not_awaited()
