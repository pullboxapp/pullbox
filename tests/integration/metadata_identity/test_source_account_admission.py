"""Provider account failures are durable and shared, without hiding healthy sources."""

import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import event, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from pullbox.core.encryption import encrypt_secret
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.metadata_source_account import MetadataSourceAccount as Account
from pullbox.schemas.metadata_sources import SeriesDiscoveryQuery, SourceCapability, SourceStatus
from pullbox.services.metadata_discovery import MetadataSourceError, MetadataSourceRegistry
from pullbox.services.metadata_sources import load_source_runtime
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.unit.test_metadata_discovery import Adapter, registration
from tests.unit.test_metadata_source_reads import ReadAdapter


@pytest.fixture
async def accounts(identity_probe_db):
    engine, factory, _ = identity_probe_db
    async with factory.begin() as session:
        await session.execute(
            update(MetadataSourceConfig)
            .where(MetadataSourceConfig.source == Source.METRON_API.value)
            .values(credential_secret=encrypt_secret("account-test-token"))
        )
    return engine, factory


async def reader(factory, *adapters):
    async with factory() as session:
        runtime = await load_source_runtime(session, gcd_api_enabled=False)
    return MetadataSourceRegistry(
        runtime,
        factories={
            item.source: registration(item, capabilities=list(SourceCapability))
            for item in adapters
        },
    )


@pytest.mark.parametrize(
    "failure",
    [
        SourceStatus.RATE_LIMITED,
        SourceStatus.TIMEOUT,
        SourceStatus.UNAVAILABLE,
        SourceStatus.AUTHENTICATION_FAILED,
    ],
)
async def test_failure_holds_other_series_after_registry_and_engine_restart(accounts, failure):
    engine, factory = accounts
    adapter = ReadAdapter(error=MetadataSourceError(failure, retry_after_seconds=720))
    assert (await (await reader(factory, adapter)).series(adapter.source, "42")).status is failure
    await engine.dispose()
    result = await (await reader(factory, adapter)).series(adapter.source, "43")
    assert result.status is failure
    assert len(adapter.calls) == 1, "Known account failures must not be retried for every series"
    if failure is not SourceStatus.AUTHENTICATION_FAILED:
        assert 0 < result.retry_after_seconds <= 720


async def test_exact_read_advertises_the_committed_cooldown_to_waiting_workers(accounts):
    from pullbox.core.metadata_scheduling import background_sync

    _, factory = accounts
    remote = ReadAdapter(error=MetadataSourceError(SourceStatus.TIMEOUT))
    remote.issue = remote.series
    registry = await reader(factory, remote)
    with background_sync():
        first = await registry.issue(remote.source, "42")
    blocked = await registry.issue(remote.source, "43")
    assert first.status is blocked.status is SourceStatus.TIMEOUT
    assert first.retry_after_seconds is not None
    assert 0 < blocked.retry_after_seconds <= first.retry_after_seconds <= 300
    assert len(remote.calls) == 1


async def test_search_failure_is_shared_with_exact_reads_but_local_source_still_works(accounts):
    _, factory = accounts
    remote = ReadAdapter(error=MetadataSourceError(SourceStatus.RATE_LIMITED, 720))
    local = Adapter(Source.COMICVINE_LOCAL)
    first = await (await reader(factory, remote, local)).discover(
        SeriesDiscoveryQuery(query="Example", sources=[remote.source, local.source])
    )
    assert len(first.results) == 1 and first.results[0].source is local.source
    result = await (await reader(factory, remote)).series(remote.source, "42")
    assert result.status is SourceStatus.RATE_LIMITED
    assert remote.calls == [0], "Search and catalog reads must share the same account guard"


