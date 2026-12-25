"""Planning direct candidates into restart-safe acquisition attempts."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    DirectArtifactFailureClass,
    DirectArtifactHostKind,
    DirectArtifactState,
    DirectHostAccountState,
    DirectHostConfig,
    DirectProviderConfig,
    DirectProviderState,
    DirectResolverKind,
)
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.series import Series, SeriesStatus, SeriesType
from pullbox.providers.direct.client import DirectProviderClientError
from pullbox.providers.direct.contract import (
    DirectArtifact,
    DirectArtifactCoverage,
    DirectArtifactRoute,
    DirectMirror,
    DirectQuotaStatus,
    DirectResolveResponse,
    DirectResolverProfile,
)
from pullbox.services.blocklist_service import BlocklistService
from pullbox.services.direct_acquisition_planner_service import (
    DirectAcquisitionPlanningError,
    direct_route_identity,
    plan_direct_acquisition,
    plan_direct_acquisition_with_provider_fallback,
    resolve_planned_artifact_source,
)
from pullbox.services.direct_resolver_service import ProviderResolverOption
from tests.sqlite_schema import create_test_schema

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

NOW = datetime(2026, 7, 28, 10, 0, tzinfo=UTC)


async def test_hidden_provider_alternate_is_planned_after_primary_failure(
    session: AsyncSession,
) -> None:
    alternate_provider = DirectProviderConfig(
        id=2,
        provider_id="community.libgen",
        display_name="LibGen",
        endpoint="http://libgen:8080",
        enabled=True,
        priority=20,
        state=DirectProviderState.HEALTHY,
    )
    primary = DirectAcquisitionAttempt(
        request_key="primary-fingerprint-result",
        issue_id=1,
        provider_config_id=1,
        provider_identity="community.getcomics",
        provider_candidate_id="primary-candidate",
        state=DirectAcquisitionState.DISCOVERED,
        requested_coverage={"issue_numbers": ["1"]},
        candidate_snapshot={"display_title": "Planner Series 001", "visible": True},
        plan_snapshot={},
        progress_snapshot={},
    )
    alternate = DirectAcquisitionAttempt(
        request_key="alternate-fingerprint-result",
        issue_id=1,
        provider_config_id=2,
        provider_identity="community.libgen",
        provider_candidate_id="alternate-candidate",
        state=DirectAcquisitionState.DISCOVERED,
        requested_coverage={"issue_numbers": ["1"]},
        candidate_snapshot={"display_title": "Planner Series 001", "visible": False},
        plan_snapshot={},
        progress_snapshot={},
    )
    session.add_all([alternate_provider, primary, alternate])
    await session.flush()
    primary.candidate_snapshot = {
        **primary.candidate_snapshot,
        "alternate_attempt_ids": [alternate.id],
    }
    alternate.candidate_snapshot = {
        **alternate.candidate_snapshot,
        "primary_attempt_id": primary.id,
    }
    planned_artifact = SimpleNamespace(id=88)
    calls: list[int] = []

    async def planner(
        _session: AsyncSession,
        *,
        acquisition_id: int,
        **_kwargs: object,
    ) -> object:
        calls.append(acquisition_id)
        if acquisition_id == primary.id:
            primary.state = DirectAcquisitionState.FAILED
            raise DirectAcquisitionPlanningError(
                "provider_resolve_unavailable",
                "The provider is unavailable.",
                failure_class=DirectArtifactFailureClass.PROVIDER_UNAVAILABLE,
            )
        alternate.state = DirectAcquisitionState.PLANNED
        return SimpleNamespace(
            attempt=alternate,
            selected_artifact=planned_artifact,
            initial_source=object(),
        )

    result = await plan_direct_acquisition_with_provider_fallback(
        session,
        acquisition_id=primary.id,
        planner=planner,
    )

    assert result.attempt is alternate
    assert calls == [primary.id, alternate.id]
    assert primary.progress_snapshot["fallback_attempt_id"] == alternate.id
    assert primary.progress_snapshot["fallback_provider_identity"] == "community.libgen"
    assert alternate.progress_snapshot["fallback_from_attempt_id"] == primary.id
    assert alternate.progress_snapshot["fallback_from_provider_identity"] == "community.getcomics"


async def test_transfer_recovery_skips_the_already_failed_primary_provider(
    session: AsyncSession,
) -> None:
    alternate_provider = DirectProviderConfig(
        id=2,
        provider_id="community.libgen",
        display_name="LibGen",
        endpoint="http://libgen:8080",
        enabled=True,
        priority=20,
        state=DirectProviderState.HEALTHY,
    )
    primary = DirectAcquisitionAttempt(
        request_key="failed-primary-fingerprint-result",
        issue_id=1,
        provider_config_id=1,
        provider_identity="community.getcomics",
        provider_candidate_id="failed-primary-candidate",
        state=DirectAcquisitionState.FAILED,
        failure_class=DirectArtifactFailureClass.PROVIDER_UNAVAILABLE,
        requested_coverage={"issue_numbers": ["1"]},
        candidate_snapshot={"display_title": "Planner Series 001", "visible": True},
        plan_snapshot={},
        progress_snapshot={},
    )
    alternate = DirectAcquisitionAttempt(
        request_key="recovery-alternate-fingerprint-result",
        issue_id=1,
        provider_config_id=2,
        provider_identity="community.libgen",
        provider_candidate_id="recovery-alternate-candidate",
        state=DirectAcquisitionState.DISCOVERED,
        requested_coverage={"issue_numbers": ["1"]},
        candidate_snapshot={"display_title": "Planner Series 001", "visible": False},
        plan_snapshot={},
        progress_snapshot={},
    )
    session.add_all([alternate_provider, primary, alternate])
    await session.flush()
    primary.candidate_snapshot = {
        **primary.candidate_snapshot,
        "alternate_attempt_ids": [alternate.id],
    }
    alternate.candidate_snapshot = {
        **alternate.candidate_snapshot,
        "primary_attempt_id": primary.id,
    }
    calls: list[int] = []

    async def planner(
        _session: AsyncSession,
        *,
        acquisition_id: int,
        **_kwargs: object,
    ) -> object:
        calls.append(acquisition_id)
        if acquisition_id == primary.id:
            raise AssertionError("recovery retried the failed primary provider")
        alternate.state = DirectAcquisitionState.PLANNED
        return SimpleNamespace(
            attempt=alternate,
            selected_artifact=SimpleNamespace(id=89),
            initial_source=object(),
        )

    result = await plan_direct_acquisition_with_provider_fallback(
        session,
        acquisition_id=primary.id,
        planner=planner,
        skip_selected_attempt=True,
    )

    assert result.attempt is alternate
    assert calls == [alternate.id]


@pytest.fixture
async def session(request, tmp_path) -> AsyncGenerator[AsyncSession, None]:
    db = tmp_path / "planner.db" if getattr(request, "param", None) == "disk" else ":memory:"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    async with engine.begin() as connection:
        await create_test_schema(connection)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db_session:
        series = Series(
            id=1,
            comicvine_id=800_001,
            title="Planner Series",
            sort_title="Planner Series",
            year_start=2026,
            status=SeriesStatus.CONTINUING,
            series_type=SeriesType.STANDARD,
            monitored=True,
            issue_count=1,
        )
        db_session.add(series)
        db_session.add(
            Issue(
                id=1,
                series_id=1,
                comicvine_id=800_002,
                issue_number=1,
                issue_type=IssueType.ISSUE,
                status=IssueStatus.WANTED,
            )
        )
        provider = DirectProviderConfig(
            id=1,
            provider_id="community.getcomics",
            display_name="GetComics",
            endpoint="http://provider:8080",
            enabled=True,
            priority=10,
            state=DirectProviderState.HEALTHY,
            negotiated_protocol="direct-download-provider/v1",
            encrypted_bearer_token="unused-in-test",
            configuration_metadata={"allow_private_http": True, "public_values": {}},
            manifest_snapshot={"source_domains": ["getcomics.org"]},
        )
        db_session.add(provider)
        db_session.add_all(
            [
                DirectHostConfig(
                    host_kind=DirectArtifactHostKind.GENERIC_HTTPS,
                    enabled=True,
                    preference=20,
                    account_state=DirectHostAccountState.NOT_CONFIGURED,
                ),
                DirectHostConfig(
                    host_kind=DirectArtifactHostKind.PIXELDRAIN,
                    enabled=True,
                    preference=10,
                    account_state=DirectHostAccountState.HEALTHY,
                ),
                DirectHostConfig(
                    host_kind=DirectArtifactHostKind.TERABOX,
                    enabled=True,
                    preference=5,
                    account_state=DirectHostAccountState.AUTHENTICATION_REQUIRED,
                ),
            ]
        )
        db_session.add(
            DirectAcquisitionAttempt(
                id=1,
                request_key="direct-search:test",
                issue_id=1,
                provider_config_id=1,
                provider_identity="community.getcomics",
                provider_candidate_id="candidate-1",
                state=DirectAcquisitionState.DISCOVERED,
                requested_coverage={"issue_numbers": ["1"], "issue_type": "issue"},
                candidate_snapshot={"display_title": "Planner Series 001 (2026)"},
                plan_snapshot={},
                progress_snapshot={"stage": "discovered"},
            )
        )
        await db_session.commit()
        yield db_session
    await engine.dispose()


def _response(*, reverse: bool = False) -> DirectResolveResponse:
    mirrors = [
        DirectMirror(
            mirror_id="generic-mirror",
            host_kind="generic_https",
            final_url="https://files.example.test/signed.cbz?token=hidden",
            size_bytes=100,
        ),
        DirectMirror(
            mirror_id="pixel-mirror",
            host_kind="pixeldrain",
            share_url="https://pixeldrain.com/u/abc123",
            size_bytes=100,
            checksum="md5:11111111111111111111111111111111",
        ),
        DirectMirror(
            mirror_id="terabox-mirror",
            host_kind="terabox",
            share_url="https://terabox.com/s/example",
            size_bytes=100,
        ),
    ]
    if reverse:
        mirrors.reverse()
    return DirectResolveResponse(
        protocol_version="direct-download-provider/v1",
        request_id="00000000-0000-0000-0000-000000000001",
        artifacts=[
            DirectArtifact(
                artifact_id="provider-artifact-1",
                coverage=DirectArtifactCoverage(issue_numbers=["1"]),
                route=DirectArtifactRoute.DIRECT_ARTIFACT,
                format="cbz",
                quality="digital",
                size_bytes=100,
                mirrors=mirrors,
            )
        ],
    )


def _generic_response() -> DirectResolveResponse:
    return DirectResolveResponse(
        protocol_version="direct-download-provider/v1",
        request_id="00000000-0000-0000-0000-000000000001",
        artifacts=[
            DirectArtifact(
                artifact_id="provider-artifact-1",
                coverage=DirectArtifactCoverage(issue_numbers=["1"]),
                route=DirectArtifactRoute.DIRECT_ARTIFACT,
                format="cbz",
                quality="digital",
                size_bytes=100,
                mirrors=[
                    DirectMirror(
                        mirror_id="generic-mirror",
                        host_kind="generic_https",
                        final_url="https://files.example.test/signed.cbz?token=hidden",
                        size_bytes=100,
                    )
                ],
            )
        ],
    )


class _ResolveClient:
    def __init__(self, response: DirectResolveResponse) -> None:
        self.response = response
        self.requests: list[Any] = []
        self.closed = False

    async def resolve(self, request: Any) -> DirectResolveResponse:
        self.requests.append(request)
        return self.response.model_copy(update={"request_id": request.request_id})

    async def aclose(self) -> None:
        self.closed = True


class _FallbackResolveClient(_ResolveClient):
    failure_code = "resolver_timed_out"

    async def resolve(self, request: Any) -> DirectResolveResponse:
        self.requests.append(request)
        profile = request.resolver_profile
        if profile is None:
            raise DirectProviderClientError(
                "browser_challenge_required",
                "Browser challenge required.",
                retryable=True,
            )
        if profile.endpoint == "http://flaresolverr:8191":
            raise DirectProviderClientError(
                self.failure_code,
                "Resolver timed out.",
                retryable=True,
            )
        return self.response.model_copy(update={"request_id": request.request_id})


class _FailingResolveClient(_ResolveClient):
    def __init__(self, error: DirectProviderClientError) -> None:
        super().__init__(_response())
        self.error = error

    async def resolve(self, request: Any) -> DirectResolveResponse:
        self.requests.append(request)
        raise self.error


@pytest.mark.asyncio
async def test_planning_selects_best_eligible_route_and_persists_no_urls(
    session: AsyncSession,
) -> None:
    client = _ResolveClient(_response())

    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: client,
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert result.attempt.state is DirectAcquisitionState.PLANNED
    assert result.selected_artifact.host_kind is DirectArtifactHostKind.PIXELDRAIN
    assert result.selected_artifact.state is DirectArtifactState.PLANNED
    assert result.selected_artifact.is_selected is True
    assert result.plan.complete is True
    assert result.plan.pinned_route_applied is False
    rendered = repr(result.attempt.plan_snapshot)
    assert "https://" not in rendered
    assert "signed.cbz" not in rendered
    assert "token" not in rendered.casefold()
    assert "pixel-mirror" in rendered
    assert client.closed is True


@pytest.mark.asyncio
async def test_story_only_candidate_is_rejected_before_resolving_routes(session):
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    attempt.candidate_snapshot = {
        "display_title": "Marvel Comics Presents 158 B Story (1994) (digital) (Marika-Empire)"
    }
    await session.commit()
    client = _ResolveClient(_response())
    with pytest.raises(DirectAcquisitionPlanningError) as caught:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: client,
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )
    assert caught.value.code == "partial_issue"
    assert "complete issue" in str(caught.value)
    assert client.requests == []
    assert attempt.plan_snapshot == {}


@pytest.mark.asyncio
async def test_story_only_artifact_cannot_claim_complete_issue_coverage(session):
    response = _response()
    response.artifacts[0].coverage.description = "Planner Series 001 [B Story]"
    client = _ResolveClient(response)
    with pytest.raises(DirectAcquisitionPlanningError) as caught:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: client,
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )
    assert caught.value.code == "partial_issue"
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt.plan_snapshot == {}


@pytest.mark.asyncio
async def test_story_extract_does_not_hide_complete_alternative(session):
    response = _response()
    partial = response.artifacts[0].model_copy(deep=True)
    partial.artifact_id = "story-only"
    partial.coverage.description = "Planner Series 001 [B Story]"
    response.artifacts.insert(0, partial)
    client = _ResolveClient(response)
    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: client,
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )
    assert result.plan.complete
    assert result.attempt.state is DirectAcquisitionState.PLANNED
    assert "story-only" not in repr(result.attempt.plan_snapshot)


@pytest.mark.asyncio
async def test_planning_uses_estimated_size_for_ranking_not_transfer_identity(
    session: AsyncSession,
) -> None:
    response = _generic_response()
    response.artifacts[0].size_is_estimate = True
    response.artifacts[0].mirrors[0].size_bytes = None

    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(response),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert result.selected_artifact.expected_size == 100
    assert result.initial_source.expected_size is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "requested_coverage",
    [
        {"issue_numbers": ["1"], "issue_type": "deluxe"},
        {"issue_numbers": ["1"], "issue_type": "deluxe", "volume": "1"},
    ],
)
async def test_planning_accepts_matching_volume_only_coverage_for_collection(
    session: AsyncSession,
    requested_coverage: dict[str, object],
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    attempt.requested_coverage = requested_coverage
    response = _response()
    response.artifacts[0].coverage = DirectArtifactCoverage(volume="1")
    await session.flush()

    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(response),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert result.plan.complete is True
    assert result.plan.requested == frozenset({"1"})
    assert result.selected_artifact.host_kind is DirectArtifactHostKind.PIXELDRAIN


@pytest.mark.asyncio
@pytest.mark.parametrize("artifact_volume", ["1-3", None])
async def test_volume_set_does_not_prove_coverage_of_a_single_book(
    session: AsyncSession, artifact_volume: str | None
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    attempt.requested_coverage = {"issue_numbers": ["3"], "issue_type": "hc", "volume": "3"}
    attempt.candidate_snapshot = {
        "raw_title": "Planner Series Vol. 1-3",
        "parsed": {"volume": "1-3"},
        "semantic_decision": {"is_match": True, "series_similarity": 1.0},
    }
    response = _response()
    response.artifacts[0].coverage = DirectArtifactCoverage(volume=artifact_volume)
    await session.flush()
    with pytest.raises(DirectAcquisitionPlanningError) as failure:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: _ResolveClient(response),
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )
    assert failure.value.code == "artifact_coverage_unverified"


@pytest.mark.asyncio
async def test_planning_persists_selected_contiguous_pack_coverage(
    session: AsyncSession,
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    attempt.requested_coverage = {"issue_numbers": ["5"], "issue_type": "issue"}
    response = _response()
    response.artifacts[0].coverage = DirectArtifactCoverage(issue_numbers=["5", "6"])
    await session.flush()

    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(response),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert result.attempt.plan_snapshot["coverage"]["selected_content_issue_numbers"] == ["5", "6"]


@pytest.mark.parametrize(
    ("coverage", "enabled", "expected"),
    [
        ([], True, "artifact_coverage_unverified"),
        (["2"], True, "artifact_coverage_unverified"),
        ([], False, "no_eligible_complete_plan"),
        (["1"], False, "no_eligible_complete_plan"),
    ],
)
async def test_planning_distinguishes_missing_coverage_from_disabled_routes(
    session: AsyncSession,
    coverage: list[str],
    enabled: bool,
    expected: str,
) -> None:
    response = _generic_response()
    response.artifacts[0].coverage = DirectArtifactCoverage(issue_numbers=coverage)
    config = await session.scalar(
        select(DirectHostConfig).where(
            DirectHostConfig.host_kind == DirectArtifactHostKind.GENERIC_HTTPS
        )
    )
    config.enabled = enabled
    with pytest.raises(DirectAcquisitionPlanningError) as failure:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: _ResolveClient(response),
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )
    assert failure.value.code == expected
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt.state is DirectAcquisitionState.INTERVENTION
    assert attempt.failure_code == expected
    assert not attempt.artifact_attempts


async def test_ineligible_covering_route_is_not_reported_as_missing_provider_coverage(
    session: AsyncSession,
) -> None:
    response = _generic_response()
    wrong = response.artifacts[0].model_copy(deep=True)
    wrong.artifact_id = "unrelated-artifact"
    wrong.coverage = DirectArtifactCoverage(issue_numbers=["2"])
    response.artifacts[0].mirrors = [
        DirectMirror(
            mirror_id="disabled-covering-route",
            host_kind="terabox",
            share_url="https://terabox.com/s/disabled",
        )
    ]
    response.artifacts.append(wrong)
    with pytest.raises(DirectAcquisitionPlanningError) as failure:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: _ResolveClient(response),
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )
    assert failure.value.code == "no_eligible_complete_plan"


@pytest.mark.parametrize(("count", "target"), [(8, 3), (8, 7), (4, 1), (4, 2), (4, 3), (4, 4)])
async def test_house_of_m_corrected_pack_coverage_plans_each_requested_issue(
    session: AsyncSession,
    count: int,
    target: int,
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    attempt.state = DirectAcquisitionState.INTERVENTION
    attempt.failure_code = "no_eligible_complete_plan"
    attempt.requested_coverage = {"issue_numbers": [str(target)], "issue_type": "issue"}
    response = _generic_response()
    numbers = [str(n) for n in range(1, count + 1)]
    response.artifacts[0].coverage = DirectArtifactCoverage(
        issue_numbers=numbers,
        description="House of M" if count == 8 else "House of M - Masters of Evil",
    )
    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(response),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )
    assert result.plan.complete
    assert result.plan.requested == frozenset({str(target)})
    assert result.attempt.plan_snapshot["coverage"]["selected_content_issue_numbers"] == numbers
    assert result.attempt.failure_code is None
    assert result.attempt.state is DirectAcquisitionState.PLANNED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested_coverage", "artifact_volume"),
    [
        ({"issue_numbers": ["1"], "issue_type": "issue"}, "1"),
        (
            {"issue_numbers": ["1"], "issue_type": "deluxe", "volume": "1"},
            "2",
        ),
    ],
)
async def test_planning_rejects_unsafe_volume_only_coverage(
    session: AsyncSession,
    requested_coverage: dict[str, object],
    artifact_volume: str,
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    attempt.requested_coverage = requested_coverage
    response = _response()
    response.artifacts[0].coverage = DirectArtifactCoverage(volume=artifact_volume)
    await session.flush()

    with pytest.raises(DirectAcquisitionPlanningError) as error:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: _ResolveClient(response),
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )

    assert error.value.code == "artifact_coverage_unverified"


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "standard",
        "wrong_year",
        "no_count",
        "ongoing",
        "unknown_status",
        "multi",
        "partial",
        "next_page",
        "wrong_parent",
        "wrong_number",
        "timeout",
        "rate_limited",
        "issue_conflict",
        "series_crosswalk",
        "issue_crosswalk",
        "stale",
        "no_credentials",
        "both_agree",
        "both_issue_conflict",
        "both_year_conflict",
    ],
)
@pytest.mark.parametrize("session", ["disk"], indirect=True)
async def test_metron_one_shot_verification(session, monkeypatch, failure, tmp_path):
    from unittest.mock import AsyncMock

    from pullbox.core.encryption import encrypt_secret
    from pullbox.core.metadata_identity import (
        ExternalIdentityRef,
        IdentityNamespace,
        MetadataEntityKind,
        MetadataSource,
    )
    from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
    from pullbox.models.metadata_source import MetadataSourceConfig
    from pullbox.providers.metadata.metron import MetronSource
    from pullbox.schemas.metadata_sources import (
        MetadataFetch,
        MetadataPage,
        ProviderIssueRead,
        ProviderSeriesRead,
        SourceStatus,
    )
    from pullbox.services.direct_one_shot_review import assess_one_shot, review_file

    src = MetadataSource.METRON_API
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    attempt.provider_identity = "pullbox.getcomics"
    provider = await session.get(DirectProviderConfig, 1)
    provider.provider_id = "pullbox.getcomics"
    attempt.state = DirectAcquisitionState.INTERVENTION
    attempt.failure_code = "artifact_coverage_unverified"
    title = "Planner Series"
    attempt.candidate_snapshot = {
        "display_title": f"{title} (2026)",
        "parsed": {"year": 2026, "series_title": title, "issue_numbers": []},
    }
    session.add(
        MetadataSourceConfig(
            source=src.value,
            enabled=True,
            priority=1,
            credential_secret=None if failure == "no_credentials" else encrypt_secret("fixture"),
        )
    )
    session.add(
        SeriesExternalIdentity(
            series_id=1,
            identity_namespace="metron",
            external_id="71",
            verification_state="stale" if failure == "stale" else "verified",
            evidence_kind="user_selection",
        )
    )
    if failure == "issue_conflict":
        session.add(
            IssueExternalIdentity(
                issue_id=1,
                identity_namespace="metron",
                external_id="99",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
    if failure in {"both_agree", "both_issue_conflict", "both_year_conflict"}:
        import sqlite3
        from contextlib import closing

        from pullbox.models.config import SystemConfig
        from pullbox.providers.metadata.gcd_local_database import validate_candidate
        from pullbox.services.gcd_local_activation import ACTIVE_KEY
        from tests.api.test_gcd_local import gcd_dump

        path = gcd_dump(tmp_path / "gcd.db")
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("ALTER TABLE gcd_series ADD COLUMN is_singleton INTEGER")
            db.execute("ALTER TABLE gcd_series ADD COLUMN publishing_format TEXT")
            db.execute(
                "UPDATE gcd_series SET is_singleton=1, publishing_format='one-shot', "
                "year_began=? WHERE id=3001",
                (2025 if failure == "both_year_conflict" else 2026,),
            )
        snapshot = await validate_candidate(str(path))
        session.add_all(
            [
                SystemConfig(key=ACTIVE_KEY, value=snapshot.model_dump_json()),
                MetadataSourceConfig(
                    source="gcd_local",
                    enabled=True,
                    priority=2,
                    settings={"database_path": snapshot.path},
                ),
                SeriesExternalIdentity(
                    series_id=1,
                    identity_namespace="gcd",
                    external_id="3001",
                    verification_state="verified",
                    evidence_kind="user_selection",
                ),
            ]
        )
    await session.commit()
    profile = ProviderSeriesRead(
        source=src,
        identity_namespace=src.identity_namespace,
        external_id="71",
        title=title,
        year_start=2025 if failure == "wrong_year" else 2026,
        series_type="standard" if failure == "standard" else "one_shot",
        issue_count=None if failure == "no_count" else 1,
        status={"ongoing": "continuing", "unknown_status": None}.get(failure, "ended"),
        cross_identities=[
            ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.SERIES, "123")
        ]
        if failure == "series_crosswalk"
        else [],
    )
    member = ProviderIssueRead(
        source=src,
        identity_namespace=src.identity_namespace,
        external_id="88",
        series_external_id="72" if failure == "wrong_parent" else "71",
        issue_number_text="2" if failure == "wrong_number" else "1",
        cross_identities=[
            ExternalIdentityRef(IdentityNamespace.COMICVINE, MetadataEntityKind.ISSUE, "123")
        ]
        if failure == "issue_crosswalk"
        else [],
    )
    if failure in {"both_agree", "both_issue_conflict"}:
        member.cross_identities = [
            ExternalIdentityRef(
                IdentityNamespace.GCD,
                MetadataEntityKind.ISSUE,
                "10" if failure == "both_issue_conflict" else "15",
            )
        ]
    series_read = AsyncMock(return_value=MetadataFetch(status=SourceStatus.OK, data=profile))
    issues_read = AsyncMock(
        return_value=MetadataFetch(
            status=SourceStatus(failure)
            if failure in {"timeout", "rate_limited"}
            else SourceStatus.OK,
            data=None
            if failure in {"timeout", "rate_limited"}
            else MetadataPage(
                results=[member],
                total=2 if failure == "multi" else 1,
                next_page=2 if failure == "next_page" else None,
                truncated=failure == "partial",
            ),
        )
    )
    monkeypatch.setattr(MetronSource, "series", series_read)
    monkeypatch.setattr(MetronSource, "issues", issues_read)
    response = _generic_response()
    response.artifacts[0].coverage = DirectArtifactCoverage(description=title)
    response.quota = DirectQuotaStatus(remaining=22, limit=25, window_seconds=64_800)
    file = review_file(response.artifacts)
    assert file is not None

    async def assess():
        return await assess_one_shot(session, attempt, 327, file, offer_link=True)

    result = await assess()
    if failure not in {None, "both_agree"}:
        assert result is None
        if failure in {"no_credentials", "stale"}:
            series_read.assert_not_awaited()
    else:
        assert result and result.source == src and result.provider_series_id == "71"
        review_token = result.token
        member.external_id = "89"
        changed = await assess()
        assert changed and not changed.accepts(review_token)
        assert not attempt.artifact_attempts
        member.external_id = "88"
        planned = await plan_direct_acquisition(
            session,
            acquisition_id=1,
            one_shot=(327, review_token),
            provider_client_factory=lambda **_: _ResolveClient(response),
            provider_secret_loader=lambda _: _provider_material(),
            now=lambda: NOW,
        )
        assert planned.plan.complete
        proof = attempt.plan_snapshot["one_shot_review"]
        assert proof["source"] == "metron_api" and proof["series_external_id"] == "71"
        assert "gcd_series_id" not in proof


@pytest.mark.asyncio
async def test_collected_edition_requires_verified_file_match_and_explicit_review(
    session, tmp_path
):
    import sqlite3
    from contextlib import closing

    from pullbox.models.config import SystemConfig
    from pullbox.models.metadata_identity import SeriesExternalIdentity
    from pullbox.models.metadata_source import MetadataSourceConfig
    from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
    from pullbox.providers.metadata.gcd_local_database import validate_candidate
    from pullbox.services.direct_one_shot_review import SeriesLinkOffer, review_file
    from pullbox.services.gcd_local_activation import ACTIVE_KEY
    from pullbox.services.intervention_service import InterventionService
    from tests.api.test_gcd_local import gcd_dump

    label = "Captain America - The Death of Captain America - The Complete Collection"
    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
            ALTER TABLE gcd_series ADD COLUMN is_singleton INTEGER;
            ALTER TABLE gcd_series ADD COLUMN publishing_format TEXT;
            ALTER TABLE gcd_series ADD COLUMN binding TEXT;
            ALTER TABLE gcd_issue ADD COLUMN valid_isbn TEXT;
            ALTER TABLE gcd_issue ADD COLUMN volume TEXT;
            UPDATE gcd_series SET is_singleton=1, publishing_format='collected edition',
              binding='trade paperback', year_began=2013 WHERE id=3001;
            UPDATE gcd_issue SET number='[nn]', variant_of_id=NULL, key_date='2013-02-06',
               valid_isbn='9780785183792' WHERE id=15;
        """)
        db.execute("UPDATE gcd_series SET name=? WHERE id=3001", (label.replace(" - ", ": ", 1),))
    snap = await validate_candidate(str(path))
    session.add_all(
        [
            SystemConfig(key=ACTIVE_KEY, value=snap.model_dump_json()),
            MetadataSourceConfig(
                source="gcd_local", enabled=True, priority=1, settings={"database_path": snap.path}
            ),
        ]
    )
    series = await session.get(Series, 1)
    series.title, series.year_start = "The Death of Captain America Complete Collection", 2013
    issue = await session.get(Issue, 1)
    issue.issue_type = IssueType.TPB
    issue.status = IssueStatus.SKIPPED
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    provider = await session.get(DirectProviderConfig, 1)
    attempt.provider_identity = provider.provider_id = "pullbox.getcomics"
    attempt.requested_coverage = {"issue_numbers": ["1"], "issue_type": "tpb", "volume": "1"}
    snapshot = {
        "display_title": f"{label} (2013)",
        "raw_title": f"{label} (2013)",
        "parsed": {"series_title": label, "year": 2013, "issue_numbers": []},
        "semantic_decision": {"is_match": True, "series_similarity": 0.90},
    }
    attempt.candidate_snapshot = snapshot
    pm = PendingMatch(
        id=323,
        issue_id=1,
        release_title=snapshot["display_title"],
        confidence="low",
        download_url="pullbox-direct://attempt/1",
        match_details={"source_kind": "direct", "direct_attempt_id": 1},
    )
    session.add(pm)
    await session.commit()
    response = _generic_response()
    artifact = response.artifacts[0]
    artifact.coverage = DirectArtifactCoverage(description=label)
    kwargs = dict(
        acquisition_id=1,
        provider_client_factory=lambda **_: _ResolveClient(response),
        provider_secret_loader=lambda _: _provider_material(),
        now=lambda: NOW,
    )
    with pytest.raises(DirectAcquisitionPlanningError, match="No download was started") as blocked:
        await plan_direct_acquisition(session, **kwargs)
    svc = InterventionService()
    offer = await svc.one_shot_offer(session, pm, blocked.value.review_artifact)
    assert isinstance(offer, SeriesLinkOffer) and offer.label == "Link GCD series"
    link = SeriesExternalIdentity(
        series_id=1,
        identity_namespace="gcd",
        external_id="3001",
        verification_state="verified",
        evidence_kind="user_selection",
    )
    session.add(link)
    await session.flush()

    async def recheck():
        return await svc.one_shot_offer(session, pm, None, resume_token=offer.token)

    review = await recheck()
    assert review and review.publication_kind == "collected edition"
    assert review.isbn == "9780785183792"
    assert pm.status == PendingMatchStatus.PENDING and not attempt.artifact_attempts
    link.external_id = "2999"
    assert await recheck() is None
    link.external_id = "3001"
    attempt.candidate_snapshot = {**snapshot, "raw_title": f"{label} (2014)"}
    assert await recheck() is None
    other = label.replace("Complete Collection", "Omnibus")
    attempt.candidate_snapshot = {
        **snapshot,
        "parsed": {**snapshot["parsed"], "series_title": other},
        "raw_title": f"{other} (2013)",
        "display_title": f"{other} (2013)",
    }
    artifact.coverage.description = other
    assert await svc.one_shot_offer(session, pm, review_file(response.artifacts)) is None
    attempt.candidate_snapshot = snapshot
    artifact.coverage.description = label.replace("Complete Collection", "Omnibus")
    with pytest.raises(DirectAcquisitionPlanningError) as changed:
        await plan_direct_acquisition(session, **kwargs, one_shot=(pm.id, review.token))
    assert changed.value.code == "one_shot_review_changed"
    artifact.coverage.description = label
    link.verification_state = "stale"
    assert await svc.one_shot_offer(session, pm, review_file(response.artifacts)) is None
    link.verification_state = "verified"
    planned = await plan_direct_acquisition(session, **kwargs, one_shot=(pm.id, review.token))
    assert planned.plan.complete and len(attempt.artifact_attempts) == 1
    assert attempt.plan_snapshot["collected_edition_review"]["issue_external_id"] == "15"
    assert not attempt.plan_snapshot.get("safety_review")
    artifact.size_bytes = 999
    with pytest.raises(DirectAcquisitionPlanningError, match="reviewed collected edition"):
        await resolve_planned_artifact_source(
            session, **kwargs, artifact_id=planned.selected_artifact.id
        )


