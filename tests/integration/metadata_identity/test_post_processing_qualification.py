"""Qualify real post-processing from synthetic completion events, never a live client."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.core.metroninfo_schema import validate_metroninfo_xml
from pullbox.models import Issue, LibraryFile
from pullbox.models.client import DownloadClientConfig
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt, DirectAcquisitionState
from pullbox.models.download import DownloadClientType as Client
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.indexer import IndexerConfig, IndexerSource, IndexerType
from pullbox.models.issue import IssueStatus
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.providers.base import DownloadStatus
from pullbox.schemas.issue_file_metadata import DownloadMetadataApproval
from pullbox.services.download_history_classification import pending_direct_metadata_reviews
from pullbox.services.post_processing_metadata_review import (
    preview_download_metadata,
    queue_download_metadata_review,
)
from pullbox.services.post_processing_recovery import last_processing_reason, matches_registration
from pullbox.tasks import download_task
from pullbox.tasks.download_monitor_apply import apply_monitor_updates
from pullbox.tasks.download_monitor_updates import build_status_update
from tests.integration.metadata_identity.test_direct_paired_metadata import (
    direct_artifact,
    execute,
    no_global_sync,
)
from tests.integration.metadata_identity.test_download_discovery import job
from tests.integration.metadata_identity.test_download_paired_metadata import (
    completed_download,
    drain,
    paired_download_setting,
)

pytestmark = pytest.mark.usefixtures(paired_download_setting.__name__, no_global_sync.__name__)

# Cover native and manager-supplied indexers on each protocol. AirDC++ has no indexer.
ROUTES = [
    (Client.SABNZBD, IndexerSource.MANUAL),
    (Client.NZBGET, IndexerSource.PROWLARR),
    (Client.QBITTORRENT, IndexerSource.PROWLARR),
    (Client.TRANSMISSION, IndexerSource.MANUAL),
    (Client.DELUGE, IndexerSource.JACKETT),
    (Client.AIRDCPP, None),
]


async def report_completion(factory, did, client, origin, source):
    """Replay the client boundary with an exact remote path and real DB mappings."""
    async with factory.begin() as session:
        config = DownloadClientConfig(
            name=client.value,
            client_type=client,
            enabled=True,
            url="http://client.invalid",
            remote_path="/finished",
            download_dir=str(source.parent),
        )
        session.add(config)
        row = await session.get(DownloadHistory, did)
        row.download_client_config = config
        row.download_client = client
        row.protocol = client.acquisition_protocol
        row.state = DownloadState.DOWNLOADING
        row.downloaded_path = None
        row.completed_at = None
        if origin:
            row.indexer = IndexerConfig(
                name=origin.value,
                indexer_type=IndexerType.TORZNAB if client.is_torrent else IndexerType.NEWZNAB,
                source=origin.value,
                url="https://indexer.invalid",
                api_key="fixture",
            )
        remote = f"/finished/{source.name}"
        if client == Client.AIRDCPP:
            # The DC supervisor publishes the completed file, not a monitor status.
            row.state = DownloadState.COMPLETED
            row.completed_at = datetime.now(UTC)
            row.downloaded_path = remote
            row.download_url = "airdcpp://intent/qualification"
            return
        status = DownloadStatus(
            external_id="job",
            title=row.title,
            state="completed",
            client_state="seeding" if client.is_torrent else "completed",
            progress=1.0,
            size_bytes=source.stat().st_size if source.is_file() else None,
            speed_bytes=None,
            eta_seconds=0,
            error_message=None,
            downloaded_path=remote,
        )
        log = Mock()
        update = build_status_update(
            download_id=did,
            external_id=status.external_id,
            status=status,
            existing_path=None,
            is_stall_state=False,
            event_logger=log,
        )
        result = await apply_monitor_updates(
            session,
            [update],
            first_active_observed_at={},
            clear_progress=Mock(),
            handle_download_failure=None,
            emit_download_lifecycle_summary=Mock(),
            event_logger=log,
        )
        assert result.completed == 1 and result.failed == 0


def check_pair(path, number, page):
    with ZipFile(path) as archive:
        assert archive.read("page.jpg") == page
        for name in ("ComicInfo.xml", "MetronInfo.xml"):
            assert archive.namelist().count(name) == 1
            data = archive.read(name)
            if name == "MetronInfo.xml":
                validate_metroninfo_xml(data)
            assert fromstring(data).findtext("Number") == number


@pytest.mark.parametrize("client,origin", ROUTES)
@pytest.mark.parametrize("case", ["clean", "wrong-issue", "review"])
async def test_client_handoff(identity_probe_db, tmp_path, monkeypatch, client, origin, case):
    _, factory, _ = identity_probe_db
    did, iid, source = await completed_download(
        factory,
        tmp_path,
        torrent=client.is_torrent,
        conflict=case == "review",
        method="hardlink" if client.is_torrent else "copy",
    )
    if case == "wrong-issue":
        with ZipFile(source, "w") as comic:
            comic.writestr("page.jpg", b"wrong page")
            comic.writestr("ComicInfo.xml", "<ComicInfo><Number>51</Number></ComicInfo>")
    original = source.read_bytes()
    await report_completion(factory, did, client, origin, source)
    await drain(factory)
    assert source.read_bytes() == original
    async with factory() as session:
        row = await session.get(DownloadHistory, did)
        assert row.protocol == client.acquisition_protocol
        assert (row.indexer_id is not None) == (origin is not None)
        assert row.post_processing_claim_token is None
        issue = await session.get(Issue, iid)
        review = (await session.scalars(select(PendingMatch))).one_or_none()
        if case == "wrong-issue":
            assert row.state == DownloadState.FAILED and not row.imported_at
            assert issue.status == IssueStatus.WANTED
            assert not await session.scalar(select(LibraryFile.id))
            assert review.status == PendingMatchStatus.PENDING
            assert review.match_details["failure_class"] == "file_identity"
            assert not list((tmp_path / "comics").rglob("*.cbz"))
            return
        file = (await session.scalars(select(LibraryFile))).one()
        assert issue.status == IssueStatus.OWNED
        assert matches_registration(row, file)
        assert file.file_path == row.final_path
        saved = Path(file.file_path)
        assert not saved.samefile(source)
        if case == "review":
            assert not row.imported_at and row.state == DownloadState.FAILED
            assert saved.read_bytes() == original
            assert review.status == PendingMatchStatus.PENDING
            assert review.match_details["library_file_id"] == file.id
            choices = {"series.issue_count": "library"}
            preview = await preview_download_metadata(session, row, choices)
            assert preview.ready
            await queue_download_metadata_review(
                session,
                row,
                DownloadMetadataApproval(
                    review_key=preview.review_key,
                    choices=choices,
                    expanded_bytes=preview.expanded_bytes,
                    limit_bytes=preview.limit_bytes,
                ),
            )
            await session.commit()
        else:
            assert row.imported_at and not review

    async def no_transfer(*args, **kwargs):
        pytest.fail("A settled or retained download must not re-enter discovery")

    monkeypatch.setattr(download_task, "resolve_and_validate_source", no_transfer)
    await drain(factory)
    await drain(factory)
    async with factory() as session:
        row = (await session.scalars(select(DownloadHistory))).one()
        assert row.id == did and row.state == DownloadState.COMPLETED
        assert row.imported_at and not row.error_message
        assert row.final_path == str(saved) and row.retry_count == 0
        assert (await session.scalars(select(LibraryFile.id))).one() == file.id
        if case == "review":
            assert last_processing_reason(row) == "recovered"
            assert (
                await session.get(PendingMatch, review.id)
            ).status == PendingMatchStatus.APPROVED
    check_pair(saved, "50-X", b"page bytes")
    assert source.read_bytes() == original


@pytest.mark.parametrize("client,origin", [(c, o) for c, o in ROUTES if c != Client.AIRDCPP])
async def test_verified_pack_at_client_boundary(identity_probe_db, tmp_path, client, origin):
    _, factory, _ = identity_probe_db
    did, folder = await job(factory, tmp_path)
    before = {p: p.read_bytes() for p in folder.iterdir()}
    await report_completion(factory, did, client, origin, folder)
    await drain(factory)
    await drain(factory)
    async with factory() as session:
        row = (await session.scalars(select(DownloadHistory))).one()
        assert row.id == did and row.imported_at, row.error_message
        members = (
            await session.execute(
                select(Issue, LibraryFile).outerjoin(LibraryFile, LibraryFile.issue_id == Issue.id)
            )
        ).all()
        assert len(members) == 4
        for issue, file in members:
            number = str(int(issue.issue_number))
            if number == "10":
                assert issue.status == IssueStatus.SKIPPED and file is None
                continue
            assert issue.status == IssueStatus.OWNED
            assert (file.file_path == row.final_path) == (number == "8")
            check_pair(file.file_path, number, number.encode())
    assert {p: p.read_bytes() for p in folder.iterdir()} == before


@pytest.mark.parametrize(
    "provider", ["pullbox.getcomics", "pullbox.annas_archive", "pullbox.libgen"]
)
@pytest.mark.parametrize("case", ["clean", "wrong-issue", "review"])
async def test_direct_quarantine_handoff(identity_probe_db, tmp_path, provider, case):
    _, factory, _ = identity_probe_db
    aid, artifact, iid, source = await direct_artifact(factory, tmp_path, conflict=case == "review")
    async with factory.begin() as session:
        (await session.get(DirectAcquisitionAttempt, aid)).provider_identity = provider
    if case == "wrong-issue":
        with ZipFile(source, "w") as comic:
            comic.writestr("page.jpg", b"wrong page")
            comic.writestr("ComicInfo.xml", "<ComicInfo><Number>51</Number></ComicInfo>")
    original = source.read_bytes()
    result = await execute(factory, tmp_path, aid, artifact)
    # Neither successful nor held direct artifacts should enter the client queue.
    await drain(factory)
    async with factory() as session:
        row = (await session.scalars(select(DownloadHistory))).one()
        assert row.download_client == Client.DIRECT
        assert row.download_url == f"pullbox-direct://attempt/{aid}"
        issue = await session.get(Issue, iid)
        file = (await session.scalars(select(LibraryFile))).one_or_none()
        pending = (
            await session.scalars(
                select(PendingMatch).where(PendingMatch.status == PendingMatchStatus.PENDING)
            )
        ).one_or_none()
        if case == "clean":
            assert result.state == DirectAcquisitionState.COMPLETED
            assert issue.status == IssueStatus.OWNED and row.imported_at
            assert not pending and not source.exists()
            assert file.file_path == row.final_path
            check_pair(file.file_path, "50-X", b"page bytes")
            return
        assert result.state == DirectAcquisitionState.INTERVENTION
        assert not row.imported_at and pending and pending.issue_id == iid
        assert source.read_bytes() == original
        if case == "wrong-issue":
            assert issue.status != IssueStatus.OWNED and not file
        else:
            assert issue.status == IssueStatus.OWNED
            assert Path(file.file_path).read_bytes() == original
            assert last_processing_reason(row) == "file_metadata"
            assert await pending_direct_metadata_reviews(session, [row]) == {row.id: pending.id}