@pytest.mark.parametrize("status", [200, 401, 429])
async def test_provider_health_uses_saved_admission_and_current_evidence(
    accounts, monkeypatch, status
):
    import httpx

    from pullbox.config import get_settings
    from pullbox.core import provider_timing
    from pullbox.core.provider_cooldown import ProviderCooldown
    from pullbox.providers.metadata import sources
    from pullbox.services.health_live import probe
    from tests.unit.test_metron_source import envelope

    _, factory = accounts
    calls = []
    clock = [0.0]
    monkeypatch.setattr(provider_timing, "perf_counter", lambda: clock[0])

    def respond(request):
        clock[0] += 1.75
        calls.append(request.url.path)
        return httpx.Response(
            status, json=envelope([]), headers={"Retry-After": "300"} if status == 429 else {}
        )

    client = sources.MetronSource
    monkeypatch.setattr(
        sources,
        "MetronSource",
        lambda token: client(
            token, transport=httpx.MockTransport(respond), cooldown=ProviderCooldown()
        ),
    )
    args = ("metron_api", factory, get_settings(), None)
    first = await probe(*args)
    assert first.attempted
    assert (first.state == "healthy") == (status == 200)
    if status == 200:
        assert first.sample.response_time_ms == 1750
    else:
        assert first.sample is None
    assert not (await probe(*args)).attempted
    assert len(calls) == 1
    if status != 200:
        assert not (await probe(*args, manual=True)).attempted
        assert len(calls) == 1


async def test_metron_quota_survives_client_restart_and_hides_replaced_account(
    accounts, monkeypatch
):
    import time

    import httpx

    from pullbox.core.provider_cooldown import ProviderCooldown
    from pullbox.providers.metadata import sources
    from pullbox.services.metadata_source_status import source_status
    from tests.unit.test_metron_source import envelope

    engine, factory = accounts
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(
            200,
            json=envelope([]),
            headers={
                "X-RateLimit-Burst-Limit": "20",
                "X-RateLimit-Burst-Remaining": "12",
                "X-RateLimit-Burst-Reset": str(int(time.time()) + 60),
                "X-RateLimit-Sustained-Limit": "8000",
                "X-RateLimit-Sustained-Remaining": "0",
                "X-RateLimit-Sustained-Reset": str(int(time.time()) + 3600),
            },
        )

    client = sources.MetronSource
    monkeypatch.setattr(
        sources,
        "MetronSource",
        lambda token: client(
            token, transport=httpx.MockTransport(respond), cooldown=ProviderCooldown()
        ),
    )

    async def check():
        async with factory() as session:
            runtime = await load_source_runtime(session, gcd_api_enabled=False)
        return await MetadataSourceRegistry(runtime).check(Source.METRON_API)

    async def status():
        async with factory() as session:
            rows = await source_status(session, gcd_api_enabled=False)
        return next(r for r in rows if r.source is Source.METRON_API).model_dump(mode="json")

    assert (await check()).status is SourceStatus.OK
    await engine.dispose()
    held = await check()
    assert held.status is SourceStatus.RATE_LIMITED and held.retry_after_seconds > 3500
    assert calls == ["/api/series/"]
    row = await status()
    assert row["quota"]["burst"]["remaining"] == 12
    assert row["quota"]["daily"]["limit"] == 8000
    assert row["quota"]["daily"]["remaining"] == 0
    assert "account-test-token" not in str(row)
    async with factory.begin() as session:
        await session.execute(
            update(MetadataSourceConfig)
            .where(MetadataSourceConfig.source == "metron_api")
            .values(credential_secret=encrypt_secret("different-token"), revision=2)
        )
    assert (await status()).get("quota") is None
    assert (await check()).status is SourceStatus.OK
    assert len(calls) == 2