@pytest.mark.parametrize(
    "mode", ["api_only", "local_miss", "local_conflict", "local_hit", "metron"]
)
async def test_collected_edition_provider_confirmation(session, tmp_path, monkeypatch, mode):
    import sqlite3
    from contextlib import closing

    from pullbox.config import get_settings
    from pullbox.core.encryption import encrypt_secret
    from pullbox.models.config import SystemConfig
    from pullbox.models.metadata_identity import SeriesExternalIdentity
    from pullbox.models.metadata_source import MetadataSourceConfig
    from pullbox.providers.metadata.gcd_api_v2 import GcdApiV2Source
    from pullbox.providers.metadata.gcd_local_database import validate_candidate
    from pullbox.providers.metadata.metron import MetronSource, _Response
    from pullbox.schemas.metadata_sources import SourceStatus
    from pullbox.services.direct_one_shot_review import (
        SeriesLinkOffer,
        assess_one_shot,
        review_file,
    )
    from pullbox.services.gcd_local_activation import ACTIVE_KEY
    from tests.api.test_gcd_local import gcd_dump

    title = "Captain America: The Death of Captain America - The Complete Collection"
    source = "metron_api" if mode == "metron" else "gcd_api_v2"
    namespace = "metron" if mode == "metron" else "gcd"
    settings = get_settings().model_copy(update={"metadata_gcd_api_v2_enabled": True})
    monkeypatch.setattr("pullbox.config.get_settings", lambda: settings)
    session.add(
        MetadataSourceConfig(
            source=source, enabled=True, priority=1, credential_secret=encrypt_secret("fixture")
        )
    )
    if namespace == "gcd":
        session.add(
            SystemConfig(key="gcd_www_comics_org_api_token", value=encrypt_secret("fixture"))
        )
    if mode.startswith("local_"):
        path = gcd_dump(tmp_path / "edition.db")
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""
                ALTER TABLE gcd_series ADD COLUMN is_singleton INTEGER;
                ALTER TABLE gcd_series ADD COLUMN publishing_format TEXT;
                ALTER TABLE gcd_series ADD COLUMN binding TEXT;
                ALTER TABLE gcd_issue ADD COLUMN valid_isbn TEXT;
                ALTER TABLE gcd_issue ADD COLUMN volume TEXT;
                UPDATE gcd_issue SET variant_of_id=NULL, number='[nn]', key_date='2013-02-06'
                    WHERE id=15;
            """)
            db.execute(
                "UPDATE gcd_series SET is_singleton=1, publishing_format=?, "
                "binding=?, name=?, year_began=2013 WHERE id=3001",
                (
                    "collected edition",
                    "hardcover"
                    if mode == "local_conflict"
                    else ("" if mode == "local_miss" else "trade paperback"),
                    title,
                ),
            )
        snap = await validate_candidate(str(path))
        session.add_all(
            [
                SystemConfig(key=ACTIVE_KEY, value=snap.model_dump_json()),
                MetadataSourceConfig(
                    source="gcd_local",
                    enabled=True,
                    priority=4,
                    settings={"database_path": snap.path},
                ),
            ]
        )
    calls = []
    series_wire = dict(
        id=3001,
        name=title,
        year_began=2013,
        year_ended=2013,
        issue_count=1,
        active_issue_ids=[15],
        publishing_format="collected edition",
        binding="trade paperback",
        series_type={"id": 10, "name": "Trade Paperback"},
        volume=1,
        status="Completed",
    )
    member = dict(
        id=15,
        number="1",
        series={"id": 3001},
        key_date="2013-02-06",
        cover_date="2013-02-06",
        variant_of=None,
        variant_name="",
        volume="1",
        variants=[],
        isbn="9780785183792",
    )

    async def gcd_get(self, path, *args, **kwargs):
        calls.append(path)
        return SourceStatus.OK, {"series/3001/": series_wire, "issues/15/": member}[path]

    async def metron_get(self, path, *args, **kwargs):
        calls.append(path)
        return _Response(
            SourceStatus.OK,
            {
                "series/3001/": series_wire,
                "issue/15/": member,
                "series/3001/issue_list/": {"count": 1, "results": [member], "next": None},
            }[path],
        )

    monkeypatch.setattr(GcdApiV2Source, "_get", gcd_get)
    monkeypatch.setattr(MetronSource, "_get", metron_get)
    series = await session.get(Series, 1)
    series.year_start = 2013
    issue = await session.get(Issue, 1)
    issue.issue_type = IssueType.TPB
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    provider = await session.get(DirectProviderConfig, 1)
    attempt.provider_identity = provider.provider_id = "pullbox.getcomics"
    attempt.requested_coverage = {"issue_numbers": ["1"], "volume": "1", "issue_type": "tpb"}
    attempt.state = DirectAcquisitionState.INTERVENTION
    attempt.failure_code = "artifact_coverage_unverified"
    attempt.candidate_snapshot = {
        "display_title": f"{title} (2013)",
        "parsed": {"series_title": title, "year": 2013, "issue_numbers": []},
    }
    response = _generic_response()
    response.artifacts[0].coverage = DirectArtifactCoverage(description=title)
    file = review_file(response.artifacts)

    async def assess():
        return await assess_one_shot(session, attempt, 323, file, offer_link=True)

    await session.flush()
    offer = await assess()
    assert isinstance(offer, SeriesLinkOffer)
    assert offer.label == ("Link Metron series" if namespace == "metron" else "Link GCD series")
    session.add(
        SeriesExternalIdentity(
            series_id=1,
            identity_namespace=namespace,
            external_id="3001",
            verification_state="verified",
            evidence_kind="user_selection",
        )
    )
    await session.flush()
    review = await assess()
    if mode == "local_conflict":
        assert review is None and not calls
        return
    assert review and review.publication_kind == "collected edition"
    assert review.source == ("gcd_local" if mode == "local_hit" else source)
    assert review.issue_external_id == "15"
    assert not attempt.artifact_attempts
    if mode == "local_hit":
        assert not calls
        # Two verified links do not let us choose whichever catalog agrees.
        session.add_all(
            [
                MetadataSourceConfig(
                    source="metron_api",
                    enabled=True,
                    priority=2,
                    credential_secret=encrypt_secret("fixture"),
                ),
                SeriesExternalIdentity(
                    series_id=1,
                    identity_namespace="metron",
                    external_id="3001",
                    verification_state="verified",
                    evidence_kind="user_selection",
                ),
            ]
        )
        await session.flush()
        member["gcd_id"] = 16
        assert await assess() is None
        member["gcd_id"] = 15
        series_wire["series_type"] = {"id": 8, "name": "Hardcover"}
        assert await assess() is None
        series_wire["series_type"] = {"id": 10, "name": "Trade Paperback"}
        both = await assess()
        assert both and not both.accepts(review.token)
        review = both
    else:
        assert review.isbn == "9780785183792"
        member.update(variants=[{"id": 2}], variant_of=16)
        assert await assess() is None
        member.update(variants=[], variant_of=None)
        series_wire["name"] = "Another edition"
        assert await assess() is None
        series_wire["name"] = title
        if source == "gcd_api_v2":
            series_wire["active_issue_ids"] = [15, 16]
            assert await assess() is None
            series_wire["active_issue_ids"] = [15]
            hidden = settings.model_copy(update={"metadata_gcd_api_v2_enabled": False})
            with monkeypatch.context() as patch:
                patch.setattr("pullbox.config.get_settings", lambda: hidden)
                before = len(calls)
                assert await assess() is None and len(calls) == before
        else:
            del member["variants"]
            assert await assess() is None  # missing is not the same as zero
            member["variants"] = []
    planned = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        one_shot=(323, review.token),
        provider_client_factory=lambda **_: _ResolveClient(response),
        provider_secret_loader=lambda _: _provider_material(),
        now=lambda: NOW,
    )
    assert (
        planned.plan.complete
        and attempt.plan_snapshot["collected_edition_review"]["source"] == review.source
    )
    assert not attempt.plan_snapshot.get("safety_review")


@pytest.mark.asyncio
async def test_verified_one_shot_needs_fresh_explicit_confirmation(session, tmp_path):
    import sqlite3
    from contextlib import closing
    from functools import partial
    from unittest.mock import AsyncMock

    from pullbox.core.encryption import encrypt_secret
    from pullbox.core.metadata_identity import MetadataSource
    from pullbox.core.metadata_identity_state import IdentityVerificationState
    from pullbox.models.config import SystemConfig
    from pullbox.models.metadata_identity import SeriesExternalIdentity
    from pullbox.models.metadata_source import MetadataSourceConfig
    from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
    from pullbox.models.user import User
    from pullbox.providers.metadata.gcd_local_database import validate_candidate
    from pullbox.schemas.metadata_sources import SeriesPreviewQuery
    from pullbox.schemas.series_metadata_links import SeriesLinkConfirm
    from pullbox.services.direct_one_shot_review import (
        OneShotReview,
        SeriesLinkOffer,
        preview_one_shot,
    )
    from pullbox.services.gcd_local_activation import ACTIVE_KEY
    from pullbox.services.intervention_service import InterventionService
    from pullbox.services.series_metadata_links import confirm_series_link, preview_series_link
    from tests.api.test_gcd_local import gcd_dump

    path = gcd_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
          ALTER TABLE gcd_series ADD COLUMN is_singleton INTEGER;
          ALTER TABLE gcd_series ADD COLUMN publishing_format TEXT;
          UPDATE gcd_series SET name='Civil War: Opening Shot', year_began=2006, is_singleton=1,
            publishing_format='one-shot; giveaway'
            WHERE id=3001;
          UPDATE gcd_issue SET number='[nn]' WHERE id=15;
        """)
    snap = await validate_candidate(str(path))
    session.add(SystemConfig(key=ACTIVE_KEY, value=snap.model_dump_json()))
    config = MetadataSourceConfig(
        source="gcd_local", enabled=True, priority=1, settings={"database_path": snap.path}
    )
    session.add_all([config, User(id=1, username="fixture", password_hash="unused")])
    title = "Civil War: Opening Shot Sketchbook"
    series = await session.get(Series, 1)
    series.title, series.year_start = title, 2006
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    attempt.provider_identity = "pullbox.getcomics"
    provider = await session.get(DirectProviderConfig, 1)
    provider.provider_id = "pullbox.getcomics"
    attempt.candidate_snapshot = {
        "display_title": "Civil War \u2013 Opening Shot Sketchbook (2006)",
        "parsed": {"series_title": title, "year": 2006, "issue_numbers": []},
    }
    response = _generic_response()
    artifact = response.artifacts[0]
    artifact.coverage = DirectArtifactCoverage(description=title)
    adapters = dict(
        provider_client_factory=lambda **_: _ResolveClient(response),
        provider_secret_loader=lambda _: _provider_material(),
        now=lambda: NOW,
    )
    kwargs = dict(acquisition_id=1, **adapters)
    runner = SimpleNamespace(dispatch=AsyncMock(return_value=True))
    svc = InterventionService(
        direct_planner=partial(plan_direct_acquisition, **adapters),
        direct_runner_getter=lambda: runner,
    )
    pm = PendingMatch(
        id=327,
        issue_id=1,
        release_title=title,
        confidence="high",
        download_url="pullbox-direct://attempt/1",
        match_details={"source_kind": "direct", "direct_attempt_id": 1},
    )
    session.add(pm)
    await session.flush()
    with pytest.raises(DirectAcquisitionPlanningError, match="No download was started") as blocked:
        await svc.approve_match(session, pm.id)
    assert blocked.value.review_artifact is not None
    assert await preview_one_shot(session, attempt, 327, blocked.value.review_artifact) is None
    offer = await svc.one_shot_offer(session, pm, blocked.value.review_artifact)
    assert isinstance(offer, SeriesLinkOffer) and offer.series_id == series.id
    assert offer.sources == (MetadataSource.GCD_LOCAL,)

    metron = MetadataSourceConfig(
        source="metron_api", enabled=True, priority=2, credential_secret=encrypt_secret("fixture")
    )
    session.add(metron)
    await session.flush()
    both = await svc.one_shot_offer(session, pm, blocked.value.review_artifact)
    assert isinstance(both, SeriesLinkOffer) and set(both.sources) == {
        MetadataSource.GCD_LOCAL,
        MetadataSource.METRON_API,
    }
    config.enabled = False
    only = await svc.one_shot_offer(session, pm, blocked.value.review_artifact)
    assert isinstance(only, SeriesLinkOffer) and only.sources == (MetadataSource.METRON_API,)
    config.enabled, metron.enabled = True, False
    assert await svc.one_shot_offer(session, pm, None, resume_token="invalid") is None
    attempt.progress_revision += 1
    assert await svc.one_shot_offer(session, pm, None, resume_token=offer.token) is None
    attempt.progress_revision -= 1
    series.year_start = 2005
    assert await svc.one_shot_offer(session, pm, blocked.value.review_artifact) is None
    series.year_start = 2006
    config.enabled = False
    assert await svc.one_shot_offer(session, pm, blocked.value.review_artifact) is None
    config.enabled = True
    pm.status = PendingMatchStatus.REJECTED
    assert await svc.one_shot_offer(session, pm, None, resume_token=offer.token) is None
    pm.status = PendingMatchStatus.PENDING
    await session.commit()
    preview = await preview_series_link(
        session,
        1,
        SeriesPreviewQuery(source=MetadataSource.GCD_LOCAL, external_id="3001"),
        gcd_api_enabled=False,
    )
    assert preview.candidate.title == "Civil War: Opening Shot"
    await confirm_series_link(
        session,
        1,
        SeriesLinkConfirm(
            event_id=preview.review.event_id,
            fingerprint=preview.review.fingerprint,
            review_revision=preview.review.review_revision,
            source_revision=preview.source_revision,
        ),
        user_id=1,
        gcd_api_enabled=False,
    )
    await session.commit()
    await session.refresh(pm)
    await session.refresh(attempt)
    await session.refresh(attempt, ["artifact_attempts"])
    link = await session.scalar(
        select(SeriesExternalIdentity).where(
            SeriesExternalIdentity.series_id == 1,
            SeriesExternalIdentity.identity_namespace == "gcd",
        )
    )
    assert link and link.verification_state == IdentityVerificationState.VERIFIED
    link.external_id = "999999"
    assert await svc.one_shot_offer(session, pm, None, resume_token=offer.token) is None
    link.external_id = "3001"
    original = attempt.candidate_snapshot
    for patch in [
        {"year": None},
        {"year": 2005},
        {"series_title": "Civil War"},
        {"issue_numbers": ["2"]},
    ]:
        attempt.candidate_snapshot = {**original, "parsed": {**original["parsed"], **patch}}
        assert await preview_one_shot(session, attempt, 327, blocked.value.review_artifact) is None
    attempt.candidate_snapshot = original
    link.verification_state = IdentityVerificationState.STALE
    await session.flush()
    assert await svc.one_shot_offer(session, pm, None, resume_token=offer.token) is None
    assert await preview_one_shot(session, attempt, 327, blocked.value.review_artifact) is None
    link.verification_state = IdentityVerificationState.VERIFIED
    await session.flush()
    review = await preview_one_shot(session, attempt, 327, blocked.value.review_artifact)
    assert review and review.year == 2006
    resumed = await svc.one_shot_offer(session, pm, None, resume_token=offer.token)
    assert isinstance(resumed, OneShotReview) and resumed.evidence == review.evidence
    assert pm.status == PendingMatchStatus.PENDING and not attempt.artifact_attempts
    runner.dispatch.assert_not_awaited()
    response.artifacts.append(artifact.model_copy(update={"artifact_id": "different-file"}))
    with pytest.raises(DirectAcquisitionPlanningError) as ambiguous:
        await plan_direct_acquisition(session, **kwargs, one_shot=(327, review.token))
    assert ambiguous.value.code == "one_shot_review_changed"
    response.artifacts.pop()
    for pending_id, token in [(326, review.token), (327, "not-a-review-token")]:
        with pytest.raises(DirectAcquisitionPlanningError) as invalid:
            await plan_direct_acquisition(session, **kwargs, one_shot=(pending_id, token))
        assert invalid.value.code == "one_shot_review_changed"
    artifact.size_bytes = 999
    with pytest.raises(DirectAcquisitionPlanningError) as changed:
        await plan_direct_acquisition(session, **kwargs, one_shot=(327, review.token))
    assert changed.value.code == "one_shot_review_changed"
    assert not attempt.artifact_attempts
    artifact.size_bytes = 100
    runner.dispatch.assert_not_awaited()
    await svc.confirm_one_shot(session, pm, review.token)
    assert pm.status == PendingMatchStatus.APPROVED
    (selected,) = attempt.artifact_attempts
    assert selected.state is DirectArtifactState.PLANNED
    assert "one_shot_review" in attempt.plan_snapshot
    assert not attempt.plan_snapshot.get("safety_review")
    with pytest.raises(DirectAcquisitionPlanningError):
        await svc.confirm_one_shot(session, pm, review.token)
    runner.dispatch.assert_awaited_once()
    artifact.coverage.issue_numbers = ["2"]
    with pytest.raises(DirectAcquisitionPlanningError, match="reviewed one-shot file changed"):
        await resolve_planned_artifact_source(session, **kwargs, artifact_id=selected.id)


