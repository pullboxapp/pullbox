"""Previously reviewed actions must not replay after public routes retire."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select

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
from pullbox.providers.download.sabnzbd import SABnzbdClient
from pullbox.services.direct_acquisition_planner_service import direct_route_identity
from pullbox.services.direct_download_history_adapter import sync_direct_download_history
from pullbox.tasks.direct_acquisition_task import DirectAcquisitionRunner
from tests.integration.metadata_identity.test_api_v2_foundation import sec_db as sec_db
from tests.integration.metadata_identity.test_whats_new_issue_state import prepare

NZB = "SABnzbd_nzo_private"

TITLE = "Badrock 003.cbz"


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


async def test_interrupted_one_use_download_never_replays(sec_db, tmp_path, runner):
    _, executor = runner
    async with sec_db.begin() as db:
        row, attempt, artifact = await direct(db, tmp_path, state="resolving")
        attempt.plan_snapshot = {**attempt.plan_snapshot, "reviewed_retry_once": True}
        attempt.max_retries = artifact.max_retries = row.max_retries = 0
    restarted = DirectAcquisitionRunner(sec_db, executor=executor)
    assert not await restarted.recover_and_dispatch()
    await restarted.wait_idle()
    executor.execute.assert_not_awaited()
    async with sec_db() as db:
        assert (await db.scalars(select(DownloadHistory.id))).all() == [row.id]
        saved = await db.get(DownloadHistory, row.id)
        assert saved.state == DownloadState.FAILED and saved.next_retry_at is None
        assert saved.max_retries == 0


async def test_late_poll_cannot_reopen_cancelled_download(sec_db, tmp_path):
    from pullbox.tasks.download_monitor_apply import apply_monitor_updates

    async with sec_db.begin() as db:
        _, _, issue = await prepare(db, tmp_path)
        row = DownloadHistory(
            issue_id=issue.id,
            title=TITLE,
            download_client=Client.SABNZBD,
            download_url="https://example.invalid/file",
            state=DownloadState.FAILED,
            error_message="Cancelled by user",
        )
        db.add(row)
    async with sec_db.begin() as db:
        published = AsyncMock()
        await apply_monitor_updates(
            db,
            [{"id": row.id, "state": DownloadState.DOWNLOADING}],
            first_active_observed_at={},
            clear_progress=Mock(),
            handle_download_failure=None,
            emit_download_lifecycle_summary=Mock(),
            event_logger=Mock(),
            publish_progress=published,
        )
        assert (await db.get(DownloadHistory, row.id)).state == DownloadState.FAILED
        published.assert_not_called()


async def test_sab_queue_removal_never_falls_back_to_history(monkeypatch):
    client = SABnzbdClient("https://example.com", "offline")
    request = AsyncMock(return_value={"status": True, "nzo_ids": [NZB]})
    monkeypatch.setattr(client, "_request", request)
    try:
        assert await client.cancel_queued(NZB)
        request.assert_awaited_once_with(
            {"mode": "queue", "name": "delete", "value": NZB, "del_files": "0"}
        )
        request.return_value = {"status": True, "nzo_ids": ["other"]}
        assert not await client.cancel_queued(NZB)
        assert request.await_count == 2
    finally:
        await client._client.aclose()
