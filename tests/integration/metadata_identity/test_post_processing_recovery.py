"""Recovery follows one download, not just the issue's current path."""

from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import IssueStatus
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.submission_history import recovery_events
from pullbox.tasks import download_post_processing_queue, download_task
from tests.integration.metadata_identity.test_download_paired_metadata import (
    completed_download,
    drain,
    paired_download_setting,
)

pytestmark = pytest.mark.usefixtures(paired_download_setting.__name__)


async def test_retained_copy_review_and_resume(identity_probe_db, tmp_path, monkeypatch):
    _, factory, _ = identity_probe_db
    did, iid, source = await completed_download(factory, tmp_path, torrent=True, conflict=True)
    before = source.read_bytes()
    await drain(factory)
    async with factory.begin() as session:
        row = await session.get(DownloadHistory, did)
        assert not row.imported_at and row.state is DownloadState.FAILED
        assert (await session.get(Issue, iid)).status == IssueStatus.OWNED
        assert Path(row.final_path).read_bytes() == before
        match = await session.scalar(select(PendingMatch))
        assert match and match.status == PendingMatchStatus.PENDING
        assert match.match_details["download_id"] == did
        assert match.match_details["failure_class"] == "file_metadata"
        assert match.match_details["library_file_id"] == (
            await session.scalar(select(LibraryFile.id))
        )
        assert recovery_events(row)[0].label == "Metadata needs review"
        row.state = DownloadState.COMPLETED
    await drain(factory)
    async with factory.begin() as session:
        assert list(await session.scalars(select(PendingMatch.id))) == [match.id]
        issue = await session.get(Issue, iid)
        from pullbox.models import Series

        (await session.get(Series, issue.series_id)).issue_count = 4
        (await session.get(DownloadHistory, did)).state = DownloadState.COMPLETED

    async def no_transfer(*args, **kwargs):
        pytest.fail("Recovery must not rediscover or transfer a registered copy")

    monkeypatch.setattr(download_task, "resolve_and_validate_source", no_transfer)
    await drain(factory)
    async with factory() as session:
        row = await session.get(DownloadHistory, did)
        assert row.imported_at and not row.error_message
        assert recovery_events(row)[0].label == "Post-processing recovered"
        assert (await session.get(PendingMatch, match.id)).status == PendingMatchStatus.APPROVED
        assert list(await session.scalars(select(DownloadHistory.id))) == [did]
    assert source.read_bytes() == before


async def test_new_registration_at_same_path_cannot_inherit_a_retry(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    did, iid, _ = await completed_download(factory, tmp_path, torrent=True, conflict=True)
    await drain(factory)
    async with factory.begin() as session:
        row = await session.get(DownloadHistory, did)
        path = Path(row.final_path)
        original = path.read_bytes()
        file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
        file.naming_snapshot = {"replacement": True}
        row.state = DownloadState.COMPLETED
    await drain(factory)
    async with factory() as session:
        row = await session.get(DownloadHistory, did)
        assert row.state is DownloadState.FAILED and not row.imported_at
        assert "no longer belongs" in row.error_message
    assert path.read_bytes() == original


@pytest.mark.parametrize("fails", [True, False])
async def test_expired_worker_cannot_settle_new_claim(identity_probe_db, tmp_path, fails):
    _, factory, _ = identity_probe_db
    did, iid, _ = await completed_download(factory, tmp_path, torrent=True)

    async def lose_claim(session, download):
        await session.commit()
        async with factory.begin() as other:
            current = await other.get(DownloadHistory, did)
            current.post_processing_claim_token = "new-owner"
        if fails:
            raise RuntimeError("failure from old worker")

    await download_post_processing_queue.process_completed(lose_claim, session_factory=factory)
    async with factory() as session:
        row = await session.get(DownloadHistory, did)
        assert row.post_processing_claim_token == "new-owner"
        assert row.state == DownloadState.COMPLETED and not row.imported_at
        assert not row.error_message
        assert (await session.get(Issue, iid)).status == IssueStatus.DOWNLOADING
        assert not await session.scalar(select(PendingMatch))


async def test_completion_log_requires_committed_handoff(identity_probe_db, tmp_path):
    from unittest.mock import Mock

    _, factory, _ = identity_probe_db
    did, iid, _ = await completed_download(factory, tmp_path, torrent=True)
    log = Mock()

    async def fail_commit(session, download):
        async def fail():
            raise RuntimeError("simulated database failure")

        session.commit = fail

    await download_post_processing_queue.process_completed(
        fail_commit, session_factory=factory, event_logger=log
    )
    events = {call.args[0]: call.kwargs for call in log.info.call_args_list}
    assert "post_processing_handoff_complete" not in events
    failed = events["post_processing_handoff_failed"]
    assert failed["download_id"] == did and failed["issue_id"] == iid
    assert failed["failure_class"] == "file_processing"
    assert failed["error_type"] == "RuntimeError"
    assert failed["phase"] == "resolving_source"
    assert failed["library_file_id"] is None
    assert events["process_completed_done"]["processed"] == 0
