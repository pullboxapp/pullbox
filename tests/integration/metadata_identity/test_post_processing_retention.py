"""Post-processing cleanup must never cancel, retry or strand a retained file."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from pullbox.api.v1 import activity, downloads
from pullbox.models import DownloadHistory, DownloadState, Issue, LibraryFile
from pullbox.models.operation_progress import OperationProgress
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.dashboard_downloads import current_failure
from pullbox.services.download_operation_reconciliation import guard_download_progress
from pullbox.services.post_processing_operation_progress import (
    build_post_processing_operation_update,
    project_post_processing_operation_progress,
)
from pullbox.services.post_processing_recovery import last_processing_reason
from pullbox.tasks import scan_task
from pullbox.ui import downloads_routes
from pullbox.ui import post_processing_routes as pp
from tests.integration.metadata_identity.test_archive_metadata_binding import seed
from tests.integration.metadata_identity.test_dashboard_acquisition import download
from tests.integration.metadata_identity.test_download_search_history import request
from tests.integration.metadata_identity.test_post_processing_history import USER, page

OLD = datetime.now(UTC) - timedelta(days=90)


async def retained(factory, tmp_path):
    fid, iid, _, _, path = await seed(factory, tmp_path)
    async with factory.begin() as s:
        row = download(
            await s.get_one(Issue, iid),
            DownloadState.FAILED,
            completed_at=OLD,
            final_path=str(path),
            downloaded_path="copy.cbz",
            error_message="Original failure",
        )
        s.add(row)
        await s.flush()
        await project_post_processing_operation_progress(s, row)
        return row.id, fid, path


@pytest.mark.parametrize("mode", ["remove", "legacy", "bulk", "scheduled"])
async def test_protect_saved_copy_through_all_removal_paths(identity_probe_db, tmp_path, mode):
    _, factory, _ = identity_probe_db
    did, fid, path = await retained(factory, tmp_path)
    original = path.read_bytes()
    async with factory.begin() as s:
        issue = await s.get_one(Issue, (await s.get_one(DownloadHistory, did)).issue_id)
        waiting = download(
            issue, DownloadState.COMPLETED, completed_at=OLD, downloaded_path="pending.cbz"
        )
        claimed = download(
            issue,
            DownloadState.FAILED,
            completed_at=OLD,
            downloaded_path="claimed.cbz",
            post_processing_claimed_at=OLD,
        )
        imported = download(issue, DownloadState.COMPLETED, completed_at=OLD, imported_at=OLD)
        s.add_all([waiting, claimed, imported])
        await s.flush()
        keep = {did, waiting.id, claimed.id}
    if mode == "scheduled":
        with (
            patch.object(scan_task, "get_session_factory", return_value=factory),
            patch.object(
                scan_task, "get_settings", return_value=SimpleNamespace(history_retention_days=30)
            ),
        ):
            await scan_task.cleanup_history()
    else:
        async with factory.begin() as s:
            if mode == "bulk":
                assert await downloads.clear_post_processing_history(USER, s) == {"deleted": 1}
            else:
                keep.add(imported.id)
                remove = (
                    downloads.cancel_download
                    if mode == "legacy"
                    else downloads.remove_post_processing_history
                )
                with pytest.raises(HTTPException, match="409"):
                    await remove(did, USER, s)
    async with factory() as s:
        assert set(await s.scalars(select(DownloadHistory.id))) == keep
        assert (await s.get_one(LibraryFile, fid)).issue_id == issue.id
    assert path.read_bytes() == original


async def test_dismiss_keeps_error_and_file_but_stops_recovery(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    did, fid, path = await retained(factory, tmp_path)
    original = path.read_bytes()
    async with factory() as s:
        body = await page(s)
        assert f"pp-history-dismiss-{did}" in body and f"pp-history-remove-{did}" not in body
        row = await s.get_one(DownloadHistory, did)
        previous = build_post_processing_operation_update(row)
        await downloads.dismiss_post_processing_recovery(did, USER, s)
        await s.commit()
    async with factory() as s:
        row = await s.get_one(DownloadHistory, did)
        assert row.error_message == "Original failure" and row.imported_at is None
        assert row.state == DownloadState.FAILED and last_processing_reason(row) == "dismissed"
        assert await s.scalar(select(DownloadHistory.id).where(current_failure(s))) is None
        projected = await guard_download_progress(s, previous)
        assert projected is None or not projected.attention_required
        operation = await s.scalar(select(OperationProgress))
        assert operation.phase == "dismissed" and not operation.attention_required
        await s.delete(operation)
        await s.flush()
        assert await s.scalar(select(DownloadHistory.id).where(current_failure(s))) is None
        body = await page(s)
        assert "Recovery dismissed" in body and "Original failure" in body
        assert f"pp-history-remove-{did}" in body
        for action in ["dismiss", "retry", "review-metadata", "block"]:
            assert f"pp-history-{action}-{did}" not in body
        for action in [downloads.dismiss_post_processing_recovery, downloads.retry_post_processing]:
            with pytest.raises(HTTPException, match="409"):
                await action(did, USER, s)
        await downloads.remove_post_processing_history(did, USER, s)
        await s.commit()
    async with factory() as s:
        assert await s.get(DownloadHistory, did) is None
        assert await s.get(LibraryFile, fid) is not None
    assert path.read_bytes() == original


async def test_stale_remove_cannot_cancel_or_remove_live_transfer(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    did, _, _ = await retained(factory, tmp_path)
    async with factory.begin() as s:
        (await s.get_one(DownloadHistory, did)).state = DownloadState.DOWNLOADING
    async with factory.begin() as s:
        for action in (
            downloads.dismiss_post_processing_recovery,
            downloads.remove_post_processing_history,
        ):
            with pytest.raises(HTTPException, match="409"):
                await action(did, USER, s)
        assert (await s.get_one(DownloadHistory, did)).state == DownloadState.DOWNLOADING


async def test_activity_opens_exact_owner_and_ignores_old_failure_on_retry(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    did, _, _ = await retained(factory, tmp_path)
    async with factory.begin() as s:
        retained_row = await s.get_one(DownloadHistory, did)
        other = download(
            await s.get_one(Issue, retained_row.issue_id),
            DownloadState.FAILED,
            error_message="Transfer failed",
        )
        s.add(other)
        await s.flush()
        await project_post_processing_operation_progress(s, other)
        result = await activity.get_activity(
            SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace())), USER, s, 20, 0
        )
        urls = {o.operation_key: o.detail_url for o in result.operations}
        assert (
            urls[str(did)] == f"/post-processing?tab=history&history_id={did}#pp-history-item-{did}"
        )
        assert (
            urls[str(other.id)]
            == f"/downloads?tab=history&history_id={other.id}#history-item-{other.id}"
        )
        body = (
            await downloads_routes.downloads(
                request("/"),
                USER,
                s,
                "history",
                None,
                None,
                "",
                "issue",
                1,
                None,
                history_id=other.id,
            )
        ).body.decode()
        assert f'id="history-item-{other.id}"' in body and "Show all history" in body
        retained_row.state = DownloadState.COMPLETED
        await s.flush()
        assert not await pp.load_post_processing_live_status_map(s, [retained_row])


async def test_pending_write_cannot_be_dismissed_or_cleared(identity_probe_db, tmp_path):
    from tests.integration.metadata_identity.test_download_publication_recovery import (
        interrupted_download,
    )

    _, factory, _ = identity_probe_db
    did, path, _ = await interrupted_download(factory, tmp_path)
    original = path.read_bytes()
    async with factory.begin() as s:
        body = await page(s)
        assert f"pp-history-recover-{did}" in body
        assert f"pp-history-dismiss-{did}" not in body
        assert f"pp-history-remove-{did}" not in body
        with pytest.raises(HTTPException, match="409"):
            await downloads.dismiss_post_processing_recovery(did, USER, s)
        assert await downloads.clear_post_processing_history(USER, s) == {"deleted": 0}
    assert path.read_bytes() == original


async def test_dismissal_closes_only_own_client_recovery(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    did, _, _ = await retained(factory, tmp_path)
    async with factory.begin() as s:
        row = await s.get_one(DownloadHistory, did)
        for key in [did, did + 1]:
            s.add(
                PendingMatch(
                    issue_id=row.issue_id,
                    download_url=f"pullbox-file://download/{key}",
                    release_title="Copy",
                    confidence="low",
                    is_torrent=False,
                    status=PendingMatchStatus.PENDING,
                    match_details={
                        "source_kind": "client_file",
                        "download_id": key,
                        "failure_class": "file_metadata",
                    },
                )
            )
        await s.flush()
        await downloads.dismiss_post_processing_recovery(did, USER, s)
    async with factory() as s:
        rows = list(await s.scalars(select(PendingMatch).order_by(PendingMatch.id)))
        assert [item.status for item in rows] == [
            PendingMatchStatus.REJECTED,
            PendingMatchStatus.PENDING,
        ]
        assert rows[0].match_details["resolution_reason"] == "recovery_dismissed"
        assert await downloads.clear_post_processing_history(USER, s) == {"deleted": 1}


async def test_inactive_tabs_and_idle_refresh(identity_probe_db, tmp_path, monkeypatch):
    _, factory, _ = identity_probe_db
    did, _, _ = await retained(factory, tmp_path)
    async with factory() as s:
        with patch.object(
            pp,
            "load_post_processing_history_context",
            side_effect=AssertionError("background history"),
        ):
            body = await page(s, "queue")
            assert "every 2s" not in body
        with patch.object(
            pp,
            "load_post_processing_status_context",
            side_effect=AssertionError("background queue"),
        ):
            body = await page(s)
            assert "every 3s" not in body
            assert "post-processing:refresh" in body
            monkeypatch.setattr(pp, "_recent_completion_ids", lambda: {did})
            assert f"pp-history-item-{did}" in await page(s)
        ctx = await pp.load_post_processing_status_context(s)
        assert not ctx["recent_imported_items"]
        row = await s.get_one(DownloadHistory, did)
        row.state = DownloadState.COMPLETED
        await s.flush()
        active = await page(s, "queue")
        assert "every 2s" in active and "Queued for import" in active
