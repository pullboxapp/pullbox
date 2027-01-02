"""Reviewed native transfers using disposable files, an offline runner and an inert DC queue."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import SecretStr
from sqlalchemy import select

from pullbox.models import Issue, IssueStatus
from pullbox.models.airdcpp import AirDcppAcquisition, AirDcppClientSettings
from pullbox.models.client import DownloadClientConfig
from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectArtifactAttempt,
    DirectArtifactHostKind,
    DirectArtifactRouteKind,
    DirectProviderConfig,
    DirectProviderState,
)
from pullbox.models.direct_acquisition import (
    DirectAcquisitionState as AttemptState,
)
from pullbox.models.direct_acquisition import (
    DirectArtifactFailureClass as Failure,
)
from pullbox.models.direct_acquisition import (
    DirectArtifactState as ArtifactState,
)
from pullbox.models.download import DownloadClientType as Client
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.providers.airdcpp.errors import AirDcppEntityNotFoundError
from pullbox.providers.airdcpp.supervisor import AirDcppSupervisorState
from pullbox.services.airdcpp_reconciliation import AirDcppReconciler
from pullbox.services.direct_acquisition_planner_service import direct_route_identity
from pullbox.services.direct_download_history_adapter import sync_direct_download_history
from pullbox.tasks.direct_acquisition_task import DirectAcquisitionRunner
from tests.integration.metadata_identity.test_api_v2_acquisition import call as call
from tests.integration.metadata_identity.test_api_v2_acquisition import sec_db as sec_db
from tests.integration.metadata_identity.test_api_v2_transfers import approval, path
from tests.integration.metadata_identity.test_whats_new_issue_state import prepare

pytest_plugins = ["conftest_security"]
TITLE = "Badrock 003.cbz"
TTH = "B" * 39


@pytest.fixture
def runner(sec_db, monkeypatch, tmp_path):
    executor = AsyncMock()
    instance = DirectAcquisitionRunner(sec_db, executor=executor)
    monkeypatch.setattr(
        "pullbox.tasks.direct_acquisition_task.get_direct_acquisition_runner", lambda: instance
    )
    monkeypatch.setattr("pullbox.config.get_settings", lambda: SimpleNamespace(data_dir=tmp_path))
    return instance, executor


async def direct(db, tmp_path, state="failed"):
    _, _, issue = await prepare(db, tmp_path)
    provider = DirectProviderConfig(
        provider_id="offline",
        display_name="Offline",
        endpoint="https://example.com",
        enabled=True,
        state=DirectProviderState.HEALTHY,
    )
    route = direct_route_identity("offline", "book", "comic", "mirror")
    now = datetime.now(UTC)
    due = now + timedelta(minutes=5) if state == "retry_pending" else None
    attempt = DirectAcquisitionAttempt(
        issue_id=issue.id,
        request_key="key",
        provider_config=provider,
        provider_identity="offline",
        provider_candidate_id="book",
        state=AttemptState(state),
        candidate_snapshot={"display_title": TITLE},
        requested_coverage={"issue_numbers": ["3"]},
        plan_revision=1,
        plan_snapshot={
            "schema_version": 1,
            "provider_identity": "offline",
            "provider_candidate_id": "book",
            "selected_artifact_identity": route,
            "artifacts": [
                {
                    "artifact_identity": route,
                    "eligible": True,
                    "route_kind": "direct",
                    "host_kind": "generic_https",
                    "expected_size": 42,
                }
            ],
            "coverage": {"complete": True, "requested": ["3"], "uncovered": []},
            "route_sources": [
                {"route_identity": route, "provider_artifact_id": "comic", "mirror_id": "mirror"}
            ],
        },
        failure_class=Failure.TRANSIENT_HOST,
        failure_code="host_timeout",
        next_retry_at=due,
        completed_at=now if state == "failed" else None,
    )
    artifact = DirectArtifactAttempt(
        acquisition_attempt=attempt,
        artifact_identity=route,
        sequence_no=0,
        is_selected=True,
        route_kind=DirectArtifactRouteKind.DIRECT,
        expected_size=42,
        host_kind=DirectArtifactHostKind.GENERIC_HTTPS,
        state=ArtifactState(state),
        failure_class=attempt.failure_class,
        failure_code=attempt.failure_code,
        next_retry_at=due,
        completed_at=attempt.completed_at,
    )
    db.add(attempt)
    await db.flush()
    history = await sync_direct_download_history(db, attempt, artifact, at=now)
    return history, attempt, artifact


async def test_direct_retry_is_one_dispatch_and_never_replayed(call, sec_db, tmp_path, runner):
    instance, executor = runner

    async def interrupted(db, *, acquisition_id, artifact_id, **kwargs):
        current = await db.get(DirectAcquisitionAttempt, acquisition_id)
        selected = await db.get(DirectArtifactAttempt, artifact_id)
        assert current.max_retries == selected.max_retries == 0
        current.state = AttemptState.RESOLVING
        selected.state = ArtifactState.RESOLVING
        await sync_direct_download_history(db, current, selected, at=datetime.now(UTC))
        await db.commit()

    executor.execute.side_effect = interrupted
    async with sec_db.begin() as db:
        row, attempt, artifact = await direct(db, tmp_path)
    first, other = [await call(path(row), {"action": "retry"}) for _ in range(2)]
    assert first["effect"] == "retry_once" and "route:" not in str(first)
    confirm = path(row, "confirm")
    await call(confirm, approval(first), key="other", status=409)
    executor.execute.assert_not_awaited()
    result = await call(confirm, approval(first))
    assert result["state"] == "sent"
    await instance.wait_idle()
    for plan in (first, other):
        await call(confirm, approval(plan), status=409)
    assert not await instance.dispatch_due_retries()
    restarted = DirectAcquisitionRunner(sec_db, executor=executor)
    assert not await restarted.recover_and_dispatch()
    await restarted.wait_idle()
    executor.execute.assert_awaited_once()
    assert executor.execute.await_args.kwargs["artifact_id"] == artifact.id
    assert executor.execute.await_args.kwargs["acquisition_id"] == attempt.id
    async with sec_db() as db:
        assert (await db.scalars(select(DownloadHistory.id))).all() == [row.id]
        saved = await db.get(DownloadHistory, row.id)
        assert saved.state == DownloadState.FAILED and saved.next_retry_at is None
        assert saved.max_retries == 0


@pytest.mark.parametrize("state", ["paused", "retry_pending"])
async def test_direct_local_stop_keeps_partial_and_history(call, sec_db, tmp_path, runner, state):
    instance, executor = runner
    partial = tmp_path / "payload.part"
    partial.write_bytes(b"retained")
    async with sec_db.begin() as db:
        row, attempt, artifact = await direct(db, tmp_path, state)
        artifact.bytes_transferred = 8
        artifact.quarantine_path = str(partial)
        (await db.get(Issue, row.issue_id)).manual_skip = True
    plan = await call(path(row), {"action": "cancel"})
    assert plan["effect"] == ("stop_paused_direct" if state == "paused" else "stop_scheduled_retry")
    result = await call(path(row, "confirm"), approval(plan))
    assert result["state"] == "cancelled"
    assert not await instance.dispatch_due_retries(now=datetime.now(UTC) + timedelta(days=1))
    assert not executor.mock_calls and partial.read_bytes() == b"retained"
    async with sec_db() as db:
        saved = await db.get(DirectArtifactAttempt, artifact.id)
        assert saved.state == ArtifactState.CANCELLED and saved.next_retry_at is None
        assert saved.bytes_transferred == 8 and saved.quarantine_path == str(partial)
        assert (await db.get(DirectAcquisitionAttempt, attempt.id)).state == AttemptState.CANCELLED
        assert (await db.get(DownloadHistory, row.id)).cancelled
        assert (await db.get(Issue, row.issue_id)).status == IssueStatus.SKIPPED


@pytest.mark.parametrize(
    "change", ["route", "partial", "safety", "owned", "provider", "duplicate", "blocked", "disk"]
)
async def test_direct_rechecks_evidence(call, sec_db, tmp_path, runner, change):
    from pullbox.services.blocklist_service import BlocklistService

    async with sec_db.begin() as db:
        row, attempt, artifact = await direct(db, tmp_path)
    plan = await call(path(row), {"action": "retry"})
    async with sec_db.begin() as db:
        current = await db.get(DirectAcquisitionAttempt, attempt.id)
        if change == "route":
            current.plan_snapshot = dict(current.plan_snapshot, route_sources=[])
        elif change == "partial":
            current.artifact_attempts[0].bytes_transferred = 1
        elif change == "safety":
            current.failure_class = Failure.SAFETY
        elif change == "owned":
            (await db.get(Issue, row.issue_id)).status = IssueStatus.OWNED
        elif change == "provider":
            (await db.get(DirectProviderConfig, attempt.provider_config_id)).enabled = False
        elif change == "duplicate":
            db.add(
                DownloadHistory(
                    issue_id=row.issue_id,
                    title=TITLE,
                    download_url=row.download_url,
                    download_client=Client.DIRECT,
                    state=DownloadState.FAILED,
                )
            )
        elif change == "blocked":
            await BlocklistService.add_direct_artifact_entry(
                db,
                TITLE,
                route_identity=artifact.artifact_identity,
                artifact_host="generic_https",
                issue_id=row.issue_id,
                series_id=None,
                error_message=None,
            )
        else:
            folder = (
                tmp_path
                / "direct-downloads"
                / "quarantine"
                / f"attempt-{attempt.id}"
                / f"artifact-{artifact.id}"
            )
            folder.mkdir(parents=True)
            (folder / "payload.part").write_bytes(b"retained")
    await call(path(row, "confirm"), approval(plan), status=409)
    await call(path(row), {"action": "retry"}, status=409)
    assert not runner[1].mock_calls


@pytest.fixture
def air(monkeypatch):
    api = AsyncMock()
    api.get_queue_bundle.side_effect = AirDcppEntityNotFoundError()
    api.get_queue_files_by_tth.return_value = []
    api.create_file_bundle.return_value = SimpleNamespace(id=102, merged=False)
    registry = {}
    monkeypatch.setattr(
        "pullbox.composition.airdcpp.get_airdcpp_supervisor_registry", lambda: registry
    )
    return api, registry


async def dc(db, tmp_path, air, *, scheduled=False):
    _, _, issue = await prepare(db, tmp_path, status=IssueStatus.DOWNLOADING)
    config = DownloadClientConfig(
        name="Offline", client_type=Client.AIRDCPP, url="https://example.com", username="offline"
    )
    db.add(config)
    await db.flush()
    db.add(AirDcppClientSettings(client_config_id=config.id, queue_priority=3))
    identity = f"airdcpp:{config.id}"
    air[1][config.id] = SimpleNamespace(
        state=AirDcppSupervisorState.READY,
        api_client=air[0],
        config=SimpleNamespace(
            config_id=config.id,
            client_identity=identity,
            base_url=config.url,
            username=config.username,
            enabled=True,
        ),
    )
    now = datetime.now(UTC)
    due = now + timedelta(minutes=5) if scheduled else None
    row = DownloadHistory(
        issue_id=issue.id,
        title=TITLE,
        download_url="airdcpp://intent/request",
        download_client=Client.AIRDCPP,
        download_client_config_id=config.id,
        file_size=42,
        state=DownloadState.RETRY_PENDING if scheduled else DownloadState.FAILED,
        external_id=None if scheduled else identity + ":bundle:101",
        next_retry_at=due,
        completed_at=None if scheduled else now,
    )
    acq = AirDcppAcquisition(
        download_history=row,
        request_key="request",
        client_config_id=config.id,
        client_identity=identity,
        tth=TTH,
        size_bytes=42,
        original_name=TITLE,
        bundle_id=None if scheduled else 101,
        client_state="reconcile_pending" if scheduled else "missing",
        reconciliation_error="rate_limited" if scheduled else "external_bundle_missing",
        next_retry_at=due,
        route_snapshot={"version": 1, "result_kind": "file", "queue_priority": 3},
    )
    db.add(acq)
    await db.flush()
    return row, acq


async def test_airdc_only_retry_proven_absent_bundle(call, sec_db, tmp_path, air):
    api, _ = air
    async with sec_db.begin() as db:
        row, acq = await dc(db, tmp_path, air)
    first, other = [await call(path(row), {"action": "retry"}) for _ in range(2)]
    assert not api.mock_calls and TTH not in str(first)
    assert first["effect"] == "recreate_missing_bundle"
    result = await call(path(row, "confirm"), approval(first))
    assert result["state"] == "sent"
    await call(path(row, "confirm"), approval(other), status=409)
    api.get_queue_bundle.assert_awaited_once_with(101)
    api.get_queue_files_by_tth.assert_awaited_once_with(TTH)
    api.create_file_bundle.assert_awaited_once_with(tth=TTH, size=42, target_name=TITLE, priority=3)
    api.remove_queue_bundle.assert_not_awaited()
    async with sec_db() as db:
        saved = await db.get(AirDcppAcquisition, acq.id)
        assert saved.bundle_id == 102 and saved.client_state == "source_search_pending"
        current = await db.get(DownloadHistory, row.id)
        assert (
            current.state == DownloadState.SENT
            and current.external_id == f"{acq.client_identity}:bundle:102"
        )
        assert current.completed_at is None and current.max_retries == 0


async def test_dc_stop_local_only_if_no_transfer(call, sec_db, tmp_path, air):
    api, _ = air
    async with sec_db.begin() as db:
        row, acq = await dc(db, tmp_path, air, scheduled=True)
    plan = await call(path(row), {"action": "cancel"})
    assert plan["effect"] == "stop_scheduled_retry" and not api.mock_calls
    await call(path(row, "confirm"), approval(plan))
    api.get_queue_files_by_tth.assert_awaited_once_with(TTH)
    api.remove_queue_bundle.assert_not_called()
    api.create_file_bundle.assert_not_called()
    async with sec_db() as db:
        saved = await db.get(AirDcppAcquisition, acq.id)
        assert saved.client_state == "cancelled" and saved.next_retry_at is None
        assert (await db.get(DownloadHistory, row.id)).cancelled
        assert (await db.get(Issue, row.issue_id)).status == IssueStatus.WANTED


@pytest.mark.parametrize(
    "change", ["bundle", "hash", "offline", "changed", "shared", "partial", "unconfirmed", "moved"]
)
async def test_airdc_refuses_unsafe_actions(call, sec_db, tmp_path, air, change):
    api, registry = air
    async with sec_db.begin() as db:
        row, acq = await dc(db, tmp_path, air)
    plan = await call(path(row), {"action": "retry"})
    code = 409
    if change == "bundle":
        api.get_queue_bundle.side_effect = None
    elif change == "hash":
        api.get_queue_files_by_tth.return_value = [object()]
    elif change == "offline":
        registry.clear()
        code = 503
    elif change == "moved":

        async def moved(tth):
            async with sec_db.begin() as db:
                (await db.get(AirDcppAcquisition, acq.id)).original_name = "other.cbz"
            return []

        api.get_queue_files_by_tth.side_effect = moved
    else:
        async with sec_db.begin() as db:
            saved = await db.get(AirDcppAcquisition, acq.id)
            if change == "changed":
                saved.tth = "A" * 39
            elif change == "shared":
                duplicate = DownloadHistory(
                    issue_id=row.issue_id,
                    title=TITLE,
                    download_url="airdcpp://intent/other",
                    download_client=Client.AIRDCPP,
                    state=DownloadState.FAILED,
                )
                db.add(
                    AirDcppAcquisition(
                        download_history=duplicate,
                        client_config_id=acq.client_config_id,
                        request_key="other",
                        client_identity=acq.client_identity,
                        tth=TTH,
                        size_bytes=42,
                        original_name=TITLE,
                    )
                )
            elif change == "unconfirmed":
                saved.client_state = "recovery_required"
            else:
                saved.route_snapshot = {**saved.route_snapshot, "queue": {"downloaded_bytes": 1}}
    await call(path(row, "confirm"), approval(plan), status=code)
    api.create_file_bundle.assert_not_called()
    api.remove_queue_bundle.assert_not_called()


@pytest.mark.parametrize("outcome", ["missing", "merged", "found"])
async def test_dc_uncertain_retry_is_never_resent(call, sec_db, tmp_path, air, outcome):
    api, _ = air
    async with sec_db.begin() as db:
        row, acq = await dc(db, tmp_path, air)
    first, other = [await call(path(row), {"action": "retry"}) for _ in range(2)]
    if outcome == "merged":
        api.create_file_bundle.return_value = SimpleNamespace(id=102, merged=True)
    else:
        api.create_file_bundle.side_effect = TimeoutError("client-secret")
    result = await call(path(row, "confirm"), approval(first), status=202)
    assert result["state"] == "unconfirmed"
    pending = await call(f"/downloads/{row.id}")
    assert pending["recovery"]["label"] == "Checking AirDC++"
    await call(path(row, "confirm"), approval(other), status=409)
    async with sec_db.begin() as db:
        saved = await db.get(AirDcppAcquisition, acq.id)
        assert saved.bundle_id is None and saved.client_state == "recovery_check_pending"
        saved.next_retry_at = datetime.now(UTC) - timedelta(minutes=1)
    api.get_queue_bundles.return_value = []
    if outcome == "found":
        api.get_queue_files_by_tth.return_value = [
            SimpleNamespace(
                tth=TTH,
                size=42,
                target=SecretStr("/private-path/" + TITLE),
                status=SimpleNamespace(id="queued"),
                bundle_id=104,
            )
        ]
    await AirDcppReconciler(sec_db).reconcile_client(acq.client_config_id, api)
    async with sec_db() as db:
        saved = await db.get(AirDcppAcquisition, acq.id)
        if outcome == "found":
            assert saved.client_state == "queued" and saved.bundle_id == 104
            assert (await call(f"/downloads/{row.id}"))["recovery"] is None
        else:
            assert saved.client_state == "recovery_required"
    api.create_file_bundle.assert_awaited_once()
    api.remove_queue_bundle.assert_not_called()


async def test_dc_changed_during_handoff_never_overwrites_or_removes(call, sec_db, tmp_path, air):
    api, _ = air
    async with sec_db.begin() as db:
        row, acq = await dc(db, tmp_path, air)
    plan = await call(path(row), {"action": "retry"})

    async def moved(**kwargs):
        async with sec_db.begin() as db:
            saved = await db.get(AirDcppAcquisition, acq.id)
            assert saved.client_state == "recovery_check_pending" and saved.bundle_id is None
            saved.client_state = "cancelled"
            saved.next_retry_at = None
            changed = await db.get(DownloadHistory, row.id)
            changed.state = DownloadState.FAILED
            changed.error_message = "Cancelled by user"
        return SimpleNamespace(id=102, merged=False)

    api.create_file_bundle.side_effect = moved
    await call(path(row, "confirm"), approval(plan), status=202)
    async with sec_db() as db:
        assert (await db.get(DownloadHistory, row.id)).cancelled
        assert (await db.get(AirDcppAcquisition, acq.id)).bundle_id is None
    api.create_file_bundle.assert_awaited_once()
    api.remove_queue_bundle.assert_not_called()


async def test_direct_stale_coverage_is_not_a_verified_route(call, sec_db, tmp_path, runner):
    async with sec_db.begin() as db:
        row, attempt, _ = await direct(db, tmp_path)
        attempt.requested_coverage = {"issue_numbers": ["4"]}
        attempt.plan_snapshot = dict(
            attempt.plan_snapshot, coverage={"complete": True, "requested": ["4"], "uncovered": []}
        )
    await call(path(row), {"action": "retry"}, status=409)
    assert not runner[1].mock_calls


async def test_direct_stop_refuses_a_worker_still_in_flight(call, sec_db, tmp_path, runner):
    instance, executor = runner
    active, release = asyncio.Event(), asyncio.Event()

    async def finishing(*args, **kwargs):
        active.set()
        await release.wait()

    executor.execute.side_effect = finishing
    async with sec_db.begin() as db:
        row, attempt, artifact = await direct(db, tmp_path, "paused")
    await instance.dispatch(attempt.id, artifact.id)
    try:
        await asyncio.wait_for(active.wait(), timeout=5)
        review = await call(path(row), {"action": "cancel"})
        await call(path(row, "confirm"), approval(review), status=409)
        executor.cancel.assert_not_called()
        assert not executor.execute.await_args.kwargs["cancel_event"].is_set()
        async with sec_db() as db:
            assert (await db.get(DownloadHistory, row.id)).state == DownloadState.PAUSED
    finally:
        release.set()
        await instance.wait_idle()


async def test_dc_second_approval_during_send_cannot_submit(call, sec_db, tmp_path, air):
    api, _ = air
    async with sec_db.begin() as db:
        row, _ = await dc(db, tmp_path, air)
    first, second = [await call(path(row), {"action": "retry"}) for _ in range(2)]

    async def sending(**kwargs):
        await call(path(row, "confirm"), approval(second), status=409)
        return SimpleNamespace(id=102, merged=False)

    api.create_file_bundle.side_effect = sending
    result = await call(path(row, "confirm"), approval(first))
    assert result["state"] == "sent"
    api.create_file_bundle.assert_awaited_once()
    api.remove_queue_bundle.assert_not_called()


@pytest.mark.parametrize("change", ["due", "ambiguous", "active", "remote"])
async def test_dc_stop_never_removes_remote_or_unconfirmed_queue(
    call, sec_db, tmp_path, air, change
):
    api, _ = air
    async with sec_db.begin() as db:
        row, acq = await dc(db, tmp_path, air, scheduled=True)
        if change == "due":
            row.next_retry_at = acq.next_retry_at = datetime.now(UTC) - timedelta(seconds=1)
        elif change == "ambiguous":
            acq.reconciliation_error = "queue_outcome_ambiguous"
        elif change == "active":
            acq.bundle_id = 101
            row.external_id = f"{acq.client_identity}:bundle:101"
            row.state = DownloadState.DOWNLOADING
    if change == "remote":
        review = await call(path(row), {"action": "cancel"})
        api.get_queue_files_by_tth.return_value = [object()]
        await call(path(row, "confirm"), approval(review), status=409)
    else:
        await call(path(row), {"action": "cancel"}, status=409)
    api.create_file_bundle.assert_not_called()
    api.remove_queue_bundle.assert_not_called()
    async with sec_db() as db:
        assert not (await db.get(DownloadHistory, row.id)).cancelled