@pytest.mark.asyncio
async def test_planning_accepts_one_exact_title_only_nonstandard_artifact(
    session: AsyncSession,
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    attempt.requested_coverage = {
        "issue_numbers": ["1"],
        "issue_type": "deluxe",
        "volume": "1",
    }
    attempt.candidate_snapshot = {
        "display_title": "Planner Series Deluxe Edition (2026)",
        "semantic_decision": {
            "is_match": False,
            "confidence": "low",
            "series_similarity": 1.0,
            "match_type": "title_only",
        },
    }
    response = _response()
    response.artifacts[0].coverage = DirectArtifactCoverage()
    await session.flush()

    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(response),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert result.plan.complete is True
    assert result.attempt.plan_snapshot["coverage"]["title_only_override"] is True


@pytest.mark.asyncio
async def test_planning_accepts_exact_title_only_collection_quality_alternatives(
    session: AsyncSession,
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    attempt.requested_coverage = {
        "issue_numbers": ["1"],
        "issue_type": "tpb",
        "volume": "1",
    }
    attempt.candidate_snapshot = {
        "display_title": "Black Science Compendium (TPB) (2023)",
        "parsed": {"series_title": "Black Science Compendium"},
        "semantic_decision": {
            "is_match": True,
            "confidence": "low",
            "series_similarity": 1.0,
            "match_type": "exact",
        },
    }
    response = _response()
    response.artifacts[0].coverage = DirectArtifactCoverage(description="Black Science Compendium")
    response.artifacts.append(
        DirectArtifact(
            artifact_id="provider-artifact-sd",
            coverage=DirectArtifactCoverage(description="Black Science Compendium"),
            route=DirectArtifactRoute.DIRECT_ARTIFACT,
            format="cbz",
            size_bytes=651 * 1024 * 1024,
            mirrors=[
                DirectMirror(
                    mirror_id="provider-artifact-sd-mirror",
                    host_kind="pixeldrain",
                    share_url="https://pixeldrain.com/u/sd",
                )
            ],
        )
    )
    await session.flush()

    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(response),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert result.plan.complete is True
    assert len(result.plan.selected) == 1
    assert result.attempt.plan_snapshot["coverage"]["title_only_override"] is True
    routes = result.attempt.plan_snapshot["artifacts"]
    assert len({route["content_identity"] for route in routes}) == 2
    assert len({route["fallback_identity"] for route in routes}) == 1


@pytest.mark.asyncio
async def test_planning_rejects_title_only_alternatives_with_mixed_collection_titles(
    session: AsyncSession,
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    attempt.requested_coverage = {
        "issue_numbers": ["1"],
        "issue_type": "tpb",
        "volume": "1",
    }
    attempt.candidate_snapshot = {
        "parsed": {"series_title": "Black Science Compendium"},
        "semantic_decision": {
            "is_match": True,
            "series_similarity": 1.0,
        },
    }
    response = _response()
    response.artifacts[0].coverage = DirectArtifactCoverage(description="Black Science Compendium")
    response.artifacts.append(
        DirectArtifact(
            artifact_id="provider-artifact-unrelated",
            coverage=DirectArtifactCoverage(description="Another Collection"),
            route=DirectArtifactRoute.DIRECT_ARTIFACT,
            format="cbz",
            mirrors=[
                DirectMirror(
                    mirror_id="provider-artifact-unrelated-mirror",
                    host_kind="pixeldrain",
                    share_url="https://pixeldrain.com/u/unrelated",
                )
            ],
        )
    )
    await session.flush()

    with pytest.raises(DirectAcquisitionPlanningError) as error:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: _ResolveClient(response),
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )

    assert error.value.code == "artifact_coverage_unverified"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("issue_type", "series_similarity", "artifact_count"),
    [
        ("issue", 1.0, 1),
        ("deluxe", 0.89, 1),
        ("deluxe", 1.0, 2),
    ],
)
async def test_planning_rejects_unsafe_title_only_coverage(
    session: AsyncSession,
    issue_type: str,
    series_similarity: float,
    artifact_count: int,
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    attempt.requested_coverage = {
        "issue_numbers": ["1"],
        "issue_type": issue_type,
        "volume": "1",
    }
    attempt.candidate_snapshot = {
        "display_title": "Planner Series Deluxe Edition (2026)",
        "semantic_decision": {
            "is_match": False,
            "confidence": "low",
            "series_similarity": series_similarity,
            "match_type": "title_only",
        },
    }
    response = _response()
    response.artifacts[0].coverage = DirectArtifactCoverage()
    if artifact_count == 2:
        response.artifacts.append(
            DirectArtifact(
                artifact_id="provider-artifact-2",
                coverage=DirectArtifactCoverage(),
                route=DirectArtifactRoute.DIRECT_ARTIFACT,
                format="cbz",
                mirrors=[
                    DirectMirror(
                        mirror_id="provider-artifact-2-mirror",
                        host_kind="pixeldrain",
                        share_url="https://pixeldrain.com/u/second",
                    )
                ],
            )
        )
    await session.flush()

    with pytest.raises(DirectAcquisitionPlanningError) as error:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: _ResolveClient(response),
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )

    assert error.value.code == "artifact_coverage_unverified"


@pytest.mark.asyncio
async def test_planning_fails_closed_instead_of_truncating_multi_artifact_plan(
    session: AsyncSession,
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    attempt.requested_coverage = {"issue_numbers": ["1", "2"], "issue_type": "issue"}
    response = _response()
    response.artifacts[0].coverage = DirectArtifactCoverage(issue_numbers=["1"])
    response.artifacts.append(
        DirectArtifact(
            artifact_id="provider-artifact-2",
            coverage=DirectArtifactCoverage(issue_numbers=["2"]),
            route=DirectArtifactRoute.DIRECT_ARTIFACT,
            format="cbz",
            mirrors=[
                DirectMirror(
                    mirror_id="provider-artifact-2-mirror",
                    host_kind="pixeldrain",
                    share_url="https://pixeldrain.com/u/second",
                )
            ],
        )
    )
    await session.flush()

    with pytest.raises(DirectAcquisitionPlanningError) as error:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: _ResolveClient(response),
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )

    assert error.value.code == "multi_artifact_plan_unsupported"


@pytest.mark.asyncio
async def test_planning_ignores_retired_hosts_when_viable_mirrors_remain(
    session: AsyncSession,
) -> None:
    response = _response()
    response.artifacts[0].mirrors.extend(
        [
            DirectMirror(
                mirror_id="zippyshare-mirror",
                host_kind="generic_https",
                final_url="https://www12.zippyshare.com/v/example/file.html",
            ),
            DirectMirror(
                mirror_id="dropapk-mirror",
                host_kind="generic_https",
                final_url="https://dropapk.to/example",
            ),
        ]
    )

    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(response),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert result.selected_artifact.host_kind is DirectArtifactHostKind.PIXELDRAIN
    rendered = repr(result.attempt.plan_snapshot)
    assert "zippyshare-mirror" not in rendered
    assert "dropapk-mirror" not in rendered


@pytest.mark.asyncio
async def test_generic_only_provider_does_not_require_visible_host_setting(
    session: AsyncSession,
) -> None:
    provider = await session.get(DirectProviderConfig, 1)
    assert provider is not None
    provider.provider_id = "pullbox.annas_archive"
    provider.manifest_snapshot = {
        "protocol_version": "direct-download-provider/v1",
        "provider_id": "pullbox.annas_archive",
        "display_name": "Anna's Archive",
        "description": "A direct provider fixture.",
        "provider_version": "1.0.0",
        "supported_protocol_versions": ["direct-download-provider/v1"],
        "publisher": "Pullbox",
        "license": "GPL-3.0-or-later",
        "source_domains": ["annas-archive.gd"],
        "artifact_host_patterns": ["generic_https"],
        "capabilities": {"search": True, "resolve": True},
        "configuration_schema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    }
    generic = (
        await session.execute(
            select(DirectHostConfig).where(
                DirectHostConfig.host_kind == DirectArtifactHostKind.GENERIC_HTTPS
            )
        )
    ).scalar_one()
    generic.enabled = False
    await session.flush()

    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(_generic_response()),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert result.selected_artifact.host_kind is DirectArtifactHostKind.GENERIC_HTTPS
    assert result.plan.complete is True


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_code", ["resolver_timed_out", "provider_timed_out", "stall"])
async def test_planning_resolve_tries_ordinary_http_then_ranked_resolvers(
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    failure_code: str,
) -> None:
    from pullbox.services import direct_resolver_service

    provider = await session.get(DirectProviderConfig, 1)
    assert provider is not None
    provider.resolver_enabled = True
    options = (
        ProviderResolverOption(
            resolver_id=1,
            resolver_name="FlareSolverr",
            resolver_kind=DirectResolverKind.FLARESOLVERR,
            profile=DirectResolverProfile(
                endpoint="http://flaresolverr:8191",
                timeout_seconds=60,
                max_concurrency=1,
                declared_domains=["getcomics.org"],
            ),
        ),
        ProviderResolverOption(
            resolver_id=2,
            resolver_name="Byparr",
            resolver_kind=DirectResolverKind.BYPARR,
            profile=DirectResolverProfile(
                endpoint="http://byparr:8191",
                timeout_seconds=60,
                max_concurrency=1,
                declared_domains=["getcomics.org"],
            ),
        ),
    )

    async def profiles(*_args: object) -> tuple[ProviderResolverOption, ...]:
        return options

    monkeypatch.setattr(direct_resolver_service, "build_provider_resolver_profiles", profiles)
    client = _FallbackResolveClient(_response())
    client.failure_code = failure_code
    progress: list[str] = []
    if failure_code == "stall":
        from pullbox.services import direct_acquisition_planner_service as planner

        monkeypatch.setattr(planner, "_RESOLVE_SECONDS", 0.6)
    original_resolve = client.resolve

    async def observed_resolve(request: Any) -> DirectResolveResponse:
        if request.resolver_profile:
            attempt = await session.get(DirectAcquisitionAttempt, 1)
            assert attempt is not None
            progress.append(attempt.progress_snapshot["resolver_name"])
            if failure_code == "stall" and "flaresolverr" in request.resolver_profile.endpoint:
                client.requests.append(request)
                await asyncio.Event().wait()
        return await original_resolve(request)

    monkeypatch.setattr(client, "resolve", observed_resolve)

    try:
        async with asyncio.timeout(2):
            result = await plan_direct_acquisition(
                session,
                acquisition_id=1,
                provider_client_factory=lambda **_kwargs: client,
                provider_secret_loader=lambda _config: _provider_material(),
                now=lambda: NOW,
            )
    except TimeoutError:
        pytest.fail("The stalled resolver consumed the entire candidate-resolution budget")

    assert result.attempt.state is DirectAcquisitionState.PLANNED
    assert [
        request.resolver_profile.endpoint if request.resolver_profile else None
        for request in client.requests
    ] == [None, "http://flaresolverr:8191", "http://byparr:8191"]
    assert client.requests[1].deadline < client.requests[0].deadline
    assert client.requests[2].deadline <= client.requests[0].deadline
    assert options[0].profile.timeout_seconds == 60
    assert client.closed
    assert progress == ["FlareSolverr", "Byparr"]


@pytest.mark.asyncio
async def test_planning_skips_only_the_blocklisted_artifact_route(
    session: AsyncSession,
) -> None:
    blocked_route = direct_route_identity(
        "community.getcomics",
        "candidate-1",
        "provider-artifact-1",
        "pixel-mirror",
    )
    await BlocklistService.add_direct_artifact_entry(
        session,
        "Planner Series 001 (2026)",
        route_identity=blocked_route,
        artifact_host="PixelDrain",
        issue_id=1,
        series_id=1,
        error_message="The PixelDrain artifact is unavailable.",
    )

    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(_response()),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert result.selected_artifact.host_kind is DirectArtifactHostKind.GENERIC_HTTPS
    blocked_snapshot = next(
        route
        for route in result.attempt.plan_snapshot["artifacts"]
        if route["artifact_identity"] == blocked_route
    )
    assert blocked_snapshot["eligible"] is False
    assert blocked_snapshot["eligibility_code"] == "route_blocklisted"


@pytest.mark.asyncio
async def test_planning_accepts_only_pre_plan_semantic_review_intervention(
    session: AsyncSession,
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    attempt.state = DirectAcquisitionState.INTERVENTION
    attempt.failure_class = DirectArtifactFailureClass.USER_ACTION
    attempt.failure_code = "semantic_review_required"
    attempt.error_message = "Review this direct result before downloading."
    await session.flush()

    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(_response()),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert result.attempt.state is DirectAcquisitionState.PLANNED
    assert result.attempt.failure_class is None
    assert result.attempt.failure_code is None
    assert result.attempt.error_message is None


@pytest.mark.asyncio
async def test_planning_retries_pre_plan_intervention_after_configuration_is_fixed(
    session: AsyncSession,
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    attempt.state = DirectAcquisitionState.INTERVENTION
    attempt.failure_code = "artifact_host_auth_required"
    await session.flush()

    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(_response()),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert result.attempt.state is DirectAcquisitionState.PLANNED
    assert result.attempt.failure_code is None


@pytest.mark.asyncio
async def test_pre_plan_review_survives_temporary_provider_failure_for_retry(
    session: AsyncSession,
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    attempt.state = DirectAcquisitionState.INTERVENTION
    attempt.failure_code = "semantic_review_required"
    await session.flush()

    with pytest.raises(DirectAcquisitionPlanningError) as error:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: _FailingResolveClient(
                DirectProviderClientError(
                    "source_unavailable",
                    "Source is temporarily unavailable.",
                    retryable=True,
                )
            ),
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )

    assert error.value.code == "source_unavailable"
    assert attempt.state is DirectAcquisitionState.INTERVENTION
    assert attempt.failure_code == "source_unavailable"

    result = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(_response()),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert result.attempt.state is DirectAcquisitionState.PLANNED
    assert result.attempt.failure_code is None


@pytest.mark.asyncio
async def test_planning_normalizes_provider_error_and_persists_retry_context(
    session: AsyncSession,
) -> None:
    client = _FailingResolveClient(
        DirectProviderClientError(
            "provider_timed_out",
            "Provider timed out at https://secret.invalid/path?token=hidden",
            retryable=True,
        )
    )

    with pytest.raises(DirectAcquisitionPlanningError) as error:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: client,
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )

    assert error.value.code == "provider_timed_out"
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    assert attempt.state is DirectAcquisitionState.FAILED
    assert attempt.failure_class is DirectArtifactFailureClass.PROVIDER_UNAVAILABLE
    assert attempt.failure_code == "provider_timed_out"
    assert "secret.invalid" not in (attempt.error_message or "")


@pytest.mark.asyncio
async def test_planning_persists_provider_quota_from_successful_resolution(
    session: AsyncSession,
) -> None:
    response = _response()
    response.quota = DirectQuotaStatus(remaining=22, limit=25, window_seconds=64_800)

    await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(response),
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    provider = await session.get(DirectProviderConfig, 1)
    assert provider is not None
    quota = provider.configuration_metadata["quota_status"]
    assert quota["remaining"] == 22
    assert quota["limit"] == 25


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "expected_state"),
    [
        ("source_quota_limited", DirectProviderState.RATE_LIMITED),
        ("source_authentication_required", DirectProviderState.AUTHENTICATION_REQUIRED),
        ("source_unavailable", DirectProviderState.DEGRADED),
        ("candidate_not_found", DirectProviderState.HEALTHY),
    ],
)
async def test_source_failures_do_not_create_intervention_rows(
    session: AsyncSession,
    code: str,
    expected_state: DirectProviderState,
) -> None:
    client = _FailingResolveClient(
        DirectProviderClientError(
            code,
            "Safe provider failure.",
            retryable=code == "source_unavailable",
        )
    )

    with pytest.raises(DirectAcquisitionPlanningError) as error:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: client,
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )

    assert error.value.intervention is False
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    provider = await session.get(DirectProviderConfig, 1)
    assert attempt is not None
    assert provider is not None
    assert attempt.state is DirectAcquisitionState.FAILED
    assert provider.state is expected_state