async def test_metron_401_is_durable_and_only_an_explicit_valid_probe_resumes_reads(
    accounts, monkeypatch
):
    import httpx

    from pullbox.providers.metadata import sources
    from tests.unit.test_metron_source import envelope

    engine, factory = accounts
    calls = []
    responses = iter([401, 401, 200, 200])

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(next(responses), json=envelope([]))

    client = sources.MetronSource
    monkeypatch.setattr(
        sources,
        "MetronSource",
        lambda token: client(token, transport=httpx.MockTransport(respond), minimum_interval=0),
    )
    async with factory() as session:
        runtime = await load_source_runtime(session, gcd_api_enabled=False)
    registry = MetadataSourceRegistry(runtime)
    metron = Source.METRON_API
    rejected = SourceStatus.AUTHENTICATION_FAILED
    assert (await registry.story_arc(metron, "101")).status is rejected
    await engine.dispose()
    assert (await registry.story_arc(metron, "102")).status is rejected
    assert (await registry.check(metron)).status is rejected
    assert calls == ["/api/arc/101/"]
    assert (await registry.check(metron, retry_authentication=True)).status is rejected
    assert (await registry.check(metron)).status is rejected
    assert (await registry.check(metron, retry_authentication=True)).status is SourceStatus.OK
    assert (await registry.check(metron)).status is SourceStatus.OK
    assert calls == ["/api/arc/101/"] + ["/api/series/"] * 3


async def test_metron_repeated_outages_back_off_until_a_success(accounts):
    engine, factory = accounts
    adapter = ReadAdapter(error=MetadataSourceError(SourceStatus.TIMEOUT))
    for delay in (300, 600, 1200, 2400, 3600, 3600):
        outcome = await (await reader(factory, adapter)).check(adapter.source)
        assert delay - 2 <= outcome.retry_after_seconds <= delay + 2
        async with factory.begin() as session:
            expired = datetime.now(UTC) - timedelta(seconds=2)
            await session.execute(
                update(Account).values(
                    retry_at=expired, updated_at=expired - timedelta(seconds=delay)
                )
            )
        await engine.dispose()
    adapter.error = None
    assert (await (await reader(factory, adapter)).check(adapter.source)).status is SourceStatus.OK
    adapter.error = MetadataSourceError(SourceStatus.TIMEOUT)
    assert (await (await reader(factory, adapter)).check(adapter.source)).retry_after_seconds <= 300


async def test_first_search_timeout_reports_the_committed_account_wait(accounts):
    _, factory = accounts
    remote = ReadAdapter(error=MetadataSourceError(SourceStatus.TIMEOUT))
    query = SeriesDiscoveryQuery(query="Example", sources=[remote.source])
    first = (await (await reader(factory, remote)).discover(query)).sources[0]
    assert first.status is SourceStatus.TIMEOUT
    assert first.retry_after_seconds is not None and 0 < first.retry_after_seconds <= 300
    second = (await (await reader(factory, remote)).discover(query)).sources[0]
    assert (
        second.retry_after_seconds is not None
        and 0 < second.retry_after_seconds <= first.retry_after_seconds
    )
    assert remote.calls == [0]


async def test_provider_check_without_retry_hint_leaves_search_on_saved_hold(accounts):
    _, factory = accounts
    remote = ReadAdapter(error=MetadataSourceError(SourceStatus.TIMEOUT))
    registry = await reader(factory, remote)
    current = await registry.check(remote.source, retry_authentication=True)
    assert current.status is SourceStatus.TIMEOUT
    assert current.retry_after_seconds is not None and 0 < current.retry_after_seconds <= 300

    query = SeriesDiscoveryQuery(query="Example", sources=[remote.source])
    held = (await registry.discover(query)).sources[0]
    assert held.status is SourceStatus.TIMEOUT
    assert held.retry_after_seconds is not None and 0 < held.retry_after_seconds <= 300
    assert remote.closed == 1 and remote.calls == []


@pytest.mark.parametrize("search", [True, False])
async def test_metron_operation_deadline_does_not_hold_healthy_account(accounts, search):
    _, factory = accounts
    adapter = ReadAdapter()
    adapter.wait = asyncio.Event()
    registry = await reader(factory, adapter)
    registry.per_source_timeout = 0.02
    if search:
        result = await registry.discover(
            SeriesDiscoveryQuery(query="Example", sources=[adapter.source])
        )
        assert result.sources[0].status is SourceStatus.TIMEOUT
    else:
        assert (await registry.series(adapter.source, "42")).status is SourceStatus.TIMEOUT
    async with factory() as session:
        row = await session.scalar(select(Account))
        assert row.status is None, (
            "Local operation budgets must not create a five-minute account outage"
        )
    adapter.wait = None
    assert (
        await (await reader(factory, adapter)).series(adapter.source, "42")
    ).status is SourceStatus.OK


