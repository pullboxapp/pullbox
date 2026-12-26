"""Only a verified existing client job may resolve an uncertain approval."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.core.events import EventBus
from pullbox.core.torrent_metadata import torrent_info_hashes
from pullbox.models.client import DownloadClientConfig
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.indexer import IndexerConfig, IndexerType
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.pending_match import PendingMatch
from pullbox.models.series import Series
from pullbox.providers.base import DownloadStatus, ProviderRegistry
from pullbox.services.download_service import DownloadService
from pullbox.services.intervention_policy import InterventionSubmissionError
from pullbox.services.intervention_service import InterventionService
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