@pytest.mark.asyncio
async def test_unavailable_candidate_error_tells_user_to_try_another_result(
    session: AsyncSession,
) -> None:
    client = _FailingResolveClient(
        DirectProviderClientError(
            "candidate_not_found",
            "Provider-specific source details must not be exposed.",
            retryable=False,
        )
    )

    with pytest.raises(DirectAcquisitionPlanningError) as error:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: client,
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )

    assert str(error.value) == (
        "The selected direct result is no longer downloadable. Try another search result."
    )


@pytest.mark.asyncio
async def test_first_quota_failure_persists_provider_retry_window(
    session: AsyncSession,
) -> None:
    client = _FailingResolveClient(
        DirectProviderClientError(
            "source_quota_limited",
            "Safe provider failure.",
            retry_after_seconds=64_800,
        )
    )

    with pytest.raises(DirectAcquisitionPlanningError):
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: client,
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )

    provider = await session.get(DirectProviderConfig, 1)
    assert provider is not None
    quota = provider.configuration_metadata["quota_status"]
    assert quota["remaining"] == 0
    assert quota["reset_at"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mutation", "expected_code"),
    [
        ("provider_disabled", "provider_disabled"),
        ("candidate_disabled", "candidate_not_resolvable"),
        ("candidate_expired", "candidate_expired"),
    ],
)
async def test_planning_revalidates_provider_and_candidate_discovery_state(
    session: AsyncSession,
    mutation: str,
    expected_code: str,
) -> None:
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    provider = await session.get(DirectProviderConfig, 1)
    assert attempt is not None
    assert provider is not None
    if mutation == "provider_disabled":
        provider.enabled = False
    elif mutation == "candidate_disabled":
        attempt.candidate_snapshot = {"can_resolve": False}
    else:
        attempt.candidate_snapshot = {
            "can_resolve": True,
            "expires_at": (NOW - timedelta(seconds=1)).isoformat(),
        }
    client = _ResolveClient(_response())
    await session.flush()

    with pytest.raises(DirectAcquisitionPlanningError) as error:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: client,
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )

    assert error.value.code == expected_code
    assert client.requests == []