@pytest.mark.parametrize("search", [True, False])
async def test_local_metron_queue_backoff_never_holds_the_account(accounts, search):
    _, factory = accounts
    adapter = ReadAdapter(
        error=MetadataSourceError(
            SourceStatus.RATE_LIMITED,
            3,
            account_failure=False,
        )
    )
    registry = await reader(factory, adapter)
    if search:
        result = await registry.discover(
            SeriesDiscoveryQuery(query="Example", sources=[adapter.source])
        )
        assert result.sources[0].retry_after_seconds == 3
    else:
        assert (await registry.series(adapter.source, "42")).retry_after_seconds == 3
    async with factory() as session:
        row = await session.scalar(select(Account))
        assert row.status is None and row.retry_at is None
    adapter.error = None
    assert (await registry.series(adapter.source, "42")).status is SourceStatus.OK


async def test_metron_short_retry_after_is_not_extended_to_a_minute(accounts):
    _, factory = accounts
    adapter = ReadAdapter(error=MetadataSourceError(SourceStatus.RATE_LIMITED, 4))
    await (await reader(factory, adapter)).series(adapter.source, "42")
    blocked = await (await reader(factory, adapter)).series(adapter.source, "43")
    assert blocked.status is SourceStatus.RATE_LIMITED
    assert 0 < blocked.retry_after_seconds <= 4
    assert len(adapter.calls) == 1


async def test_priority_edit_does_not_bypass_authentication_hold_but_new_token_does(accounts):
    _, factory = accounts
    adapter = ReadAdapter(error=MetadataSourceError(SourceStatus.AUTHENTICATION_FAILED))
    await (await reader(factory, adapter)).series(adapter.source, "42")
    async with factory.begin() as session:
        await session.execute(
            update(MetadataSourceConfig)
            .where(MetadataSourceConfig.source == adapter.source.value)
            .values(priority=12, revision=2)
        )
    adapter.error = None
    assert (await (await reader(factory, adapter)).series(adapter.source, "42")).status is (
        SourceStatus.AUTHENTICATION_FAILED
    ), "Changing priority must not repeatedly submit the same rejected token"
    assert len(adapter.calls) == 1
    async with factory.begin() as session:
        await session.execute(
            update(MetadataSourceConfig)
            .where(MetadataSourceConfig.source == adapter.source.value)
            .values(credential_secret=encrypt_secret("replacement-account-token"))
        )
    assert (await (await reader(factory, adapter)).series(adapter.source, "42")).status is (
        SourceStatus.OK
    )
    assert len(adapter.calls) == 2


async def expire_account(factory):
    async with factory.begin() as session:
        await session.execute(
            update(Account).values(retry_at=datetime.now(UTC) - timedelta(seconds=1))
        )


async def throttled_account(accounts):
    _, factory = accounts
    adapter = ReadAdapter(error=MetadataSourceError(SourceStatus.RATE_LIMITED, 720))
    await (await reader(factory, adapter)).series(adapter.source, "42")
    await expire_account(factory)
    adapter.error = None
    adapter.started.clear()
    return factory, adapter


async def test_expired_cooldown_allows_one_probe_and_success_reopens_account(accounts):
    factory, adapter = await throttled_account(accounts)
    adapter.wait = asyncio.Event()
    registry = await reader(factory, adapter)
    task = asyncio.create_task(registry.series(adapter.source, "42"))
    try:
        await asyncio.wait_for(adapter.started.wait(), 3)
        result = await (await reader(factory, adapter)).series(adapter.source, "43")
        assert result.status is SourceStatus.RATE_LIMITED
        assert 0 < result.retry_after_seconds <= 45
        assert len(adapter.calls) == 2, "Only one expired-account probe may reach the provider"
        adapter.wait.set()
        assert (await task).status is SourceStatus.OK
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert (
        await (await reader(factory, adapter)).series(adapter.source, "42")
    ).status is SourceStatus.OK
    async with factory() as session:
        row = await session.scalar(select(Account))
        assert row.status is None and row.retry_at is None and row.lease_until is None


