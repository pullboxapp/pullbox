"""Only a verified existing client job may resolve an uncertain submission."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Literal
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.core.events import EventBus
from pullbox.core.exceptions import ValidationError
from pullbox.core.torrent_metadata import torrent_info_hashes
from pullbox.models.client import DownloadClientConfig
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.indexer import IndexerConfig, IndexerType
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.pending_match import PendingMatch
from pullbox.models.series import Series
from pullbox.providers.base import (
    DownloadClientError,
    DownloadStatus,
    ProviderRegistry,
    ReleaseResult,
)
from pullbox.services.download_service import DownloadService
from pullbox.services.intervention_policy import InterventionSubmissionError
from pullbox.services.intervention_service import InterventionService
from pullbox.services.submission_reconciliation import held_submissions, reconcile_submissions
from pullbox.tasks import download_task
from tests.fixtures.metadata_identity_persistence import IdentityProbeDatabase

TITLE = "Example 001"
HASH = "a" * 40
DESCRIPTOR = b"d4:infod4:name3:abcee"


def job(identity: str, title: str = TITLE, state: str = "downloading") -> DownloadStatus:
    return DownloadStatus(identity, title, state, 0.4, 500, None, None, None)


@pytest.fixture
async def harness(
    identity_probe_db: IdentityProbeDatabase, monkeypatch: pytest.MonkeyPatch
) -> SimpleNamespace:
    _, factory, _ = identity_probe_db
    registry = ProviderRegistry()
    indexer = AsyncMock()
    indexer.fetch_torrent_descriptor.return_value = SimpleNamespace(
        content=DESCRIPTOR, magnet_url=None
    )
    registry.register_indexer(1, indexer)
    service = DownloadService(registry, EventBus())
    monkeypatch.setattr(download_task, "get_session_factory", lambda: factory)
    monkeypatch.setattr(download_task, "_build_download_registry", AsyncMock(return_value=registry))
    monkeypatch.setattr(download_task, "_process_direct_retry_pending", AsyncMock(return_value=0))
    monkeypatch.setattr(download_task, "_last_recovery_check", 0)
    async with factory.begin() as session:
        session.add(Series(id=1, title="Example", sort_title="example"))
        session.add(
            IndexerConfig(
                id=1,
                name="Test",
                url="https://example.invalid",
                indexer_type=IndexerType.TORZNAB,
                api_key="fixture",
            )
        )

    async def submit(
        kind: str = "qbittorrent", *, descriptor: bool = False, empty_id: bool = False
    ) -> AsyncMock:
        client = AsyncMock(client_type=kind)
        if empty_id:
            client.add_torrent.return_value = None
        else:
            client.add_torrent.side_effect = TimeoutError("private-data")
        client.add_torrent_data.side_effect = TimeoutError("private-data")
        client.get_queue.return_value = []
        registry.register_download_client(1, client)
        async with factory.begin() as session:
            session.add(
                DownloadClientConfig(
                    id=1,
                    name="First",
                    client_type=DownloadClientType(kind),
                    url="http://localhost:12345",
                )
            )
            session.add(Issue(id=1, series_id=1, issue_number=1, status=IssueStatus.WANTED))
            await session.flush()
            session.add(
                PendingMatch(
                    id=1,
                    issue_id=1,
                    indexer_id=1,
                    release_title=TITLE,
                    is_torrent=True,
                    confidence="medium",
                    file_size=500,
                    download_url="https://indexer.invalid/torrent"
                    if descriptor
                    else f"magnet:?xt=urn:btih:{HASH}",
                    match_details={"comparison": "saved"},
                )
            )
        async with factory() as session:
            with pytest.raises(InterventionSubmissionError):
                await InterventionService(service).approve_match(session, 1)
        return client

    return SimpleNamespace(
        factory=factory, registry=registry, submit=submit, indexer=indexer, service=service
    )


@pytest.mark.parametrize("kind", ["transmission", "deluge", "qbittorrent"])
@pytest.mark.parametrize("descriptor", [True, False])
async def test_monitor_reconnects_exact_identity_once_on_original_client(
    harness: SimpleNamespace, kind: str, descriptor: bool
) -> None:
    client = await harness.submit(kind, descriptor=descriptor)
    identity = min(torrent_info_hashes(DESCRIPTOR), key=len) if descriptor else HASH
    client.get_queue.return_value = [job("b" * 40), job(identity, title="Renamed")]
    client.get_download_status.return_value = job(identity)
    other = AsyncMock(client_type=kind)
    harness.registry.register_download_client(2, other, priority=1)
    await download_task.monitor_downloads()
    async with harness.factory() as session:
        row = (await session.scalars(select(DownloadHistory))).one()
        assert row.external_id == identity
        assert row.state == DownloadState.SENT and row.sent_at and not row.error_message
        assert not row.next_retry_at and row.max_retries == 0
        assert (await session.get_one(Issue, 1)).status == IssueStatus.DOWNLOADING
        review = await session.get_one(PendingMatch, 1)
        assert review.status == "approved" and review.resolved_at and review.resolved_by == "system"
        assert review.match_details == {"comparison": "saved"}
    await download_task.monitor_downloads()
    client.get_download_status.assert_awaited_once_with(identity)
    other.get_queue.assert_not_awaited()
    other.get_download_status.assert_not_awaited()
    assert client.add_torrent.await_count + client.add_torrent_data.await_count == 1
    assert harness.indexer.fetch_torrent_descriptor.await_count == int(descriptor)


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "same-title",
        "failed",
        "offline",
        "disabled",
        "changed",
        "owned",
        "cancelled",
        "taken",
        "multiple",
        "no-ack",
    ],
)
async def test_inconclusive_or_stale_transfer_stays_reserved_without_resubmission(
    harness: SimpleNamespace, case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = await harness.submit(descriptor=case == "multiple", empty_id=case == "no-ack")
    client.get_queue.return_value = [job(HASH)]
    if case == "missing":
        client.get_queue.return_value = []
    if case in ("same-title", "no-ack"):
        client.get_queue.return_value = [job("b" * 40)]
    if case == "failed":
        client.get_queue.return_value = [job(HASH, state="failed")]
    if case == "offline":
        client.get_queue.side_effect = TimeoutError("private")
    if case == "multiple":
        client.get_queue.return_value = [job(key) for key in torrent_info_hashes(DESCRIPTOR)]
    if case in ("owned", "changed", "cancelled", "taken", "disabled"):

        async def mutate() -> list[DownloadStatus]:
            async with harness.factory.begin() as session:
                if case == "owned":
                    (await session.get_one(Issue, 1)).status = IssueStatus.OWNED
                elif case == "changed":
                    (await session.get_one(PendingMatch, 1)).release_title = "Other"
                elif case == "cancelled":
                    (await session.get_one(DownloadHistory, 1)).state = DownloadState.FAILED
                elif case == "disabled":
                    (await session.get_one(DownloadClientConfig, 1)).enabled = False
                else:
                    session.add(
                        DownloadHistory(
                            issue_id=1,
                            download_client=DownloadClientType.QBITTORRENT,
                            download_client_config_id=1,
                            title="Other",
                            download_url="other",
                            external_id=HASH,
                            state=DownloadState.IMPORTED,
                        )
                    )
            return [job(HASH)]

        client.get_queue.side_effect = mutate
    await download_task.monitor_downloads()
    monkeypatch.setattr(download_task, "_last_recovery_check", 0)
    if case == "multiple":
        client.get_queue.return_value = client.get_queue.return_value[:1]
    if case in ("multiple", "offline", "missing", "same-title", "no-ack"):
        await download_task.monitor_downloads()
    async with harness.factory() as session:
        row = await session.get_one(DownloadHistory, 1)
        assert row.external_id is None and row.next_retry_at is None
        assert row.state == (DownloadState.FAILED if case == "cancelled" else DownloadState.QUEUED)
        assert (await session.get_one(PendingMatch, 1)).status == "pending"
    assert client.add_torrent.await_count + client.add_torrent_data.await_count == 1
    client.find_torrent_by_title.assert_not_awaited()
    client.remove_download.assert_not_awaited()


async def test_old_hold_can_be_reviewed_but_is_never_retried_or_expired(
    harness: SimpleNamespace,
) -> None:
    from pullbox.core.exceptions import ValidationError
    from pullbox.services.submission_reconciliation import held_submissions

    client = await harness.submit()
    client.get_queue.return_value = [job(HASH)]
    old = datetime.now(UTC) - timedelta(days=45)
    async with harness.factory.begin() as session:
        (await session.get_one(DownloadHistory, 1)).created_at = old
        (await session.get_one(PendingMatch, 1)).created_at = old
    await download_task.monitor_downloads()
    async with harness.factory.begin() as session:
        assert await InterventionService().expire_stale(session) == 0
        assert len(await held_submissions(session, 1)) == 1
        with pytest.raises(ValidationError):
            await harness.service.retry_download(session, 1)
    client.get_queue.assert_not_awaited()
    client.add_torrent.assert_awaited_once()


async def test_two_holds_for_one_torrent_are_never_arbitrarily_assigned(
    harness: SimpleNamespace,
) -> None:
    client = await harness.submit()
    async with harness.factory.begin() as session:
        session.add(Issue(id=2, series_id=1, issue_number=2, status=IssueStatus.WANTED))
        await session.flush()
        session.add(
            PendingMatch(
                id=2,
                issue_id=2,
                indexer_id=1,
                release_title="Other",
                is_torrent=True,
                confidence="medium",
                file_size=500,
                download_url=f"magnet:?xt=urn:btih:{HASH}",
                match_details={},
            )
        )
    async with harness.factory() as session:
        with pytest.raises(InterventionSubmissionError):
            await InterventionService(harness.service).approve_match(session, 2)
    client.get_queue.return_value = [job(HASH)]
    await download_task.monitor_downloads()
    async with harness.factory() as session:
        rows = (await session.scalars(select(DownloadHistory))).all()
        assert len(rows) == 2 and all(row.state == DownloadState.QUEUED for row in rows)
        for review in await session.scalars(select(PendingMatch)):
            assert review.match_details["submission_hold"]["manual"] is True
    client.get_queue.assert_awaited_once()
    assert client.add_torrent.await_count == 2


async def _unreviewed_client(harness: SimpleNamespace, kind: str) -> AsyncMock:
    client = AsyncMock(client_type=kind)
    client.add_nzb.side_effect = TimeoutError("private-data")
    client.add_torrent_data.side_effect = TimeoutError("private-data")
    client.add_reviewed_nzb = AsyncMock(side_effect=TimeoutError("private-data"))
    client.get_recent_history = AsyncMock(return_value=[])
    client.get_queue.return_value = []
    harness.registry.register_download_client(1, client)
    async with harness.factory.begin() as session:
        session.add(
            DownloadClientConfig(
                id=1,
                name="Original",
                client_type=DownloadClientType(kind),
                url="http://localhost:12345",
            )
        )
        session.add(Issue(id=1, series_id=1, issue_number=1, status=IssueStatus.WANTED))
    return client


def _release(torrent: bool) -> ReleaseResult:
    return ReleaseResult(
        title=TITLE,
        indexer_name="Example",
        indexer_id=1,
        download_url="https://example.invalid/release?key=private",
        size_bytes=500,
        is_torrent=torrent,
        age_days=None,
        seeders=None,
        leechers=None,
        grabs=None,
    )


@pytest.mark.parametrize("path", ["search", "manual", "retry", "scheduled"])
@pytest.mark.parametrize("kind", ["sabnzbd", "nzbget", "qbittorrent"])
async def test_non_review_handoffs_reserve_and_reconnect_once(
    harness: SimpleNamespace, path: str, kind: str
) -> None:
    client = await _unreviewed_client(harness, kind)
    release = _release(kind == "qbittorrent")
    async with harness.factory() as session:
        if path == "search":
            row = await harness.service.send_to_client(session, release, 1)
        elif path == "manual":
            row = await harness.service.grab_release(
                session, 1, release.download_url, TITLE, "Example", release.is_torrent, 500, 1
            )
        else:
            (await session.get_one(Issue, 1)).status = IssueStatus.DOWNLOADING
            session.add(
                DownloadHistory(
                    id=1,
                    issue_id=1,
                    indexer_id=1,
                    title=TITLE,
                    download_client=DownloadClientType(kind),
                    download_url=release.download_url,
                    external_id="old",
                    file_size=500,
                    created_at=datetime.now(UTC) - timedelta(days=90),
                    download_client_config_id=1,
                    next_retry_at=datetime.now(UTC) - timedelta(minutes=1),
                    retry_count=1,
                    state=DownloadState.RETRY_PENDING
                    if path == "scheduled"
                    else DownloadState.FAILED,
                )
            )
            await session.commit()
            retry = (
                harness.service.retry_download
                if path == "scheduled"
                else harness.service.manual_retry
            )
            row = await retry(session, 1)
        await session.commit()
        assert row.state == DownloadState.QUEUED and not row.external_id
        assert row.next_retry_at is None and row.max_retries == 0
        assert "private" not in str(row.error_message)
    async with harness.factory() as session:
        assert (await session.scalar(select(PendingMatch))) is None
        assert len(await held_submissions(session)) == 1
        with pytest.raises(ValidationError):
            await harness.service.manual_retry(session, 1)
        with pytest.raises(ValidationError):
            await harness.service.retry_download(session, 1)
        with pytest.raises(ValidationError, match="Downloads"):
            await harness.service.send_to_client(session, release, 1)
    assert await reconcile_submissions(harness.factory, harness.registry) == 0
    if release.is_torrent:
        identity = min(torrent_info_hashes(DESCRIPTOR), key=len)
        client.get_queue.return_value = [job(identity, title="Renamed")]
    else:
        identity = "78"
        reference = client.add_reviewed_nzb.await_args.args[2]
        client.get_recent_history.return_value = [
            job("92"),
            replace(job(identity, "Renamed", "completed"), submission_reference=reference),
        ]
    assert await reconcile_submissions(harness.factory, harness.registry) == 1
    assert await reconcile_submissions(harness.factory, harness.registry) == 0
    async with harness.factory() as session:
        row = (await session.scalars(select(DownloadHistory))).one()
        assert row.state == DownloadState.SENT and row.external_id == identity
        assert row.sent_at > datetime.now(UTC) - timedelta(minutes=5)
        assert not row.error_message and row.submission_hold is None and row.max_retries == 0
        assert (await session.get_one(Issue, 1)).status == IssueStatus.DOWNLOADING
    client.add_nzb.assert_not_awaited()
    assert client.add_reviewed_nzb.await_count + client.add_torrent_data.await_count == 1


async def test_interruption_after_handoff_leaves_durable_reservation(
    harness: SimpleNamespace,
) -> None:
    from pullbox.services.submission_guard import held_download_id

    client = await _unreviewed_client(harness, "sabnzbd")
    client.add_reviewed_nzb.side_effect = asyncio.CancelledError()
    client.add_nzb.side_effect = asyncio.CancelledError()
    async with harness.factory() as session:
        with pytest.raises(asyncio.CancelledError):
            await harness.service.send_to_client(session, _release(False), 1)
    async with harness.factory.begin() as session:
        assert await held_download_id(session, 1) == 1
        row = await session.get_one(DownloadHistory, 1)
        row.submission_hold = {
            **(row.submission_hold or {}),
            "started": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        }
    async with harness.factory() as session:
        assert len(await held_submissions(session)) == 1


async def test_slow_reply_does_not_offer_a_hold_or_allow_another_add(
    harness: SimpleNamespace,
) -> None:
    from fastapi import HTTPException

    from pullbox.api.v1.downloads import cancel_download
    from pullbox.ui.downloads_routes import build_download_queue_row_view

    client = await _unreviewed_client(harness, "sabnzbd")

    async def delayed(*args: object) -> str:
        async with harness.factory() as other:
            row = await other.get_one(DownloadHistory, 1)
            view = build_download_queue_row_view(row, None, None)
            assert not view.submission_hold and view.primary_phase == "Sending to client"
            with pytest.raises(HTTPException) as conflict:
                await cancel_download(1, AsyncMock(), other, hold_only=True)
            assert conflict.value.status_code == 409
            with pytest.raises(ValidationError, match="Downloads"):
                await harness.service.send_to_client(other, _release(False), 1)
        return "accepted"

    client.add_reviewed_nzb.side_effect = delayed
    async with harness.factory() as session:
        result = await harness.service.send_to_client(session, _release(False), 1)
        await session.commit()
        assert result.external_id == "accepted" and result.state == DownloadState.SENT
    client.add_reviewed_nzb.assert_awaited_once()


async def test_ambiguous_non_review_match_stays_manual(harness: SimpleNamespace) -> None:
    from pullbox.services.submission_reconciliation import client_matches, reconnect

    client = await _unreviewed_client(harness, "sabnzbd")
    async with harness.factory() as session:
        await harness.service.send_to_client(session, _release(False), 1)
        await session.commit()
    reference = client.add_reviewed_nzb.await_args.args[2]
    items = [replace(job(key), submission_reference=reference) for key in ("42", "43")]
    client.get_queue.return_value = items
    assert await reconcile_submissions(harness.factory, harness.registry) == 0
    client.get_queue.return_value = items[:1]
    assert await reconcile_submissions(harness.factory, harness.registry) == 0
    async with harness.factory.begin() as session:
        hold = (await held_submissions(session, 1))[0]
        assert hold.manual
        choice = client_matches(hold, items[:1])[0]
        assert not await reconnect(session, hold, choice, manual=False)
        assert await reconnect(session, hold, choice, manual=True)
        assert (await session.get_one(DownloadHistory, 1)).external_id == "42"
    client.add_reviewed_nzb.assert_awaited_once()


async def test_due_retry_uses_monitor_for_recovery_never_a_second_add(
    harness: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = await _unreviewed_client(harness, "qbittorrent")
    async with harness.factory.begin() as session:
        (await session.get_one(Issue, 1)).status = IssueStatus.DOWNLOADING
        session.add(
            DownloadHistory(
                issue_id=1,
                indexer_id=1,
                title=TITLE,
                download_client=DownloadClientType.QBITTORRENT,
                download_url=_release(True).download_url,
                external_id="previous",
                file_size=500,
                download_client_config_id=1,
                state=DownloadState.RETRY_PENDING,
                retry_count=1,
                next_retry_at=datetime.now(UTC) - timedelta(minutes=1),
            )
        )
    for _ in range(3):
        monkeypatch.setattr(download_task, "_last_recovery_check", 0)
        await download_task.monitor_downloads()
    async with harness.factory() as session:
        row = (await session.scalars(select(DownloadHistory))).one()
        assert row.state == DownloadState.QUEUED and row.retry_count == 1
        assert row.next_retry_at is None and not row.external_id
    transfer = min(torrent_info_hashes(DESCRIPTOR), key=len)
    client.get_queue.return_value = [job(transfer)]
    monkeypatch.setattr(download_task, "_last_recovery_check", 0)
    await download_task.monitor_downloads()
    async with harness.factory() as session:
        row = (await session.scalars(select(DownloadHistory))).one()
        assert row.state == DownloadState.SENT and row.external_id == transfer
    client.add_torrent_data.assert_awaited_once()
    harness.indexer.fetch_torrent_descriptor.assert_awaited_once()


@pytest.mark.parametrize("failure", ["refused", "source"])
async def test_known_non_acceptance_does_not_reserve(
    harness: SimpleNamespace, failure: Literal["source", "refused"]
) -> None:
    client = await _unreviewed_client(harness, "sabnzbd")
    client.add_reviewed_nzb.side_effect = DownloadClientError("private", submission=failure)
    async with harness.factory() as session:
        row = await harness.service.send_to_client(session, _release(False), 1)
        await session.commit()
        assert row.state == DownloadState.FAILED and "private" not in str(row.error_message)
        assert not await held_submissions(session, 1)