@pytest.mark.asyncio
async def test_planning_is_deterministic_and_manual_pin_cannot_select_ineligible_route(
    session: AsyncSession,
) -> None:
    first = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: _ResolveClient(_response(reverse=True)),
        provider_secret_loader=lambda _config: _provider_material(),
        pinned_route_identity=direct_route_identity(
            "community.getcomics",
            "candidate-1",
            "provider-artifact-1",
            "terabox-mirror",
        ),
        now=lambda: NOW,
    )

    assert first.selected_artifact.host_kind is DirectArtifactHostKind.PIXELDRAIN
    assert first.plan.explanation_code == "pinned_route_ineligible"
    assert first.plan.pinned_route_applied is False


@pytest.mark.asyncio
async def test_planning_fails_closed_when_provider_host_claim_disagrees_with_url(
    session: AsyncSession,
) -> None:
    response = _response()
    response.artifacts[0].mirrors[0] = DirectMirror(
        mirror_id="mismatch",
        host_kind="pixeldrain",
        share_url="https://mega.nz/file/example#secret",
    )

    with pytest.raises(DirectAcquisitionPlanningError, match="host identity") as error:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: _ResolveClient(response),
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )

    assert error.value.code == "provider_host_kind_mismatch"
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    assert "mega.nz" not in repr(attempt.progress_snapshot)


