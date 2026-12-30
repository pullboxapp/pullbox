"""Cross-workflow qualification for Intervention decisions and Blocklist retention."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from pullbox.api.v1 import intervention as api
from pullbox.models import DownloadHistory, DownloadState, Issue
from pullbox.models.blocklist import BlocklistEntry, BlocklistReason
from pullbox.models.download import DownloadClientType
from pullbox.models.pending_match import InterventionDecision, PendingMatch
from pullbox.services.blocklist_service import BlocklistService as Blocks
from pullbox.services.intervention_bulk import run_bulk_intervention
from pullbox.services.intervention_service import InterventionService
from pullbox.services.post_processing_recovery import finish_file_review
from pullbox.tasks.blocklist_task import cleanup_expired_blocklist
from pullbox.tasks.download_post_processing_queue import _file_review
from pullbox.tasks.intervention_task import _run_expiry
from pullbox.ui.blocklist_routes import load_blocklist_context
from pullbox.ui.intervention_context_loaders import load_intervention_context as workspace
from pullbox.ui.intervention_routes import intervention_selection_ids
from tests.integration.metadata_identity.test_dashboard_acquisition import download
from tests.integration.metadata_identity.test_intervention_decisions import USER, review
from tests.integration.metadata_identity.test_whats_new_issue_state import prepare


async def test_mixed_selection_revalidates_stale_reviews_and_keeps_decisions_after_restart(
    identity_probe_db, tmp_path
):
    engine, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, issue = await prepare(s, tmp_path, number="1A")
        other = Issue(series_id=series.id, issue_number=1, issue_number_text="1B")
        s.add(other)
        await s.flush()
        tied = datetime.now(UTC)
        rows = []
        for i in range(27):
            row = review(issue, i)
            row.release_title = f"Badrock #{issue.issue_number_text} result {i}"
            row.updated_at = tied
            row.is_torrent = bool(i % 2)
            rows.append(row)
        hold = review(issue, "hold", submission_hold={"download_id": 12})
        recovery = review(issue, "recovery", source_kind="direct", failure_class="post_process")
        s.add_all([*rows, hold, recovery, review(other, "unrelated")])
        await s.flush()
        ids = [row.id for row in rows]
        protected = [hold.id, recovery.id]

    async with factory() as s:
        query = "Badrock #1A"
        pages = [await workspace(s, search_query=query, requested_page=n) for n in (1, 2)]
        shown = [r.id for page in pages for r in page["pending_matches"]]
        assert len(shown) == len(set(shown)) == 28
        assert set(shown) == {*ids, hold.id}
        selection = await intervention_selection_ids(USER, s, None, None, None, query)
        assert json.loads(selection.body)["ids"] == ids

    # A competing tab resolved one row and a client handoff started for another.
    async with factory.begin() as s:
        await InterventionService().reject_match(s, ids[0], blocklist=True)
        row = await s.get_one(PendingMatch, ids[1])
        row.match_details = {"submission_hold": {"download_id": 13}}
    async with factory() as s:
        report = await run_bulk_intervention(
            s, InterventionService(), [*ids, ids[-1], *protected], action="reject", username="test"
        )
        assert (report.processed, report.succeeded, report.skipped) == (29, 25, 4)
        assert {r.id for r in report.results if r.skipped} == {*protected, *ids[:2]}
        assert report.failed == report.skipped
        assert await s.scalar(select(DownloadHistory)) is None
    async with factory.begin() as s:
        await api.clear_intervention_history(USER, s)
    await engine.dispose()
    async with factory.begin() as s:
        ctx = await workspace(s)
        assert (ctx["match_review_count"], ctx["recovery_count"], ctx["history_total"]) == (3, 1, 0)
        rejected = await workspace(s, tab="rejections", search_query=query)
        assert rejected["rejection_count"] == 25
        assert (await workspace(s, tab="rejections", search_query="Badrock #1B"))[
            "rejection_count"
        ] == 0
        assert await Blocks.is_release_blocked(s, rows[0].release_title)
        assert await Blocks.clear_entries(s) == 1
        releases = [SimpleNamespace(title=row.release_title) for row in rows]
        assert await Blocks.filter_results(s, releases, issue_id=issue.id) == releases[:2]
        assert await Blocks.filter_results(s, releases, issue_id=other.id) == releases
        for decision in rejected["rejections"]:
            await api.undo_match_rejection(decision.id, USER, s)
        assert await Blocks.filter_results(s, releases, issue_id=issue.id) == releases


async def test_route_and_title_expiry_rollback_and_permanent_promotion(identity_probe_db, tmp_path):
    engine, factory, _ = identity_probe_db
    title = "Badrock #0.5 (2026)"
    route = "route:offline"
    old = datetime.now(UTC) - timedelta(days=100)
    async with factory.begin() as s:
        _, series, issue = await prepare(s, tmp_path, number="0.5")
        await Blocks.add_direct_artifact_entry(
            s,
            title,
            route_identity=route,
            artifact_host="offline",
            issue_id=issue.id,
            series_id=series.id,
            error_message="Unavailable",
        )
        assert not await Blocks.is_release_blocked(s, title)
        await Blocks.add_entry(s, title, BlocklistReason.FAILED, issue_id=issue.id)
        await Blocks.add_entry(s, "Another title", BlocklistReason.FAILED, issue_id=issue.id)
        await s.execute(update(BlocklistEntry).values(created_at=old))
        await Blocks.add_entry(s, title.upper(), BlocklistReason.MANUAL, issue_id=issue.id)
        match = review(issue, "stale")
        match.created_at = old
        s.add(match)

    async with factory() as s:
        assert await cleanup_expired_blocklist(s) == 2
        assert await _run_expiry(s) == 1
        await s.rollback()
    await engine.dispose()
    async with factory.begin() as s:
        before = await load_blocklist_context(
            s, reason=None, search="Badrock #0.5", sort="", page=1
        )
        assert before["total"] == 3 and len(before["block_deadlines"]) == 2
        assert await Blocks.get_blocked_direct_artifact_routes(s, {route, "route:other"}) == {route}
        assert await cleanup_expired_blocklist(s) == 2
        assert await _run_expiry(s) == 1
    await engine.dispose()
    async with factory() as s:
        assert await cleanup_expired_blocklist(s) == await _run_expiry(s) == 0
        assert not await Blocks.get_blocked_direct_artifact_routes(s, {route})
        assert await Blocks.is_release_blocked(s, title)
        assert not await Blocks.is_release_blocked(s, "Another title")
        assert (await workspace(s, tab="history"))["history_outcomes"] == [("Expired", 1)]
        assert await s.scalar(select(InterventionDecision)) is None


@pytest.mark.parametrize("tab", ["recovery", "history"])
async def test_retained_client_files_follow_the_displayed_protocol(
    identity_probe_db, tmp_path, tab
):
    _, factory, _ = identity_probe_db
    clients = [client for client in DownloadClientType if not client.is_direct]
    async with factory.begin() as s:
        _, _, issue = await prepare(s, tmp_path)
        for client in clients:
            job = download(issue, DownloadState.FAILED, downloaded_path=f"{client.value}.cbz")
            job.download_client = client
            job.protocol = client.acquisition_protocol
            s.add(job)
            await s.flush()
            await _file_review(
                s, job, "Retained file", failure_class="file_identity", library_file_id=None
            )
            await s.flush()
            if tab == "history":
                await finish_file_review(s, job)
        # Queue recovery and a retained file both represent Direct Connect.
        queue = review(issue, "dc", source_kind="dc", failure_class="queue_confirmation")
        direct = review(issue, "direct", source_kind="direct", failure_class="resolver")
        if tab == "history":
            queue.status = direct.status = "approved"
            queue.resolved_by = "queue_confirmed"
        s.add_all([queue, direct])
    async with factory() as s:
        full = await workspace(s, tab=tab, sort="protocol")
        labels = full["intervention_item_meta"]
        assert len(labels) == len(clients) + 2
        if tab == "history":
            assert [labels[row.id]["protocol_label"] for row in full["history_items"]] == [
                "Torrent",
                "Torrent",
                "Torrent",
                "Usenet",
                "Usenet",
                "Direct",
                "Direct Connect",
                "Direct Connect",
            ]
        actual = {}
        expected = {}
        for protocol, label in (
            ("dc", "Direct Connect"),
            ("direct", "Direct"),
            ("torrent", "Torrent"),
            ("usenet", "Usenet"),
        ):
            filtered = await workspace(s, tab=tab, protocol_filter=protocol)
            expected[protocol] = {
                k for k, meta in labels.items() if meta["protocol_label"] == label
            }
            actual[protocol] = set(filtered["intervention_item_meta"])
        assert actual == expected
        assert {key: len(ids) for key, ids in actual.items()} == {
            "dc": 2,
            "direct": 1,
            "torrent": 3,
            "usenet": 2,
        }
