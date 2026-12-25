"""Direct-provider fan-out through Pullbox's unchanged semantic matcher."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar
from unittest.mock import MagicMock, patch
from uuid import UUID

import httpx
import pytest

from pullbox.core.acquisition import AcquisitionProtocol
from pullbox.core.encryption import _get_fernet
from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectProviderConfig,
    DirectProviderState,
    DirectProviderTrustLevel,
    DirectResolverKind,
)
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import MatchConfidence
from pullbox.models.series import Series, SeriesStatus, SeriesType
from pullbox.providers.direct.client import DirectProviderClient, DirectProviderClientError
from pullbox.providers.direct.contract import (
    DIRECT_PROVIDER_PROTOCOL_V1,
    DirectCandidate,
    DirectParsedCandidate,
    DirectResolverProfile,
    DirectSearchRequest,
    DirectSearchResponse,
)
from pullbox.services.direct_configuration_service import (
    update_provider_configuration_secrets,
    write_provider_bearer_token,
)
from pullbox.services.direct_resolver_service import (
    ProviderResolverOption,
    ResolverAttemptProgress,
)
from pullbox.services.direct_search_coordinator import (
    DirectSearchProvider,
    _default_client_factory,
    load_direct_search_providers,
    persist_direct_search_discoveries,
    search_direct_issue_target,
)
from pullbox.services.search_targets import IssueSearchTarget

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


def _target() -> IssueSearchTarget:
    return IssueSearchTarget(
        issue_id=17,
        series_id=7,
        series_title="Absolute Superman",
        issue_number=9,
        issue_type=IssueType.ISSUE,
        series_year=2025,
        alternate_names=["Absolute Superman (2025)"],
    )


def _large_issue_target() -> IssueSearchTarget:
    return replace(_target(), issue_number=1_000_000.0)


def _sonic_target() -> IssueSearchTarget:
    return replace(
        _target(),
        series_title="Sonic the Hedgehog",
        alternate_names=None,
        series_year=1993,
        release_year=1996,
        issue_number=36,
    )


def _serve_sonic(provider: DirectSearchProvider, title: str, *numbers: str) -> None:
    candidate = _candidate(provider, title).model_copy(
        update={
            "parsed": DirectParsedCandidate(
                series_title="Sonic the Hedgehog", issue_numbers=list(numbers)
            )
        }
    )
    _Client.responses = {provider.provider_identity: [candidate]}


@pytest.mark.parametrize("title", ["Sonic.The.Hedgehog.036.2021", "Sonic the Hedgehog #36 (2021)"])
async def test_direct_year_conflict_rejects_only_the_wrong_sonic_run(title: str) -> None:
    _reset()
    provider = _provider("pullbox.getcomics", 10)
    _serve_sonic(provider, title, "36")
    original = _sonic_target()
    old = await search_direct_issue_target(original, [provider], client_factory=_factory)
    assert not old.matched
    (wrong,) = old.rejected
    assert wrong.validation.rejection_code == "direct_issue_year_mismatch"
    assert all(str(y) in (wrong.validation.rejection_reason or "") for y in (2021, 1996, 1993))

    reboot = replace(original, issue_id=18, series_id=8, series_year=2018, release_year=2021)
    new = await search_direct_issue_target(reboot, [provider], client_factory=_factory)
    assert not new.rejected
    (right,) = new.matched
    assert right.candidate.provider_candidate_id == wrong.candidate.provider_candidate_id
    assert right.validation.confidence is MatchConfidence.HIGH


@pytest.mark.parametrize(
    ("title", "series_year", "release_year", "store_year", "years", "numbers"),
    [
        ("Sonic the Hedgehog #36 (1993)", 1993, 1996, None, 1, ["36"]),
        ("Sonic the Hedgehog #36 (1992)", 1993, 1996, None, 1, ["36"]),
        ("Sonic the Hedgehog #36 (1998)", 1993, 1996, None, 2, ["36"]),
        ("Sonic the Hedgehog #36 (1996)", 1993, 1997, 1996, 0, ["36"]),
        ("Sonic the Hedgehog #36", 1993, 1996, None, 1, ["36"]),
        ("Sonic the Hedgehog #36 (2021)", 1993, None, None, 1, ["36"]),
        ("Sonic the Hedgehog #36 (2021)", None, 1996, None, 1, ["36"]),
        ("Sonic the Hedgehog v1993 #36 (2021)", 1993, 1996, None, 1, ["36"]),
        ("Sonic the Hedgehog #35-37 (2021)", 1993, 1996, None, 1, ["35", "36", "37"]),
        ("Sonic the Hedgehog #36 (2021)", 1993, 1996, None, 1, ["35", "36", "37"]),
    ],
)
async def test_direct_year_gate_preserves_other_possible_matches(
    title: str,
    series_year: int | None,
    release_year: int | None,
    store_year: int | None,
    years: int,
    numbers: list[str],
) -> None:
    _reset()
    provider = _provider("pullbox.getcomics", 10)
    _serve_sonic(provider, title, *numbers)
    target = replace(
        _sonic_target(), series_year=series_year, release_year=release_year, store_year=store_year
    )
    outcome = await search_direct_issue_target(
        target,
        [provider],
        client_factory=_factory,
        validator_kwargs={"year_tolerance": years},
    )
    assert not outcome.rejected
    assert len(outcome.matched) == 1


@pytest.mark.parametrize("release_year", [2026, None])
async def test_direct_results_use_publication_evidence_or_bounded_series_window(
    release_year: int | None,
) -> None:
    _reset()
    provider = _provider("pullbox.getcomics", 10)
    target = replace(
        _target(),
        series_title="2000 AD",
        series_year=1977,
        issue_number=2487,
        release_year=release_year,
        series_continuing=True,
        alternate_names=None,
    )
    candidate = _candidate(provider, "2000AD 2487 [2026] [Digital-Empire]").model_copy(
        update={
            "parsed": DirectParsedCandidate(
                series_title="2000 AD", issue_numbers=["2487"], year=2026, format="cbz"
            )
        }
    )
    _Client.responses = {provider.provider_identity: [candidate]}
    outcome = await search_direct_issue_target(target, [provider], client_factory=_factory)
    assert not outcome.rejected
    assert len(outcome.matched) == 1
    validation = outcome.matched[0].validation
    assert validation.confidence is (
        MatchConfidence.HIGH if release_year else MatchConfidence.MEDIUM
    )
    assert validation.year_match_basis == ("publication_year" if release_year else "series_window")


def _provider(identity: str, priority: int) -> DirectSearchProvider:
    return DirectSearchProvider(
        provider_config_id=priority,
        provider_identity=identity,
        display_name=identity.rsplit(".", 1)[-1].title(),
        endpoint=f"http://{identity}:8780",
        bearer_token=f"{identity}-bearer-token-with-enough-length",
        allow_private_http=True,
        protocol_version=DIRECT_PROVIDER_PROTOCOL_V1,
        provider_priority=priority,
        provider_config={},
        source_credentials={},
        resolver_options=(),
        source_domains=(f"{identity}.example",),
    )


def _candidate(
    provider: DirectSearchProvider,
    title: str,
    *,
    content_fingerprint: str | None = None,
    provider_confidence: float = 0.95,
) -> DirectCandidate:
    return DirectCandidate(
        provider_candidate_id=f"candidate:{provider.provider_identity}",
        source_reference=f"https://{provider.provider_identity}.example/release",
        display_title=title,
        raw_title=title,
        parsed=DirectParsedCandidate(
            series_title="Absolute Superman",
            issue_numbers=["9"],
            year=2025,
            format="cbz",
        ),
        provider_confidence=provider_confidence,
        content_fingerprint=content_fingerprint,
        provenance={"fixture": True},
    )


def _contiguous_pack_candidate(provider: DirectSearchProvider) -> DirectCandidate:
    return DirectCandidate(
        provider_candidate_id=f"pack:{provider.provider_identity}",
        source_reference=f"https://{provider.provider_identity}.example/pack",
        display_title="Absolute Superman #5 \N{EN DASH} 10 (2025)",
        raw_title="Absolute Superman #5 \N{EN DASH} 10 (2025)",
        parsed=DirectParsedCandidate(
            series_title="Absolute Superman",
            issue_numbers=["5", "6", "7", "8", "9", "10"],
            year=2025,
            format="cbz",
        ),
        provider_confidence=0.95,
        provenance={"fixture": "contiguous-pack"},
    )


class _Client:
    delays: ClassVar[dict[str, float]] = {}
    responses: ClassVar[dict[str, list[DirectCandidate]]] = {}
    failures: ClassVar[set[str]] = set()
    active: ClassVar[int] = 0
    max_active: ClassVar[int] = 0
    requests: ClassVar[list[tuple[str, DirectSearchRequest]]] = []
    challenge_required: ClassVar[set[str]] = set()
    resolver_failures: ClassVar[dict[str, str]] = {}

    def __init__(self, provider_id: str) -> None:
        self.provider_id = provider_id

    async def search(self, request: DirectSearchRequest) -> DirectSearchResponse:
        type(self).active += 1
        type(self).max_active = max(type(self).max_active, type(self).active)
        type(self).requests.append((self.provider_id, request))
        try:
            await asyncio.sleep(type(self).delays.get(self.provider_id, 0))
            profile = request.resolver_profile
            if self.provider_id in type(self).challenge_required and profile is None:
                raise DirectProviderClientError(
                    "browser_challenge_required",
                    "Browser challenge required.",
                    retryable=True,
                )
            if profile is not None and profile.endpoint in type(self).resolver_failures:
                raise DirectProviderClientError(
                    type(self).resolver_failures[profile.endpoint],
                    "Resolver attempt failed.",
                    retryable=True,
                )
            if self.provider_id in type(self).failures:
                raise RuntimeError("secret upstream failure details")
            return DirectSearchResponse(
                protocol_version=DIRECT_PROVIDER_PROTOCOL_V1,
                request_id=request.request_id,
                candidates=type(self).responses[self.provider_id],
            )
        finally:
            type(self).active -= 1

    async def aclose(self) -> None:
        return None


def _factory(**kwargs: object) -> _Client:
    return _Client(str(kwargs["provider_id"]))


def _reset() -> None:
    _Client.delays = {}
    _Client.responses = {}
    _Client.failures = set()
    _Client.active = 0
    _Client.max_active = 0
    _Client.requests = []
    _Client.challenge_required = set()
    _Client.resolver_failures = {}


async def test_direct_search_preserves_large_issue_number_in_provider_intent() -> None:
    _reset()
    provider = _provider("pullbox.getcomics", 10)
    _Client.responses = {provider.provider_identity: []}

    await search_direct_issue_target(
        _large_issue_target(),
        [provider],
        client_factory=_factory,
    )

    assert _Client.requests[0][1].intent.issue_number == "1000000"


def _resolver_option(
    resolver_id: int,
    name: str,
    kind: DirectResolverKind,
    endpoint: str,
) -> ProviderResolverOption:
    return ProviderResolverOption(
        resolver_id=resolver_id,
        resolver_name=name,
        resolver_kind=kind,
        profile=DirectResolverProfile(
            endpoint=endpoint,
            timeout_seconds=60,
            max_concurrency=1,
            declared_domains=["getcomics.org"],
        ),
    )


async def test_fanout_is_concurrent_and_completion_order_does_not_change_results() -> None:
    _reset()
    first = _provider("pullbox.getcomics", 20)
    second = _provider("pullbox.annas_archive", 10)
    _Client.delays = {first.provider_identity: 0.03, second.provider_identity: 0.001}
    _Client.responses = {
        first.provider_identity: [_candidate(first, "Absolute Superman 009 (2025) (Digital)")],
        second.provider_identity: [_candidate(second, "Absolute Superman 009 (2025) (Digital)")],
    }

    outcome = await search_direct_issue_target(
        _target(),
        [first, second],
        client_factory=_factory,
        now=lambda: datetime(2026, 7, 28, tzinfo=UTC),
    )

    assert _Client.max_active == 2
    assert [item.provider.provider_identity for item in outcome.matched] == [
        "pullbox.annas_archive",
        "pullbox.getcomics",
    ]
    assert all(item.validation.confidence is MatchConfidence.HIGH for item in outcome.matched)
    assert all(item.release.protocol is AcquisitionProtocol.DIRECT for item in outcome.matched)
    assert outcome.failures == ()


async def test_binding_conflict_is_not_an_automatic_fingerprint_fallback() -> None:
    from pullbox.schemas.publication import PublicationRead

    _reset()
    preferred = _provider("pullbox.libgen", 10)
    alternate = _provider("pullbox.annas_archive", 20)
    fingerprint = "md5:0123456789abcdef0123456789abcdef"
    _Client.responses = {
        provider.provider_identity: [
            _candidate(
                provider, f"Absolute Superman {binding} 009 (2025)", content_fingerprint=fingerprint
            )
        ]
        for provider, binding in [(preferred, "TPB"), (alternate, "HC")]
    }
    target = replace(_target(), publication=PublicationRead(binding="hardcover"))
    outcome = await search_direct_issue_target(
        target, [preferred, alternate], client_factory=_factory
    )
    clean, review = outcome.matched
    assert clean.provider is alternate
    assert not clean.alternate_results
    assert not clean.validation.review_reason and review.validation.review_reason


@pytest.mark.asyncio
async def test_cross_provider_fingerprint_collapses_to_one_result_with_alternate() -> None:
    _reset()
    preferred = _provider("pullbox.libgen", 10)
    alternate = _provider("pullbox.annas_archive", 20)
    fingerprint = "md5:0123456789abcdef0123456789abcdef"
    _Client.responses = {
        preferred.provider_identity: [
            _candidate(
                preferred,
                "Absolute Superman 009 (2025) (Digital)",
                content_fingerprint=fingerprint,
            )
        ],
        alternate.provider_identity: [
            _candidate(
                alternate,
                "Absolute Superman 009 (2025) (Digital)",
                content_fingerprint=fingerprint,
            )
        ],
    }

    outcome = await search_direct_issue_target(
        _target(),
        [alternate, preferred],
        client_factory=_factory,
    )

    assert len(outcome.matched) == 1
    assert outcome.matched[0].provider is preferred
    assert [item.provider for item in outcome.matched[0].alternate_results] == [alternate]


async def test_fingerprint_primary_prefers_candidate_confidence_before_provider_priority() -> None:
    _reset()
    configured_first = _provider("pullbox.getcomics", 10)
    stronger_candidate = _provider("pullbox.libgen", 20)
    fingerprint = f"md5:{'4' * 32}"
    _Client.responses = {
        configured_first.provider_identity: [
            _candidate(
                configured_first,
                "Absolute Superman 009 (2025) (Digital)",
                content_fingerprint=fingerprint,
                provider_confidence=0.80,
            )
        ],
        stronger_candidate.provider_identity: [
            _candidate(
                stronger_candidate,
                "Absolute Superman 009 (2025) (Digital)",
                content_fingerprint=fingerprint,
                provider_confidence=0.99,
            )
        ],
    }

    outcome = await search_direct_issue_target(
        _target(),
        [configured_first, stronger_candidate],
        client_factory=_factory,
    )

    assert len(outcome.matched) == 1
    assert outcome.matched[0].provider is stronger_candidate
    assert [item.provider for item in outcome.matched[0].alternate_results] == [configured_first]


async def test_different_fingerprints_remain_distinct_results() -> None:
    _reset()
    first = _provider("pullbox.libgen", 10)
    second = _provider("pullbox.annas_archive", 20)
    _Client.responses = {
        first.provider_identity: [
            _candidate(
                first,
                "Absolute Superman 009 (2025)",
                content_fingerprint=f"md5:{'1' * 32}",
            )
        ],
        second.provider_identity: [
            _candidate(
                second,
                "Absolute Superman 009 (2025)",
                content_fingerprint=f"md5:{'2' * 32}",
            )
        ],
    }

    outcome = await search_direct_issue_target(
        _target(),
        [first, second],
        client_factory=_factory,
    )

    assert len(outcome.matched) == 2
    assert all(item.alternate_results == () for item in outcome.matched)


async def test_fingerprint_never_promotes_a_semantically_rejected_candidate() -> None:
    _reset()
    accepted_provider = _provider("pullbox.libgen", 10)
    rejected_provider = _provider("pullbox.annas_archive", 20)
    fingerprint = f"md5:{'3' * 32}"
    _Client.responses = {
        accepted_provider.provider_identity: [
            _candidate(
                accepted_provider,
                "Absolute Superman 009 (2025)",
                content_fingerprint=fingerprint,
            )
        ],
        rejected_provider.provider_identity: [
            _candidate(
                rejected_provider,
                "Completely Different Series 009 (2025)",
                content_fingerprint=fingerprint,
            )
        ],
    }

    outcome = await search_direct_issue_target(
        _target(),
        [accepted_provider, rejected_provider],
        client_factory=_factory,
    )

    assert len(outcome.matched) == 1
    assert outcome.matched[0].alternate_results == ()
    assert len(outcome.rejected) == 1
    assert outcome.rejected[0].alternate_results == ()


async def test_one_provider_failure_is_isolated_and_redacted() -> None:
    _reset()
    healthy = _provider("pullbox.getcomics", 10)
    broken = _provider("community.broken", 20)
    _Client.responses = {
        healthy.provider_identity: [_candidate(healthy, "Absolute Superman 009 (2025)")],
        broken.provider_identity: [],
    }
    _Client.failures = {broken.provider_identity}

    outcome = await search_direct_issue_target(
        _target(),
        [broken, healthy],
        client_factory=_factory,
    )

    assert len(outcome.matched) == 1
    assert outcome.matched[0].provider == healthy
    assert outcome.failures[0].provider_identity == broken.provider_identity
    assert outcome.failures[0].code == "provider_search_failed"
    assert "secret upstream" not in repr(outcome)


async def test_duplicate_provider_candidate_identity_is_returned_once() -> None:
    _reset()
    provider = _provider("pullbox.getcomics", 10)
    candidate = _candidate(provider, "Absolute Superman 009 (2025)")
    _Client.responses = {provider.provider_identity: [candidate, candidate]}

    outcome = await search_direct_issue_target(
        _target(),
        [provider],
        client_factory=_factory,
    )

    assert len(outcome.matched) == 1
    assert outcome.matched[0].candidate.provider_candidate_id == candidate.provider_candidate_id


async def test_direct_search_accepts_contiguous_pack_for_interior_issue() -> None:
    _reset()
    provider = _provider("pullbox.getcomics", 10)
    _Client.responses = {provider.provider_identity: [_contiguous_pack_candidate(provider)]}

    outcome = await search_direct_issue_target(
        _target(),
        [provider],
        client_factory=_factory,
    )

    assert len(outcome.matched) == 1
    assert outcome.rejected == ()
    assert outcome.matched[0].candidate.parsed.issue_numbers == ["5", "6", "7", "8", "9", "10"]


@pytest.mark.parametrize("failure_code", ["resolver_timed_out", "provider_timed_out"])
async def test_provider_search_tries_ordinary_http_then_ranked_resolvers(failure_code: str) -> None:
    _reset()
    provider = replace(
        _provider("pullbox.getcomics", 10),
        resolver_options=(
            _resolver_option(
                1,
                "FlareSolverr",
                DirectResolverKind.FLARESOLVERR,
                "http://flaresolverr:8191",
            ),
            _resolver_option(
                2,
                "Byparr",
                DirectResolverKind.BYPARR,
                "http://byparr:8191",
            ),
        ),
    )
    _Client.challenge_required = {provider.provider_identity}
    _Client.resolver_failures = {"http://flaresolverr:8191": failure_code}
    _Client.responses = {
        provider.provider_identity: [_candidate(provider, "Absolute Superman 009 (2025)")]
    }
    progress: list[ResolverAttemptProgress] = []

    async def record_attempt(value: ResolverAttemptProgress) -> None:
        progress.append(value)

    outcome = await search_direct_issue_target(
        _target(),
        [provider],
        client_factory=_factory,
        on_resolver_attempt=record_attempt,
    )

    assert len(outcome.matched) == 1
    assert [
        request.resolver_profile.endpoint if request.resolver_profile else None
        for _, request in _Client.requests
    ] == [None, "http://flaresolverr:8191", "http://byparr:8191"]
    assert [(item.resolver_name, item.attempt, item.total) for item in progress] == [
        ("FlareSolverr", 1, 2),
        ("Byparr", 2, 2),
    ]
    assert outcome.resolver_attempts == tuple(progress)
    first, second, third = [request for _, request in _Client.requests]
    assert second.deadline < first.deadline
    assert third.deadline <= first.deadline
    assert second.resolver_profile.timeout_seconds < 15.1
    assert provider.resolver_options[0].profile.timeout_seconds == 60


@pytest.mark.parametrize(
    "failure", ["stall", "http408", "authentication", "initial_timeout", "all_stall"]
)
@pytest.mark.parametrize("identity", ["pullbox.getcomics", "pullbox.annas_archive"])
async def test_real_client_search_reserves_time_for_backup_resolvers(
    failure: str, identity: str
) -> None:
    provider = replace(
        _provider(identity, 10),
        resolver_options=tuple(
            _resolver_option(index, name, kind, f"http://{name.lower()}:8191")
            for index, (name, kind) in enumerate(
                [
                    ("TRAWL", DirectResolverKind.TRAWL),
                    ("Byparr", DirectResolverKind.BYPARR),
                    ("FlareSolverr", DirectResolverKind.FLARESOLVERR),
                ],
                1,
            )
        ),
    )
    requests: list[DirectSearchRequest] = []
    cancelled: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = DirectSearchRequest.model_validate_json(request.content)
        requests.append(payload)
        profile = payload.resolver_profile
        if profile is None:
            if failure == "initial_timeout":
                return httpx.Response(408)
            return httpx.Response(503, json={"error": {"code": "browser_challenge_required"}})
        if "trawl" in profile.endpoint or failure == "all_stall":
            if failure == "authentication":
                return httpx.Response(401)
            if failure == "http408":
                return httpx.Response(408)
            try:
                # A provider that ignores its deadline must not starve the backups.
                await asyncio.Event().wait()
            finally:
                cancelled.append(profile.endpoint)
        if "byparr" in profile.endpoint:
            return httpx.Response(503, json={"error": {"code": "resolver_timed_out"}})
        return httpx.Response(
            200,
            json={
                "protocol_version": DIRECT_PROVIDER_PROTOCOL_V1,
                "request_id": str(payload.request_id),
                "candidates": [
                    _candidate(provider, "Absolute Superman 009 (2025)").model_dump(mode="json")
                ],
            },
        )

    async def resolve_host(_host: str, _port: int) -> list[str]:
        return ["8.8.8.8"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client = DirectProviderClient(
            endpoint="https://provider.example",
            bearer_token=provider.bearer_token,
            resolver=resolve_host,
            http_client=http_client,
            request_timeout_seconds=0.6,
        )
        outcome = await search_direct_issue_target(
            _target(),
            [provider],
            client_factory=lambda **_kwargs: client,
            search_seconds=0.6,
        )
    if failure == "all_stall":
        assert not outcome.matched
        assert len(requests) == 4
        assert len(cancelled) == 3
        assert outcome.failures[0].code == "provider_timed_out"
        assert outcome.elapsed_ms < 1200
    elif failure in {"authentication", "initial_timeout"}:
        assert not outcome.matched
        assert len(requests) == (1 if failure == "initial_timeout" else 2)
        assert outcome.failures[0].code == (
            "provider_timed_out"
            if failure == "initial_timeout"
            else "provider_authentication_failed"
        )
    else:
        assert len(outcome.matched) == 1
        assert not outcome.failures
        assert len(requests) == 4
        assert requests[1].deadline < requests[0].deadline
        assert all(request.deadline <= requests[0].deadline for request in requests)
        assert all(request.resolver_profile.timeout_seconds <= 0.6 for request in requests[1:])
        assert cancelled == (["http://trawl:8191"] if failure == "stall" else [])


@pytest.mark.parametrize("identity", ["pullbox.getcomics", "pullbox.annas_archive"])
async def test_cancelled_search_does_not_advance_resolvers(identity: str) -> None:
    provider = replace(
        _provider(identity, 10),
        resolver_options=(
            _resolver_option(1, "TRAWL", DirectResolverKind.TRAWL, "http://trawl:8191"),
            _resolver_option(2, "Byparr", DirectResolverKind.BYPARR, "http://byparr:8191"),
        ),
    )
    entered = asyncio.Event()
    requests: list[DirectSearchRequest] = []
    closed: list[bool] = []

    class Client:
        async def search(self, request: DirectSearchRequest) -> DirectSearchResponse:
            requests.append(request)
            if request.resolver_profile is None:
                raise DirectProviderClientError("browser_challenge_required", "Challenge")
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("Cancelled resolver should not return")

        async def aclose(self) -> None:
            closed.append(True)

    task = asyncio.create_task(
        search_direct_issue_target(
            _target(),
            [provider],
            client_factory=lambda **_kwargs: Client(),
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(requests) == 2
    assert closed == [True]


@pytest.mark.parametrize(
    ("identity", "with_resolvers", "explicit_seconds", "expected_seconds"),
    [
        ("pullbox.annas_archive", True, None, 90),
        ("pullbox.annas_archive", False, None, 30),
        ("pullbox.getcomics", True, None, 30),
        ("pullbox.annas_archive", True, 12, 12),
    ],
)
async def test_only_anna_browser_search_gets_extended_default_budget(
    identity: str, with_resolvers: bool, explicit_seconds: float | None, expected_seconds: float
) -> None:
    _reset()
    provider = _provider(identity, 10)
    if with_resolvers:
        provider = replace(
            provider,
            resolver_options=tuple(
                _resolver_option(i, str(i), DirectResolverKind.BYPARR, f"http://resolver{i}:8191")
                for i in range(1, 4)
            ),
        )
        _Client.challenge_required = {identity}
    _Client.responses = {identity: []}
    now = datetime.now(UTC)
    kwargs = {} if explicit_seconds is None else {"search_seconds": explicit_seconds}
    result = await search_direct_issue_target(
        _target(), [provider], client_factory=_factory, now=lambda: now, **kwargs
    )
    assert not result.failures
    ordinary = _Client.requests[0][1]
    assert (ordinary.deadline - now).total_seconds() <= min(30, expected_seconds)
    if with_resolvers:
        browser = _Client.requests[1][1]
        assert browser.resolver_profile is not None
        assert browser.resolver_profile.timeout_seconds == pytest.approx(
            expected_seconds / 3, abs=0.1
        )
        assert provider.resolver_options[0].profile.timeout_seconds == 60


@pytest.mark.parametrize("identity", ["pullbox.annas_archive", "pullbox.getcomics"])
async def test_default_client_can_carry_anna_extended_search(identity: str) -> None:
    client = _default_client_factory(
        endpoint="https://provider.example",
        bearer_token="test-bearer-token-long-enough-for-contract",
        allow_private_http=False,
        provider_id=identity,
    )
    try:
        assert client._request_timeout_seconds == (
            90 if identity == "pullbox.annas_archive" else 30
        )
    finally:
        await client.aclose()


async def test_rejected_candidate_uses_existing_validator_without_provider_override() -> None:
    _reset()
    provider = _provider("pullbox.getcomics", 10)
    candidate = _candidate(provider, "Completely Different Series 009 (2025)")
    candidate = candidate.model_copy(update={"provider_confidence": 1.0})
    _Client.responses = {provider.provider_identity: [candidate]}

    outcome = await search_direct_issue_target(
        _target(),
        [provider],
        client_factory=_factory,
    )

    assert outcome.matched == ()
    assert len(outcome.rejected) == 1
    assert outcome.rejected[0].validation.is_match is False
    assert outcome.rejected[0].validation.rejection_reason


async def test_request_scopes_each_provider_secret_and_normalized_intent() -> None:
    _reset()
    provider = replace(
        _provider("pullbox.annas_archive", 10),
        provider_config={"domain": "https://annas-archive.gd"},
        source_credentials={"member_secret_key": "member-secret"},
    )
    _Client.responses = {provider.provider_identity: []}

    await search_direct_issue_target(_target(), [provider], client_factory=_factory)

    request = _Client.requests[0][1]
    assert request.intent.series_title == "Absolute Superman"
    assert request.intent.normalized_title == "absolute superman"
    assert request.intent.issue_number == "9"
    assert request.provider_config == provider.provider_config
    assert request.source_credentials == provider.source_credentials
    assert "member-secret" not in repr(request)
    assert isinstance(request.request_id, UUID)


async def test_collection_target_declares_volume_coverage() -> None:
    _reset()
    provider = _provider("pullbox.getcomics", 10)
    _Client.responses = {provider.provider_identity: []}
    target = replace(
        _target(),
        issue_number=1,
        issue_type=IssueType.DELUXE,
    )

    await search_direct_issue_target(target, [provider], client_factory=_factory)

    request = _Client.requests[0][1]
    assert request.intent.issue_number == "1"
    assert request.intent.volume == "1"


async def test_collection_target_uses_explicit_issue_title_volume_ordinal() -> None:
    _reset()
    provider = _provider("pullbox.getcomics", 10)
    _Client.responses = {provider.provider_identity: []}
    target = replace(
        _target(),
        series_title="Clean Room: Exile",
        issue_number=1,
        issue_type=IssueType.VOLUME,
        issue_title="Volume 2",
        series_issue_count=1,
    )

    await search_direct_issue_target(target, [provider], client_factory=_factory)

    request = _Client.requests[0][1]
    assert request.intent.issue_number == "1"
    assert request.intent.volume == "2"


async def test_single_issue_collection_direct_search_uses_subtitle_identity() -> None:
    _reset()
    provider = _provider("pullbox.annas_archive", 10)
    correct = _candidate(
        provider,
        "Clean Room v02 - Exile (2016) (digital-Empire).cbr",
    ).model_copy(update={"provider_candidate_id": "clean-room-exile"})
    sibling = _candidate(
        provider,
        "Clean Room v01 - Immaculate Conception (2016) (Digital) (Zone-Empire).cbr",
    ).model_copy(update={"provider_candidate_id": "clean-room-immaculate-conception"})
    _Client.responses = {provider.provider_identity: [correct, sibling]}
    target = replace(
        _target(),
        series_title="Clean Room: Exile",
        issue_number=1,
        issue_type=IssueType.VOLUME,
        issue_title="Volume 2",
        series_year=2016,
        release_year=2016,
        series_issue_count=1,
        alternate_names=[],
    )

    outcome = await search_direct_issue_target(target, [provider], client_factory=_factory)

    assert [item.candidate.provider_candidate_id for item in outcome.matched] == [
        "clean-room-exile"
    ]
    assert [item.candidate.provider_candidate_id for item in outcome.rejected] == [
        "clean-room-immaculate-conception"
    ]


async def test_single_issue_collection_accepts_matching_book_ordinal() -> None:
    _reset()
    provider = _provider("pullbox.annas_archive", 10)
    candidate = _candidate(
        provider,
        "Marvel action. Spider-Man. Bad luck. Book 3",
    ).model_copy(
        update={
            "provider_candidate_id": "marvel-action-spider-man-bad-luck-book-3",
            "parsed": DirectParsedCandidate(
                series_title="Marvel action. Spider-Man. Bad luck. Book",
                issue_numbers=["3"],
                year=None,
                format=None,
            ),
        }
    )
    _Client.responses = {provider.provider_identity: [candidate]}
    target = replace(
        _target(),
        series_title="Marvel Action: Spider-Man: Bad Luck",
        issue_number=1,
        issue_type=IssueType.TPB,
        issue_title="Book 3",
        series_year=2020,
        release_year=2020,
        series_issue_count=1,
        alternate_names=[],
    )

    outcome = await search_direct_issue_target(target, [provider], client_factory=_factory)

    assert [item.candidate.provider_candidate_id for item in outcome.matched] == [
        "marvel-action-spider-man-bad-luck-book-3"
    ]
    assert outcome.rejected == ()


async def test_collection_intent_carries_title_and_distinct_years() -> None:
    _reset()
    provider = _provider("pullbox.getcomics", 10)
    _Client.responses = {provider.provider_identity: []}
    target = replace(
        _target(),
        series_title="Immortal Thor",
        issue_number=3,
        issue_type=IssueType.VOLUME,
        issue_title="Vol. 3: The End of All Songs",
        series_year=2024,
        release_year=2025,
    )

    await search_direct_issue_target(target, [provider], client_factory=_factory)

    intent = _Client.requests[0][1].intent
    assert intent.issue_title == "Vol. 3: The End of All Songs"
    assert intent.series_year == 2024
    assert intent.release_year == 2025
    assert intent.year == 2025


async def test_collection_target_accepts_trailing_expanded_edition_qualifier() -> None:
    _reset()
    provider = _provider("pullbox.getcomics", 10)
    target = replace(
        _target(),
        series_title="Henchgirl",
        issue_number=1,
        issue_type=IssueType.TPB,
        series_year=2020,
        alternate_names=[],
    )
    candidate = _candidate(provider, "Henchgirl (Expanded Edition) (2020)").model_copy(
        update={
            "parsed": DirectParsedCandidate(
                series_title="Henchgirl (Expanded Edition",
                issue_numbers=[],
                year=2020,
                format=None,
            )
        }
    )
    _Client.responses = {provider.provider_identity: [candidate]}

    outcome = await search_direct_issue_target(
        target,
        [provider],
        client_factory=_factory,
    )

    assert len(outcome.matched) == 1
    assert outcome.rejected == ()
    assert outcome.matched[0].validation.series_similarity == 1.0
    assert outcome.matched[0].validation.match_type == "alternate"


async def test_collection_target_rejects_expanded_edition_for_different_series() -> None:
    _reset()
    provider = _provider("pullbox.getcomics", 10)
    target = replace(
        _target(),
        series_title="Henchgirl",
        issue_number=1,
        issue_type=IssueType.TPB,
        series_year=2020,
        alternate_names=[],
    )
    candidate = _candidate(
        provider,
        "Different Henchgirl (Expanded Edition) (2020)",
    ).model_copy(
        update={
            "parsed": DirectParsedCandidate(
                series_title="Different Henchgirl (Expanded Edition",
                issue_numbers=[],
                year=2020,
                format=None,
            )
        }
    )
    _Client.responses = {provider.provider_identity: [candidate]}

    outcome = await search_direct_issue_target(
        target,
        [provider],
        client_factory=_factory,
    )

    assert outcome.matched == ()
    assert len(outcome.rejected) == 1


async def test_loader_decrypts_only_usable_provider_operations(db_session: AsyncSession) -> None:
    secret_provider = MagicMock()
    secret_provider.secret_key.return_value = "direct-search-coordinator-test-secret"
    _get_fernet.cache_clear()
    with patch("pullbox.core.config_file.get_config_provider", return_value=secret_provider):
        healthy = DirectProviderConfig(
            provider_id="pullbox.annas_archive",
            display_name="Anna's Archive",
            endpoint="http://annas-provider:8780",
            enabled=True,
            priority=10,
            state=DirectProviderState.HEALTHY,
            negotiated_protocol=DIRECT_PROVIDER_PROTOCOL_V1,
            trust_level=DirectProviderTrustLevel.VERIFIED_PULLBOX,
            configuration_metadata={
                "allow_private_http": True,
                "public_values": {"domain": "https://annas-archive.gd"},
                "configured_secret_fields": ["member_secret_key"],
            },
            manifest_snapshot={"source_domains": ["annas-archive.gd"]},
        )
        write_provider_bearer_token(healthy, "provider-bearer-token-with-enough-length")
        update_provider_configuration_secrets(
            healthy,
            {"member_secret_key": "member-secret"},
        )
        healthy.state = DirectProviderState.HEALTHY
        disabled = DirectProviderConfig(
            provider_id="community.disabled",
            display_name="Disabled",
            endpoint="https://disabled.example",
            enabled=False,
            priority=1,
            state=DirectProviderState.DISABLED,
            trust_level=DirectProviderTrustLevel.CUSTOM,
        )
        db_session.add_all([disabled, healthy])
        await db_session.flush()

        providers = await load_direct_search_providers(db_session)

    _get_fernet.cache_clear()
    assert len(providers) == 1
    assert providers[0].provider_identity == "pullbox.annas_archive"
    assert providers[0].provider_config == {"domain": "https://annas-archive.gd"}
    assert providers[0].source_credentials == {"member_secret_key": "member-secret"}
    assert "member-secret" not in repr(providers[0])


async def test_loader_recovers_provider_after_quota_window_expires(
    db_session: AsyncSession,
) -> None:
    secret_provider = MagicMock()
    secret_provider.secret_key.return_value = "direct-search-coordinator-test-secret"
    _get_fernet.cache_clear()
    with patch("pullbox.core.config_file.get_config_provider", return_value=secret_provider):
        provider = DirectProviderConfig(
            provider_id="pullbox.annas_archive",
            display_name="Anna's Archive",
            endpoint="http://annas-provider:8780",
            enabled=True,
            priority=10,
            state=DirectProviderState.RATE_LIMITED,
            negotiated_protocol=DIRECT_PROVIDER_PROTOCOL_V1,
            trust_level=DirectProviderTrustLevel.VERIFIED_PULLBOX,
            configuration_metadata={
                "quota_status": {
                    "remaining": 0,
                    "limit": 25,
                    "window_seconds": 60,
                    "reset_at": "2020-01-01T00:01:00+00:00",
                    "observed_at": "2020-01-01T00:00:00+00:00",
                },
            },
            manifest_snapshot={"capabilities": {"quota": True}},
        )
        write_provider_bearer_token(provider, "provider-bearer-token-with-enough-length")
        db_session.add(provider)
        await db_session.flush()

        providers = await load_direct_search_providers(db_session)

    _get_fernet.cache_clear()
    assert len(providers) == 1
    assert provider.state is DirectProviderState.DEGRADED
    assert provider.configuration_metadata.get("quota_status") is None


async def test_persisted_discovery_is_restart_safe_and_contains_no_urls_or_secrets(
    db_session: AsyncSession,
) -> None:
    series = Series(
        comicvine_id=700_001,
        title="Absolute Superman",
        sort_title="Absolute Superman",
        year_start=2025,
        status=SeriesStatus.CONTINUING,
        series_type=SeriesType.STANDARD,
        monitored=True,
        issue_count=1,
    )
    db_session.add(series)
    await db_session.flush()
    issue = Issue(
        id=17,
        series_id=series.id,
        comicvine_id=700_017,
        issue_number=9,
        issue_type=IssueType.ISSUE,
        status=IssueStatus.WANTED,
    )
    provider_row = DirectProviderConfig(
        id=10,
        provider_id="pullbox.getcomics",
        display_name="GetComics",
        endpoint="https://provider.example",
        enabled=True,
        priority=10,
        state=DirectProviderState.HEALTHY,
        trust_level=DirectProviderTrustLevel.VERIFIED_PULLBOX,
    )
    db_session.add_all([issue, provider_row])
    await db_session.flush()

    provider = _provider("pullbox.getcomics", 10)
    candidate = _candidate(provider, "Absolute Superman 009 (2025)").model_copy(
        update={
            "source_reference": "https://pullbox.getcomics.example/book?token=signed-secret",
            "content_fingerprint": f"md5:{'5' * 32}",
            "provenance": {"token": "provider-secret", "layout": "fixture-v1"},
        }
    )
    _reset()
    _Client.responses = {provider.provider_identity: [candidate]}
    outcome = await search_direct_issue_target(_target(), [provider], client_factory=_factory)

    discoveries = await persist_direct_search_discoveries(db_session, _target(), outcome)
    await db_session.flush()

    assert len(discoveries) == 1
    stored = await db_session.get(DirectAcquisitionAttempt, discoveries[0].attempt_id)
    assert stored is not None
    serialized = json.dumps(stored.candidate_snapshot, sort_keys=True)
    assert "https://" not in serialized
    assert "signed-secret" not in serialized
    assert "provider-secret" not in serialized
    assert f"md5:{'5' * 32}" not in serialized
    assert stored.provider_candidate_id == candidate.provider_candidate_id
    assert stored.state.value == "discovered"
    assert stored.requested_coverage["issue_numbers"] == ["9"]
    assert stored.requested_coverage["volume"] is None


async def test_fingerprint_alternates_are_persisted_but_only_primary_is_visible(
    db_session: AsyncSession,
) -> None:
    series = Series(
        comicvine_id=700_101,
        title="Absolute Superman",
        sort_title="Absolute Superman",
        year_start=2025,
        status=SeriesStatus.CONTINUING,
        series_type=SeriesType.STANDARD,
        monitored=True,
        issue_count=1,
    )
    db_session.add(series)
    await db_session.flush()
    db_session.add(
        Issue(
            id=17,
            series_id=series.id,
            comicvine_id=700_117,
            issue_number=9,
            issue_type=IssueType.ISSUE,
            status=IssueStatus.WANTED,
        )
    )
    for provider_id, identity in (
        (10, "pullbox.libgen"),
        (20, "pullbox.annas_archive"),
        (30, "pullbox.getcomics"),
    ):
        db_session.add(
            DirectProviderConfig(
                id=provider_id,
                provider_id=identity,
                display_name=identity,
                endpoint=f"https://provider-{provider_id}.example",
                enabled=True,
                priority=provider_id,
                state=DirectProviderState.HEALTHY,
                trust_level=DirectProviderTrustLevel.VERIFIED_PULLBOX,
            )
        )
    await db_session.flush()

    primary_provider = _provider("pullbox.libgen", 10)
    alternate_provider = _provider("pullbox.annas_archive", 20)
    final_provider = _provider("pullbox.getcomics", 30)
    fingerprint = f"md5:{'4' * 32}"
    _reset()
    _Client.responses = {
        primary_provider.provider_identity: [
            _candidate(
                primary_provider,
                "Absolute Superman 009 (2025)",
                content_fingerprint=fingerprint,
            )
        ],
        alternate_provider.provider_identity: [
            _candidate(
                alternate_provider,
                "Absolute Superman 009 (2025)",
                content_fingerprint=fingerprint,
            )
        ],
        final_provider.provider_identity: [
            _candidate(
                final_provider,
                "Absolute Superman 009 (2025)",
                content_fingerprint=fingerprint,
            )
        ],
    }
    outcome = await search_direct_issue_target(
        _target(),
        [primary_provider, alternate_provider, final_provider],
        client_factory=_factory,
    )

    discoveries = await persist_direct_search_discoveries(db_session, _target(), outcome)

    assert len(discoveries) == 3
    assert [discovery.visible for discovery in discoveries] == [True, False, False]
    assert [discovery.result.provider.provider_identity for discovery in discoveries] == [
        "pullbox.libgen",
        "pullbox.annas_archive",
        "pullbox.getcomics",
    ]
    primary = await db_session.get(DirectAcquisitionAttempt, discoveries[0].attempt_id)
    alternate = await db_session.get(DirectAcquisitionAttempt, discoveries[1].attempt_id)
    final = await db_session.get(DirectAcquisitionAttempt, discoveries[2].attempt_id)
    assert primary is not None
    assert alternate is not None
    assert final is not None
    assert primary.candidate_snapshot["visible"] is True
    assert primary.candidate_snapshot["alternate_attempt_ids"] == [alternate.id, final.id]
    assert alternate.candidate_snapshot["visible"] is False
    assert alternate.candidate_snapshot["primary_attempt_id"] == primary.id
    assert alternate.candidate_snapshot["alternate_attempt_ids"] == [final.id]
    assert final.candidate_snapshot["visible"] is False
    assert final.candidate_snapshot["primary_attempt_id"] == primary.id
    assert final.candidate_snapshot["alternate_attempt_ids"] == []
    assert fingerprint not in json.dumps(primary.candidate_snapshot, sort_keys=True)
