"""API v2 review of existing transfers against disposable queues only."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from pullbox.models import Issue, IssueStatus
from pullbox.models.client import DownloadClientConfig
from pullbox.models.download import DownloadClientType as Client
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.indexer import IndexerConfig, IndexerType
from pullbox.providers.base import DownloadClientError, DownloadStatus
from pullbox.providers.download.sabnzbd import SABnzbdClient
from pullbox.services.blocklist_service import BlocklistReason, BlocklistService
from pullbox.services.submission_guard import is_submission_hold
from tests.integration.metadata_identity.test_api_v2_acquisition import call as call
from tests.integration.metadata_identity.test_api_v2_acquisition import sec_db as sec_db
from tests.integration.metadata_identity.test_whats_new_issue_state import add_file, prepare

pytest_plugins = ["conftest_security"]
TORRENTS = (Client.QBITTORRENT, Client.TRANSMISSION, Client.DELUGE)
HASH = "a" * 40
NZB = "SABnzbd_nzo_private"


def transfer(external_id, state="downloading"):
    return DownloadStatus(external_id, "Badrock 003", state, 0.5, 200, 10, 10, None)


@pytest.fixture
def remote(monkeypatch):
    client = SimpleNamespace(
        client_type="sabnzbd",
        add_reviewed_nzb=AsyncMock(return_value=NZB),
        get_recent_history=AsyncMock(return_value=[]),
        add_torrent=AsyncMock(return_value=HASH),
        get_queue=AsyncMock(return_value=[transfer(NZB)]),
        cancel_queued=AsyncMock(return_value=True),
        remove_download=AsyncMock(return_value=True),
    )

    async def register(db, registry, *, config_id):
        assert config_id == client.id
        registry.register_download_client(config_id, client)
        return []

    client.register = AsyncMock(side_effect=register)
    monkeypatch.setattr("pullbox.composition.providers.register_download_clients", client.register)
    return client


async def seed(db, tmp_path, remote, kind=Client.SABNZBD, state=DownloadState.FAILED):
    status = IssueStatus.WANTED if state == DownloadState.FAILED else IssueStatus.DOWNLOADING
    root, _, issue = await prepare(db, tmp_path, status=status)
    client = DownloadClientConfig(name="Offline", url="https://example.com", client_type=kind)
    db.add(client)
    await db.flush()
    remote.id, remote.client_type = client.id, kind.value
    external_id = HASH if kind.is_torrent else NZB
    remote.get_queue.return_value = [transfer(external_id)]
    row = DownloadHistory(
        issue_id=issue.id,
        title="Badrock 003",
        download_url="magnet:?xt=urn:btih:" + HASH
        if kind.is_torrent
        else "https://example.com/private-path",
        download_client=kind,
        download_client_config_id=client.id,
        state=state,
        external_id=external_id,
        retry_count=2,
        error_message="client-secret" if state == DownloadState.FAILED else None,
    )
    db.add(row)
    await db.flush()
    return root, issue, row


def path(row, step="preview"):
    return f"/downloads/{row.id}/{step}"


def approval(plan):
    return {"confirmation": plan["confirmation"], "confirm_" + plan["action"]: True}


async def test_scoped_review_only_and_exact_approval(call, sec_db, remote, tmp_path, sec_app):
    async with sec_db.begin() as db:
        _, _, row = await seed(db, tmp_path, remote)
    for step in ("preview", "confirm"):
        route = "/api/v2/downloads/{download_id}/" + step
        assert sec_app.openapi()["paths"][route]["post"]["x-required-scopes"] == [
            "read",
            "acquisition:write",
        ]
        assert "POST " + route not in (await call("/capabilities", key="read"))["operations"]
        await call(path(row, step), {}, key="read", status=403)
    for body in (
        {"action": "replace"},
        {"action": "retry", "title": "other"},
        {"action": "cancel", "delete_files": True},
    ):
        await call(path(row), body, status=422)
    await call("/downloads/99999/preview", {"action": "retry"}, status=404)
    plan = await call(path(row), {"action": "retry"})
    assert plan["download"] == await call(f"/downloads/{row.id}")
    assert plan["effect"] == "retry_once" and NZB not in str(plan)
    body = approval(plan)
    confirm = path(row, "confirm")
    await call(confirm, body, key="other", status=409)
    await call("/downloads/99999/confirm", body, status=409)
    await call(confirm, {"confirmation": plan["confirmation"], "confirm_cancel": True}, status=409)
    for change in (
        {"confirm_retry": False},
        {"confirm_retry": 1},
        {"confirm_cancel": True},
        {"replace": True},
        {"ids": [1, 2]},
    ):
        await call(confirm, body | change, status=422)
    remote.register.assert_not_called()
    del sec_app.state.transfer_reviews
    await call(confirm, body, status=409)
    remote.register.assert_not_called()


@pytest.mark.parametrize("kind", [Client.SABNZBD, Client.NZBGET, *TORRENTS])
async def test_retry_once_original_client_no_scheduled_replay(call, sec_db, remote, tmp_path, kind):
    async with sec_db.begin() as db:
        _, issue, row = await seed(db, tmp_path, remote, kind)
    plans = [await call(path(row), {"action": "retry"}) for _ in range(2)]
    remote.register.assert_not_called()
    result = await call(path(row, "confirm"), approval(plans[0]))
    assert result["state"] == "sent" and result["download_id"] == row.id
    for plan in plans:
        await call(path(row, "confirm"), approval(plan), status=409)
    (remote.add_torrent if kind.is_torrent else remote.add_reviewed_nzb).assert_awaited_once()
    async with sec_db() as db:
        saved = await db.get(DownloadHistory, row.id)
        assert saved.download_client_config_id == remote.id and saved.max_retries == 0
        assert saved.retry_count == 0 and saved.next_retry_at is None
        assert (await db.get(Issue, issue.id)).status == IssueStatus.DOWNLOADING


@pytest.mark.parametrize("uncertain", [True, False])
async def test_retry_timeout_or_refusal_never_resubmits(call, sec_db, remote, tmp_path, uncertain):
    async with sec_db.begin() as db:
        _, _, row = await seed(db, tmp_path, remote)
    remote.add_reviewed_nzb.side_effect = (
        TimeoutError("client-secret")
        if uncertain
        else DownloadClientError("client-secret", submission="refused")
    )
    first, other = [await call(path(row), {"action": "retry"}) for _ in range(2)]
    result = await call(path(row, "confirm"), approval(first), status=202 if uncertain else 502)
    if uncertain:
        assert result["state"] == "unconfirmed"
        for action in ("retry", "cancel"):
            await call(path(row), {"action": action}, status=409)
    await call(path(row, "confirm"), approval(other), status=409)
    remote.add_reviewed_nzb.assert_awaited_once()
    async with sec_db() as db:
        current = await db.get(DownloadHistory, row.id)
        assert is_submission_hold(current) == uncertain
        assert current.max_retries == 0 and current.next_retry_at is None


@pytest.mark.parametrize(
    "change",
    [
        "owned",
        "file",
        "manual_skip",
        "source",
        "client",
        "blocked",
        "restored",
        "processing",
        "retained",
        "replacement",
        "busy",
        "expired",
    ],
)
async def test_stale_retry_stops_before_handoff(
    call, sec_db, remote, tmp_path, change, monkeypatch
):
    async with sec_db.begin() as db:
        root, issue, row = await seed(db, tmp_path, remote)
    plan = await call(path(row), {"action": "retry"})
    async with sec_db.begin() as db:
        current = await db.get(DownloadHistory, row.id)
        target = await db.get(Issue, issue.id)
        if change == "owned":
            target.status = IssueStatus.OWNED
        elif change == "file":
            await add_file(db, root, target)
        elif change == "manual_skip":
            target.manual_skip = True
        elif change == "source":
            current.download_url += "?changed"
        elif change == "client":
            (await db.get(DownloadClientConfig, remote.id)).url += "/moved"
        elif change == "blocked":
            await BlocklistService.add_entry(db, row.title, BlocklistReason.MANUAL)
        elif change == "restored":
            current.submission_hold = {"restore_hold": True}
        elif change == "processing":
            current.post_processing_claim_token = "test"
        elif change == "retained":
            current.downloaded_path = "/private-path"
        elif change == "replacement":
            current.replace_existing_file = True
        elif change == "busy":
            db.add(
                DownloadHistory(
                    issue_id=issue.id,
                    download_client=Client.SABNZBD,
                    state=DownloadState.SENT,
                    title="Another",
                    download_url="other",
                )
            )
        else:
            monkeypatch.setattr("pullbox.services.api_acquisition.monotonic", lambda: float("inf"))
    await call(path(row, "confirm"), approval(plan), status=409)
    remote.add_reviewed_nzb.assert_not_awaited()


@pytest.mark.parametrize("kind", [Client.SABNZBD, *TORRENTS])
async def test_cancel_queue_only_and_keep_history(call, sec_db, remote, tmp_path, kind):
    async with sec_db.begin() as db:
        _, issue, row = await seed(db, tmp_path, remote, kind, DownloadState.DOWNLOADING)
    plan = await call(path(row), {"action": "cancel"})
    assert plan["effect"] == "cancel_transfer" and row.external_id not in str(plan)
    remote.register.assert_not_called()
    result = await call(path(row, "confirm"), approval(plan))
    assert result["state"] == "cancelled"
    await call(path(row, "confirm"), approval(plan), status=409)
    if kind.is_torrent:
        remote.remove_download.assert_awaited_once_with(HASH, delete_files=False)
    else:
        remote.cancel_queued.assert_awaited_once_with(NZB)
        remote.remove_download.assert_not_awaited()
    async with sec_db() as db:
        current = await db.get(DownloadHistory, row.id)
        assert (
            current.state == DownloadState.FAILED and current.error_message == "Cancelled by user"
        )
        assert (await db.get(Issue, issue.id)).status == IssueStatus.WANTED
    assert (await call("/downloads/history"))["items"][0]["cancelled"]
    await call(path(row), {"action": "retry"}, status=409)


async def test_cancel_scheduled_only_without_client(call, sec_db, remote, tmp_path):
    async with sec_db.begin() as db:
        _, _, row = await seed(db, tmp_path, remote, Client.NZBGET, DownloadState.RETRY_PENDING)
        row.next_retry_at = datetime.now(UTC) + timedelta(minutes=10)
    plan = await call(path(row), {"action": "cancel"})
    assert plan["effect"] == "stop_scheduled_retry"
    await call(path(row, "confirm"), approval(plan))
    remote.register.assert_not_called()
    async with sec_db() as db:
        saved = await db.get(DownloadHistory, row.id)
        assert saved.next_retry_at is None and saved.state == DownloadState.FAILED


@pytest.mark.parametrize(
    "scenario", ["missing", "ambiguous", "finished", "moved", "refused", "timeout"]
)
async def test_cancel_needs_exact_active_queue_and_positive_ack(
    call, sec_db, remote, tmp_path, scenario
):
    async with sec_db.begin() as db:
        _, issue, row = await seed(db, tmp_path, remote, state=DownloadState.SENT)
    plan = await call(path(row), {"action": "cancel"})
    if scenario == "missing":
        remote.get_queue.return_value = [transfer("other")]
    elif scenario == "ambiguous":
        remote.get_queue.return_value = [transfer(NZB)] * 2
    elif scenario == "finished":
        remote.get_queue.return_value = [transfer(NZB, "completed")]
    elif scenario == "moved":
        async with sec_db.begin() as db:
            (await db.get(DownloadHistory, row.id)).external_id = "SABnzbd_nzo_other"
    elif scenario == "refused":
        remote.cancel_queued.return_value = False
    else:
        remote.cancel_queued.side_effect = TimeoutError("client-secret")
    contacted = scenario in ("refused", "timeout")
    await call(path(row, "confirm"), approval(plan), status=503 if contacted else 409)
    assert remote.cancel_queued.await_count == int(contacted)
    remote.remove_download.assert_not_called()
    async with sec_db() as db:
        assert (await db.get(DownloadHistory, row.id)).state == DownloadState.SENT
        assert (await db.get(Issue, issue.id)).status == IssueStatus.DOWNLOADING


@pytest.mark.parametrize(
    "kind", [Client.DIRECT, Client.AIRDCPP, Client.NZBGET, Client.SABNZBD, Client.QBITTORRENT]
)
async def test_no_destructive_fallback_or_unverified_target(call, sec_db, remote, tmp_path, kind):
    async with sec_db.begin() as db:
        _, _, row = await seed(db, tmp_path, remote, kind, DownloadState.SENT)
        if kind == Client.SABNZBD:
            row.download_client_config_id = None
        if kind == Client.QBITTORRENT:
            row.external_id = "all"
    await call(path(row), {"action": "cancel"}, status=409)
    async with sec_db.begin() as db:
        (await db.get(DownloadHistory, row.id)).state = DownloadState.COMPLETED
    await call(path(row), {"action": "cancel"}, status=409)
    remote.register.assert_not_called()


async def test_late_poll_cannot_reopen_cancelled_download(call, sec_db, remote, tmp_path):
    from pullbox.tasks.download_monitor_apply import apply_monitor_updates

    async with sec_db.begin() as db:
        _, _, row = await seed(db, tmp_path, remote, state=DownloadState.DOWNLOADING)
    review = await call(path(row), {"action": "cancel"})
    await call(path(row, "confirm"), approval(review))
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


async def test_cancel_rechecks_after_client_lookup(call, sec_db, remote, tmp_path):
    async with sec_db.begin() as db:
        _, _, row = await seed(db, tmp_path, remote, state=DownloadState.DOWNLOADING)
    review = await call(path(row), {"action": "cancel"})

    async def finished():
        async with sec_db.begin() as db:
            (await db.get(DownloadHistory, row.id)).state = DownloadState.COMPLETED
        return [transfer(NZB)]

    remote.get_queue.side_effect = finished
    await call(path(row, "confirm"), approval(review), status=409)
    remote.cancel_queued.assert_not_called()
    async with sec_db() as db:
        assert (await db.get(DownloadHistory, row.id)).state == DownloadState.COMPLETED


async def test_active_save_directory_does_not_authorize_removing_files(
    call, sec_db, remote, tmp_path
):
    async with sec_db.begin() as db:
        _, _, row = await seed(db, tmp_path, remote, Client.TRANSMISSION, DownloadState.DOWNLOADING)
        row.downloaded_path = "/private-path"
    plan = await call(path(row), {"action": "cancel"})
    await call(path(row, "confirm"), approval(plan))
    remote.remove_download.assert_awaited_once_with(HASH, delete_files=False)
    async with sec_db() as db:
        assert (await db.get(DownloadHistory, row.id)).downloaded_path == "/private-path"


@pytest.mark.parametrize("changed", [False, True])
async def test_recheck_after_torrent_lookup(call, sec_db, remote, tmp_path, monkeypatch, changed):
    async with sec_db.begin() as db:
        _, issue, row = await seed(db, tmp_path, remote, Client.QBITTORRENT)
        source = IndexerConfig(
            name="Offline source",
            url="https://example.com",
            api_key="unused",
            indexer_type=IndexerType.TORZNAB,
        )
        db.add(source)
        await db.flush()
        row.indexer_id = source.id
        row.download_url = "https://example.com/private-path"

    async def descriptor(url, *, on_attempt):
        assert url == row.download_url
        if changed:
            async with sec_db.begin() as db:
                (await db.get(Issue, issue.id)).manual_skip = True
        return SimpleNamespace(magnet_url="magnet:?xt=urn:btih:" + HASH, content=None)

    lookup = AsyncMock(side_effect=descriptor)

    async def register(db, registry):
        registry.register_indexer(source.id, SimpleNamespace(fetch_torrent_descriptor=lookup))

    monkeypatch.setattr("pullbox.composition.providers.register_indexers", register)
    plan = await call(path(row), {"action": "retry"})
    lookup.assert_not_awaited()
    await call(path(row, "confirm"), approval(plan), status=409 if changed else 200)
    lookup.assert_awaited_once()
    assert remote.add_torrent.await_count == int(not changed)
    async with sec_db() as db:
        saved = await db.get(DownloadHistory, row.id)
        assert saved.state == (DownloadState.FAILED if changed else DownloadState.SENT)
        assert saved.submission_hold is None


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