async def test_cancelled_probe_releases_lease_without_discarding_prior_failure(accounts):
    factory, adapter = await throttled_account(accounts)
    adapter.wait = asyncio.Event()
    task = asyncio.create_task((await reader(factory, adapter)).series(adapter.source, "42"))
    try:
        await asyncio.wait_for(adapter.started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    async with factory() as session:
        row = await session.scalar(select(Account))
        assert row.status == "rate_limited" and row.lease_until is None
    adapter.wait = None
    assert (
        await (await reader(factory, adapter)).series(adapter.source, "42")
    ).status is SourceStatus.OK


async def test_abandoned_probe_recovers_after_lease_expiry(accounts):
    factory, adapter = await throttled_account(accounts)
    instance = await reader(factory, adapter)
    runtime = instance.runtime[adapter.source]
    permit = await runtime.account_admission.admit(runtime)
    assert permit.probe
    assert (await instance.series(adapter.source, "42")).status is SourceStatus.RATE_LIMITED
    async with factory.begin() as session:
        await session.execute(
            update(Account).values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
        )
    assert (await instance.series(adapter.source, "42")).status is SourceStatus.OK


async def test_probe_is_not_claimed_while_waiting_for_local_request_capacity(accounts, monkeypatch):
    factory, adapter = await throttled_account(accounts)
    instance = await reader(factory, adapter)
    instance.read_slots = asyncio.Semaphore(0)
    gate = instance.runtime[adapter.source].account_admission
    original = gate.admit
    entered = asyncio.Event()

    async def admission(runtime, **kwargs):
        entered.set()
        return await original(runtime, **kwargs)

    monkeypatch.setattr(gate, "admit", admission)
    task = asyncio.create_task(instance.series(adapter.source, "42"))
    try:
        await asyncio.sleep(0)
        assert not entered.is_set(), "A queued read must not spend or outlive its probe lease"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_stale_probe_outcome_cannot_clear_or_restore_newer_state(accounts):
    from pullbox.schemas.metadata_sources import SourceOutcome

    factory, adapter = await throttled_account(accounts)
    runtime = (await reader(factory, adapter)).runtime[adapter.source]
    obsolete = await runtime.account_admission.admit(runtime)
    obsolete.started = True
    async with factory.begin() as session:
        await session.execute(
            update(Account).values(lease_until=datetime.now(UTC) - timedelta(seconds=1))
        )
    newer = await runtime.account_admission.admit(runtime)
    newer.started = True
    newer.outcome = SourceOutcome(source=adapter.source, status=SourceStatus.AUTHENTICATION_FAILED)
    await runtime.account_admission.finish(runtime, newer)
    obsolete.outcome = SourceOutcome(source=adapter.source, status=SourceStatus.OK)
    await runtime.account_admission.finish(runtime, obsolete)
    obsolete.outcome = SourceOutcome(source=adapter.source, status=SourceStatus.TIMEOUT)
    await runtime.account_admission.finish(runtime, obsolete)
    assert obsolete.outcome.retry_after_seconds is None, "A losing update cannot promise a retry"
    async with factory() as session:
        assert (await session.scalar(select(Account))).status == "authentication_failed"


async def test_late_success_cannot_clear_a_newer_account_failure(accounts):
    _, factory = accounts
    healthy = ReadAdapter(wait=asyncio.Event())
    task = asyncio.create_task((await reader(factory, healthy)).series(healthy.source, "42"))
    try:
        await asyncio.wait_for(healthy.started.wait(), 3)
        failing = ReadAdapter(error=MetadataSourceError(SourceStatus.AUTHENTICATION_FAILED))
        await (await reader(factory, failing)).series(failing.source, "43")
        healthy.wait.set()
        assert (await task).status is SourceStatus.OK
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert (
        await (await reader(factory, healthy)).series(healthy.source, "42")
    ).status is SourceStatus.AUTHENTICATION_FAILED
    assert len(healthy.calls) == 1


async def test_obsolete_runtime_cannot_restore_a_replaced_credential(accounts):
    _, factory = accounts
    adapter = ReadAdapter()
    obsolete = await reader(factory, adapter)
    async with factory.begin() as session:
        await session.execute(
            update(MetadataSourceConfig)
            .where(
                MetadataSourceConfig.source == adapter.source.value,
            )
            .values(credential_secret=encrypt_secret("newer-account-token"))
        )
    current = await reader(factory, adapter)
    assert (await current.series(adapter.source, "42")).status is SourceStatus.OK
    assert (await obsolete.series(adapter.source, "42")).status is SourceStatus.UNAVAILABLE
    assert len(adapter.calls) == 1
    assert (await current.series(adapter.source, "42")).status is SourceStatus.OK


async def test_blocked_checks_do_not_extend_the_cooldown(accounts):
    _, factory = accounts
    adapter = ReadAdapter(error=MetadataSourceError(SourceStatus.UNAVAILABLE, 720))
    await (await reader(factory, adapter)).series(adapter.source, "42")
    async with factory() as session:
        row = await session.scalar(select(Account))
        previous = row.retry_at, row.revision
        assert "account-test-token" not in row.account_key
    for _ in range(3):
        await (await reader(factory, adapter)).series(adapter.source, "43")
    async with factory() as session:
        row = await session.scalar(select(Account))
        assert (row.retry_at, row.revision) == previous
    assert len(adapter.calls) == 1


@pytest.mark.parametrize("status", [SourceStatus.NOT_FOUND, SourceStatus.INCOMPATIBLE_RESPONSE])
async def test_entity_errors_do_not_block_other_requests(accounts, status):
    _, factory = accounts
    adapter = ReadAdapter(error=MetadataSourceError(status))
    await (await reader(factory, adapter)).series(adapter.source, "42")
    adapter.error = None
    assert (
        await (await reader(factory, adapter)).series(adapter.source, "42")
    ).status is SourceStatus.OK
    assert len(adapter.calls) == 2


async def test_missing_admission_database_fails_closed_without_provider_io(accounts, monkeypatch):
    _, factory = accounts
    adapter = ReadAdapter()
    instance = await reader(factory, adapter)
    gate = instance.runtime[adapter.source].account_admission
    logged = Mock()
    monkeypatch.setattr("pullbox.services.metadata_account_admission.logger", logged)
    attempts = 0

    def unavailable():
        nonlocal attempts
        attempts += 1
        raise SQLAlchemyError("private-database-detail")

    monkeypatch.setattr(gate.factory, "begin", unavailable)
    result = await instance.series(adapter.source, "42")
    assert result.status is SourceStatus.UNAVAILABLE and result.retry_after_seconds == 5
    assert attempts == 1 and adapter.calls == []
    assert logged.warning.call_args.kwargs["failure_kind"] == "database"
    assert logged.warning.call_args.kwargs["error_type"] == "SQLAlchemyError"
    assert "private-database-detail" not in str(logged.mock_calls)


async def test_transient_admission_timeout_rechecks_before_provider_io(accounts, monkeypatch):
    _, factory = accounts
    adapter = ReadAdapter()
    instance = await reader(factory, adapter)
    gate = instance.runtime[adapter.source].account_admission
    begin = gate.factory.begin
    attempts = 0

    @asynccontextmanager
    async def stalled_once():
        nonlocal attempts
        attempts += 1
        async with begin() as session:
            await session.scalar(select(Account.id))
            if attempts == 1:
                await asyncio.sleep(3)
            yield session

    monkeypatch.setattr(gate.factory, "begin", stalled_once)
    result = await instance.series(adapter.source, "42")
    assert result.status is SourceStatus.OK, "A transient local stall is not a provider outage"
    assert attempts == 2 and len(adapter.calls) == 1


async def test_admission_retry_remains_inside_the_request_deadline(accounts, monkeypatch):
    _, factory = accounts
    adapter = ReadAdapter()
    instance = await reader(factory, adapter)
    instance.total_timeout = 1
    gate = instance.runtime[adapter.source].account_admission
    begin = gate.factory.begin
    entered = asyncio.Event()
    attempts = 0

    @asynccontextmanager
    async def stalled():
        nonlocal attempts
        attempts += 1
        async with begin() as session:
            entered.set()
            await asyncio.Event().wait()
            yield session

    monkeypatch.setattr(gate.factory, "begin", stalled)
    result = await asyncio.wait_for(instance.series(adapter.source, "42"), 5)
    assert entered.is_set() and result.status is SourceStatus.TIMEOUT
    assert attempts == 1 and adapter.calls == []


async def test_admission_retry_revalidates_a_changed_credential(accounts, monkeypatch):
    _, factory = accounts
    adapter = ReadAdapter()
    instance = await reader(factory, adapter)
    gate = instance.runtime[adapter.source].account_admission
    begin = gate.factory.begin
    attempts = 0

    @asynccontextmanager
    async def changed_once():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            async with factory.begin() as session:
                await session.execute(
                    update(MetadataSourceConfig)
                    .where(MetadataSourceConfig.source == adapter.source.value)
                    .values(credential_secret=encrypt_secret("changed-during-local-stall"))
                )
        async with begin() as session:
            if attempts == 1:
                await asyncio.sleep(3)
            yield session

    monkeypatch.setattr(gate.factory, "begin", changed_once)
    result = await instance.series(adapter.source, "42")
    assert attempts == 2, "A local timeout should allow exactly one revalidated attempt"
    assert result.status is SourceStatus.UNAVAILABLE and adapter.calls == []


async def test_persistent_admission_timeout_stops_after_one_retry(accounts, monkeypatch):
    engine, factory = accounts
    adapter = ReadAdapter()
    instance = await reader(factory, adapter)
    gate = instance.runtime[adapter.source].account_admission
    begin = gate.factory.begin
    logged = Mock()
    monkeypatch.setattr("pullbox.services.metadata_account_admission.logger", logged)
    attempts = 0

    @asynccontextmanager
    async def stalled():
        nonlocal attempts
        attempts += 1
        async with begin() as session:
            await session.scalar(select(Account.id))
            await asyncio.Event().wait()
            yield session

    monkeypatch.setattr(gate.factory, "begin", stalled)
    result = await instance.series(adapter.source, "42")
    assert result.status is SourceStatus.UNAVAILABLE and result.retry_after_seconds == 5
    assert attempts == 2 and adapter.calls == []
    assert engine.pool.checkedout() == 0
    assert logged.debug.call_count == 1 and logged.warning.call_count == 1
    assert logged.warning.call_args.kwargs["failure_kind"] == "timeout"


async def test_cancelled_admission_does_not_retry_or_call_provider(accounts, monkeypatch):
    _, factory = accounts
    adapter = ReadAdapter()
    instance = await reader(factory, adapter)
    gate = instance.runtime[adapter.source].account_admission
    begin = gate.factory.begin
    entered = asyncio.Event()
    attempts = 0

    @asynccontextmanager
    async def stalled():
        nonlocal attempts
        attempts += 1
        async with begin() as session:
            entered.set()
            await asyncio.Event().wait()
            yield session

    monkeypatch.setattr(gate.factory, "begin", stalled)
    task = asyncio.create_task(instance.series(adapter.source, "42"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert attempts == 1 and adapter.calls == []


async def test_fresh_cached_metadata_remains_readable_without_bypassing_http_hold(accounts):
    from pullbox.services.metadata_read_cache import MetadataReadCache

    _, factory = accounts
    adapter = ReadAdapter()
    instance = await reader(factory, adapter)
    instance.read_cache = MetadataReadCache(factory)
    assert (await instance.series(adapter.source, "42")).status is SourceStatus.OK
    adapter.error = MetadataSourceError(SourceStatus.AUTHENTICATION_FAILED)
    await (await reader(factory, adapter)).series(adapter.source, "43")
    cached = await reader(factory, adapter)
    cached.read_cache = MetadataReadCache(factory)
    assert (await cached.series(adapter.source, "42")).status is SourceStatus.OK
    cached.revalidate_reads = True
    assert (await cached.series(adapter.source, "42")).status is SourceStatus.AUTHENTICATION_FAILED
    assert len(adapter.calls) == 2


async def test_admission_releases_database_before_io_and_has_bounded_query_cost(accounts):
    engine, factory = accounts
    adapter = ReadAdapter()
    instance = await reader(factory, adapter)
    original = adapter.series
    statements = []

    async def fetch(*args, **kwargs):
        assert engine.pool.checkedout() == 0, (
            "Account admission cannot hold a connection during HTTP"
        )
        return await original(*args, **kwargs)

    def record(*args):
        statements.append(args[2])

    adapter.series = fetch
    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert (await instance.series(adapter.source, "42")).status is SourceStatus.OK
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert len(statements) <= 10


async def test_local_sources_do_not_create_or_depend_on_account_state(accounts):
    _, factory = accounts
    local = Adapter(Source.COMICVINE_LOCAL)
    result = await (await reader(factory, local)).discover(
        SeriesDiscoveryQuery(query="Example", sources=[local.source])
    )
    assert len(result.results) == 1
    async with factory() as session:
        assert list(await session.scalars(select(Account))) == []


async def test_account_recheck_does_not_decrypt_a_feature_disabled_source(accounts, monkeypatch):
    from pullbox.services import metadata_sources

    _, factory = accounts
    hidden = encrypt_secret("feature-disabled-gcd-token")
    async with factory.begin() as session:
        await session.execute(
            update(MetadataSourceConfig)
            .where(
                MetadataSourceConfig.source == Source.GCD_API_V2.value,
            )
            .values(credential_secret=hidden)
        )
    adapter = ReadAdapter()
    instance = await reader(factory, adapter)
    decrypted = []
    original = metadata_sources.decrypt_secret

    def decrypt(value):
        decrypted.append(value)
        return original(value)

    monkeypatch.setattr(metadata_sources, "decrypt_secret", decrypt)
    assert (await instance.series(adapter.source, "42")).status is SourceStatus.OK
    assert hidden not in decrypted, "Account admission must preserve the GCD release flag"


async def test_account_schema_rejects_invalid_healthy_deadline(accounts):
    _, factory = accounts
    async with factory() as session:
        session.add(
            Account(
                source=Source.METRON_API.value,
                account_key="a" * 64,
                status=None,
                retry_at=datetime.now(UTC),
            )
        )
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()


async def test_account_migration_matches_model_and_preserves_library(identity_probe_db):
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from sqlalchemy import MetaData

    from pullbox.models import Base, Series
    from tests.integration.metadata_identity.test_production_migration import _revision

    engine, factory, _ = identity_probe_db
    async with factory.begin() as session:
        series = Series(title="Preserved account migration", sort_title="Preserved")
        session.add(series)
        await session.flush()
        identifier = series.id
    async with engine.begin() as connection:

        def migrate(sync):
            revision = _revision("w4q5r6s7t890_add_metadata_source_accounts", sync)
            revision.downgrade()
            revision.upgrade()
            _revision("x5r6s7t8u901_allow_metadata_authentication_probes", sync).upgrade()
            expected = MetaData()
            name = "metadata_source_accounts"
            Base.metadata.tables[name].to_metadata(expected)
            context = MigrationContext.configure(
                sync,
                opts={
                    "include_object": lambda obj, item, type_, reflected, compare_to: (
                        item == name if type_ == "table" else True
                    ),
                    "compare_server_default": True,
                },
            )
            assert compare_metadata(context, expected) == []

        await connection.run_sync(migrate)
    async with factory() as session:
        assert (await session.get(Series, identifier)).title == "Preserved account migration"