@pytest.mark.asyncio
async def test_planning_classifies_unsafe_provider_headers_without_a_raw_error(
    session: AsyncSession,
) -> None:
    response = _response()
    response.artifacts[0].mirrors[1] = DirectMirror(
        mirror_id="unsafe-header-mirror",
        host_kind="pixeldrain",
        share_url="https://pixeldrain.com/u/abc123",
        source_headers={"Authorization": "Bearer provider-secret"},
    )

    with pytest.raises(DirectAcquisitionPlanningError) as error:
        await plan_direct_acquisition(
            session,
            acquisition_id=1,
            provider_client_factory=lambda **_kwargs: _ResolveClient(response),
            provider_secret_loader=lambda _config: _provider_material(),
            now=lambda: NOW,
        )

    assert error.value.code == "unsafe_provider_header"
    attempt = await session.get(DirectAcquisitionAttempt, 1)
    assert attempt is not None
    assert attempt.failure_class is DirectArtifactFailureClass.CANDIDATE_INVALID
    assert "provider-secret" not in repr(attempt.progress_snapshot)


@pytest.mark.asyncio
async def test_source_reresolution_uses_only_stable_snapshot_ids(
    session: AsyncSession,
) -> None:
    client = _ResolveClient(_response())
    planned = await plan_direct_acquisition(
        session,
        acquisition_id=1,
        provider_client_factory=lambda **_kwargs: client,
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    refreshed = _ResolveClient(_response())
    request = await resolve_planned_artifact_source(
        session,
        acquisition_id=1,
        artifact_id=planned.selected_artifact.id,
        provider_client_factory=lambda **_kwargs: refreshed,
        provider_secret_loader=lambda _config: _provider_material(),
        now=lambda: NOW,
    )

    assert request.host_kind is DirectArtifactHostKind.PIXELDRAIN
    assert request.share_url == "https://pixeldrain.com/u/abc123"
    assert request.final_url is None
    assert request.checksum == "md5:11111111111111111111111111111111"
    assert "signed.cbz" not in repr(request)
    assert refreshed.closed is True


def _provider_material() -> Any:
    class _Material:
        bearer_token = "x" * 32
        configuration: ClassVar[dict[str, str]] = {}

        def __repr__(self) -> str:
            return "_Material(<redacted>)"

    return _Material()
