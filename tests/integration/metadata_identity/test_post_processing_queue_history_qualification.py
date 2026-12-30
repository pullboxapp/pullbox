"""Qualify Queue and History across client handoffs and competing recovery decisions."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from pullbox.api.v1 import downloads
from pullbox.models import DownloadHistory, DownloadState, Issue, IssueStatus, LibraryFile
from pullbox.models.blocklist import BlocklistEntry
from pullbox.models.direct_acquisition import DirectAcquisitionState
from pullbox.models.download import DownloadClientType
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.schemas.issue_file_metadata import DownloadMetadataApproval
from pullbox.services.intervention_service import InterventionConflictError, InterventionService
from pullbox.services.post_processing_metadata_review import (
    preview_download_metadata,
    queue_download_metadata_review,
)
from pullbox.services.post_processing_size_approval import PostProcessingSizeApprovalError
from pullbox.ui import post_processing_routes as pp
from tests.integration.metadata_identity.test_dashboard_acquisition import download
from tests.integration.metadata_identity.test_direct_pack_completion import owned_legacy_case
from tests.integration.metadata_identity.test_direct_paired_metadata import (
    direct_artifact,
    execute,
    no_global_sync,
)
from tests.integration.metadata_identity.test_download_paired_metadata import (
    completed_download,
    drain,
    paired_download_setting,
)
from tests.integration.metadata_identity.test_post_processing_history import USER, page
from tests.integration.metadata_identity.test_whats_new_issue_state import prepare


async def history(session, *, client=None, result="all", number=1):
    return await pp.load_post_processing_history_context(
        session,
        result_value=result,
        client_value=client,
        search_query="",
        page=number,
        sort="-completed_at",
    )


async def test_queue_handoff_and_tied_history_pages_across_clients(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    when = datetime(2026, 12, 29, tzinfo=UTC)
    cases = {
        "waiting": (DownloadState.COMPLETED, {"downloaded_path": "waiting.cbz"}),
        "running": (DownloadState.POST_PROCESSING, {}),
        "imported": (DownloadState.COMPLETED, {"imported_at": when}),
        "legacy": (DownloadState.IMPORTED, {}),
        "failed": (DownloadState.FAILED, {"downloaded_path": "incomplete.cbz"}),
        "retained": (DownloadState.FAILED, {"downloaded_path": "copy", "final_path": "saved.cbz"}),
        "transfer": (DownloadState.FAILED, {}),
        "cancelled": (
            DownloadState.FAILED,
            {"downloaded_path": "cancelled.cbz", "error_message": "Cancelled by user"},
        ),
    }
    clients = list(DownloadClientType)
    async with factory.begin() as s:
        _, series, first = await prepare(s, tmp_path, number="1A")
        issues = [first] + [
            Issue(series_id=series.id, issue_number=n, issue_number_text=f"{n}A")
            for n in range(2, len(clients) * len(cases) + 1)
        ]
        s.add_all(issues[1:])
        await s.flush()
        targets = iter(issues)
        records = {}
        for client in clients:
            for key, (state, fields) in cases.items():
                row = download(next(targets), state, completed_at=when, **fields)
                row.download_client = client
                row.protocol = client.acquisition_protocol
                s.add(row)
                records[client, key] = row
        await s.flush()
        ids = {key: row.id for key, row in records.items()}

    def group(*keys):
        return {ids[client, key] for client in clients for key in keys}

    # The worker cache can still report success after a retry or a failure.
    recent = group("imported", "failed", "running")
    monkeypatch.setattr(pp, "_recent_completion_ids", lambda: recent)
    async with factory() as s:
        queue = await pp.load_post_processing_status_context(s)
        assert {r.id for r in queue["active_items"]} == group("waiting", "running")
        assert {r.id for r in queue["recent_imported_items"]} == group("imported")
        assert queue["total_count"] == len(clients) * 6
        assert queue["imported_count"] == len(clients)
        assert queue["failed_count"] == len(clients) * 2
        assert (await history(s))["history_total"] == len(clients) * 3
        assert "Badrock #1A" in await page(s, "queue")

    recent.clear()
    async with factory.begin() as s:
        expected = group("imported", "legacy", "failed", "retained")
        seen = []
        first_page = await history(s)
        assert first_page["history_total"] == len(expected)
        assert first_page["total_pages"] > 1
        for n in range(1, first_page["total_pages"] + 1):
            result = first_page if n == 1 else await history(s, number=n)
            seen.extend(r.id for r in result["history_items"])
        assert seen == sorted(expected, reverse=True)
        for client in clients:
            failures = await history(s, client=client.value, result="failed")
            assert {r.id for r in failures["history_items"]} == {
                ids[client, "failed"],
                ids[client, "retained"],
            }
            assert failures["protected_history"] == {ids[client, "retained"]}
        assert await downloads.clear_post_processing_history(USER, s) == {
            "deleted": len(clients) * 3
        }
    async with factory() as s:
        assert set(await s.scalars(select(DownloadHistory.id))) == group(
            "waiting", "running", "retained", "transfer", "cancelled"
        )


@pytest.mark.usefixtures(paired_download_setting.__name__)
@pytest.mark.parametrize("entry_point", ["history", "intervention"])
async def test_rolled_back_dismissal_and_stale_approval_after_restart(
    identity_probe_db, tmp_path, entry_point
):
    engine, factory, _ = identity_probe_db
    did, iid, source = await completed_download(factory, tmp_path, conflict=True, torrent=True)
    original = source.read_bytes()
    await drain(factory)
    async with factory() as s:
        saved = (await s.scalars(select(LibraryFile))).one()
        fid, path = saved.id, Path(saved.file_path)
        assert path.read_bytes() == original
        await downloads.dismiss_post_processing_recovery(did, USER, s)
        assert await downloads.clear_post_processing_history(USER, s) == {"deleted": 1}
        await s.rollback()

    await engine.dispose()
    async with factory() as s:
        assert f"pp-history-review-metadata-{did}" in await page(s)
        pending = (await s.scalars(select(PendingMatch))).one()
        assert pending.status == PendingMatchStatus.PENDING
        pending_id = pending.id
        stale = await s.get_one(DownloadHistory, did)
        choices = {"series.issue_count": "library"}
        preview = await preview_download_metadata(s, stale, choices)
        assert preview.ready
        approval = DownloadMetadataApproval(
            review_key=preview.review_key,
            choices=choices,
            expanded_bytes=preview.expanded_bytes,
            limit_bytes=preview.limit_bytes,
        )
        await s.commit()

    async with factory.begin() as s:
        if entry_point == "history":
            await downloads.dismiss_post_processing_recovery(did, USER, s)
        else:
            assert await InterventionService().reject_match(s, pending_id) is False
    await engine.dispose()
    async with factory() as s:
        with pytest.raises(PostProcessingSizeApprovalError):
            await queue_download_metadata_review(s, stale, approval)
        with pytest.raises(HTTPException, match="409"):
            await downloads.retry_post_processing(did, USER, s)
    await drain(factory)
    async with factory() as s:
        row = await s.get_one(DownloadHistory, did)
        assert row.state == DownloadState.FAILED and row.error_message == stale.error_message
        assert row.retry_count == 0 and row.imported_at is None
        assert "Recovery dismissed" in await page(s, history_id=did)
        assert await s.scalar(select(PendingMatch.status)) == PendingMatchStatus.REJECTED
        assert await s.scalar(select(BlocklistEntry.id)) is None
        assert (await s.get_one(Issue, iid)).status == IssueStatus.OWNED
        assert (await s.get_one(LibraryFile, fid)).issue_id == iid
    assert path.read_bytes() == source.read_bytes() == original


@pytest.mark.usefixtures(paired_download_setting.__name__, no_global_sync.__name__)
@pytest.mark.parametrize("changed", [False, True], ids=["exact", "changed-attempt"])
async def test_direct_recovery_has_one_owner_and_one_dismissal(
    identity_probe_db, tmp_path, changed
):
    _, factory, _ = identity_probe_db
    attempt, artifact, iid, source = await direct_artifact(factory, tmp_path, conflict=True)
    original = source.read_bytes()
    result = await execute(factory, tmp_path, attempt, artifact)
    assert result.state == DirectAcquisitionState.INTERVENTION
    async with factory() as s:
        row = (await s.scalars(select(DownloadHistory))).one()
        did = row.id
        error = row.error_message
        pending_id = (await s.scalars(select(PendingMatch.id))).one()
        path = Path(row.final_path)
        saved = path.read_bytes()
        ctx = await history(s)
        assert ctx["direct_metadata_reviews"] == {did: pending_id}
        assert ctx["protected_history"] == {did} and not ctx["dismissible"]
        assert await downloads.clear_post_processing_history(USER, s) == {"deleted": 0}
        with pytest.raises(HTTPException, match="409"):
            await downloads.dismiss_post_processing_recovery(did, USER, s)
        await s.rollback()
    async with factory.begin() as s:
        # An older attempt for the same issue and path is not this recovery.
        other = download(await s.get_one(Issue, iid), DownloadState.FAILED, final_path=str(path))
        other.download_client = DownloadClientType.DIRECT
        other.external_id = f"direct:{attempt + 1}"
        other.download_url = f"pullbox-direct://attempt/{attempt + 1}"
        s.add(other)
        await s.flush()
        other_id = other.id
        if changed:
            (await s.get_one(DownloadHistory, did)).download_url = other.download_url
    if changed:
        async with factory.begin() as s:
            with pytest.raises(InterventionConflictError):
                await InterventionService().reject_match(s, pending_id)
        async with factory() as s:
            assert await s.scalar(select(PendingMatch.status)) == PendingMatchStatus.PENDING
            assert (await history(s))["protected_history"] == {did, other_id}
        return
    async with factory.begin() as s:
        assert await InterventionService().reject_match(s, pending_id) is False
    async with factory() as s:
        assert (await s.get_one(PendingMatch, pending_id)).status == PendingMatchStatus.REJECTED
        assert await s.scalar(select(BlocklistEntry.id)) is None
        assert (await s.get_one(Issue, iid)).status == IssueStatus.OWNED
        assert path.read_bytes() == saved and source.read_bytes() == original
        ctx = await history(s)
        assert not ctx["direct_metadata_reviews"]
        assert ctx["dismissible"] == {other_id}
        assert ctx["dismissed"] == {did}
        assert (await s.get_one(DownloadHistory, did)).error_message == error
        assert await downloads.clear_post_processing_history(USER, s) == {"deleted": 1}
        assert (await s.scalars(select(DownloadHistory.id))).one() == other_id


@pytest.mark.usefixtures(paired_download_setting.__name__, no_global_sync.__name__)
async def test_legacy_pack_without_saved_copy_keeps_its_own_dismissal(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    attempt, _, retained = await owned_legacy_case(factory, tmp_path)
    before = retained.read_bytes()
    async with factory.begin() as s:
        pending = (await s.scalars(select(PendingMatch))).one()
        assert pending.match_details["failure_code"] == "direct_metadata_review_required"
        assert await InterventionService().reject_match(s, pending.id) is False
    async with factory() as s:
        assert await s.scalar(select(PendingMatch.status)) == PendingMatchStatus.REJECTED
        assert not (await history(s))["dismissed"]
        row = await s.scalar(
            select(DownloadHistory).where(DownloadHistory.external_id == f"direct:{attempt}")
        )
        assert row.imported_at is None and row.final_path is None
    assert retained.read_bytes() == before
