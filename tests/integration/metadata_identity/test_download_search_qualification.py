"""Qualify the history screens against committed, disposable SQLite and PostgreSQL data."""

from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from pullbox.api.v1 import downloads, search
from pullbox.models import DownloadHistory, DownloadState, Issue, IssueStatus
from pullbox.models.download import DownloadClientType
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.search_log import SearchLog, SearchType
from pullbox.ui import downloads_routes
from tests.integration.metadata_identity.test_dashboard_acquisition import download, pending
from tests.integration.metadata_identity.test_download_search_history import history, logs
from tests.integration.metadata_identity.test_whats_new_issue_state import prepare


async def test_all_clients_share_queue_history_and_cleanup_boundaries(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    timestamp = datetime(2026, 12, 20, tzinfo=UTC)
    queue_states = (
        DownloadState.QUEUED,
        DownloadState.SENT,
        DownloadState.DOWNLOADING,
        DownloadState.FINALIZING,
        DownloadState.PAUSED,
        DownloadState.RETRY_PENDING,
    )
    clients = list(DownloadClientType)
    queue, waiting, finished, processing = [], [], [], []
    cases = [
        *((queue, state, {}) for state in queue_states),
        (waiting, DownloadState.COMPLETED, {"downloaded_path": "waiting"}),
        (finished, DownloadState.FAILED, {}),
        (finished, DownloadState.FAILED, {"error_message": "Cancelled by user"}),
        (processing, DownloadState.POST_PROCESSING, {}),
        (processing, DownloadState.COMPLETED, {"imported_at": timestamp}),
        (processing, DownloadState.FAILED, {"downloaded_path": "processing"}),
    ]
    async with factory.begin() as s:
        _, series, first = await prepare(s, tmp_path, number="1A")
        issues = [first] + [
            Issue(
                series_id=series.id,
                issue_number=n,
                issue_number_text=f"{n}A",
                status=IssueStatus.WANTED,
            )
            for n in range(2, len(clients) * len(cases) + 1)
        ]
        s.add_all(issues)
        await s.flush()
        targets = iter(issues)
        for client in clients:
            for group, state, values in cases:
                row = download(
                    next(targets), state, created_at=timestamp, updated_at=timestamp, **values
                )
                row.download_client = client
                row.protocol = client.acquisition_protocol
                s.add(row)
                group.append(row)
        await s.flush()
        removable = [row.id for row in finished]
        protected = {row.id: (row.state, row.issue_id) for row in queue + waiting + processing}
        visible = sorted(removable + [row.id for row in waiting], reverse=True)
        queued = {row.id for row in queue}
        issue_ids = {issue.id for issue in issues}

    async with factory.begin() as s:
        panel = await downloads_routes.load_download_queue_context(s)
        assert {row.id for row in panel["queue_items"]} == queued
        assert panel["paused_count"] == len(clients)
        assert panel["active_count"] + panel["queued_count"] + panel["paused_count"] == len(queued)
        api_queue = await downloads.download_queue(None, s)
        assert {row.id for row in api_queue} == queued
        assert all(row.protocol == row.download_client.acquisition_protocol for row in api_queue)
        assert all(row.issue_number_text == f"{int(row.issue_number)}A" for row in api_queue)

        # Tied timestamps are common after a bulk operation. Never repeat or lose a row.
        seen = []
        for offset in range(0, len(visible), 5):
            page = await downloads.download_history(None, s, limit=5, offset=offset)
            assert page.total == len(visible)
            assert page.has_more == (offset + 5 < len(visible))
            assert all(
                row.protocol == row.download_client.acquisition_protocol for row in page.items
            )
            seen.extend(row.id for row in page.items)
        assert seen == visible

        for client in clients:
            panel = await downloads_routes.load_download_history_context(
                s, client=client.value, status=None, search_query="", sort="-updated_at", page=1
            )
            assert panel["history_total"] == 3
            assert panel["history_completed_count"] == 1
            assert panel["history_failed_count"] == 1
            assert panel["history_cancelled_count"] == 1
            assert panel["post_processing_history_total"] == len(clients) * 2
            assert all(row.download_client == client for row in panel["history_items"])

        for row_id in protected:
            with pytest.raises(HTTPException) as exc:
                await downloads.remove_download_history(row_id, None, s)
            assert exc.value.status_code == 409
        assert await downloads.clear_download_history(None, s) == {"deleted": len(removable)}
        assert await downloads.clear_download_history(None, s) == {"deleted": 0}

    async with factory() as s:
        remaining = (await s.scalars(select(DownloadHistory))).all()
        assert {row.id: (row.state, row.issue_id) for row in remaining} == protected
        assert (await history(s))["history_total"] == len(clients)
        assert (
            set(await s.scalars(select(Issue.id).where(Issue.status == IssueStatus.WANTED)))
            == issue_ids
        )


async def test_search_referrals_survive_resolution_and_clear_independently(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, issue = await prepare(s, tmp_path, number="1A")
        matches = [
            pending(issue, "indexer", indexer_name="Example"),
            pending(issue, "direct", source_kind="direct"),
            pending(issue, "dc", source_kind="dc"),
            pending(issue, "recovery", source_kind="direct", failure_class="post_process"),
        ]
        s.add_all(matches)
        await s.flush()
        common = {"issue_id": issue.id, "series_title": series.title, "issue_number": 1}
        referrals = [
            SearchLog(
                **common,
                search_type=kind,
                results_found=1,
                results_queued=1,
                details={
                    "issue_number_text": "1A",
                    "pending_match_id": match.id,
                    "acquisition_method": match.match_details.get("source_kind", "indexer"),
                    "action_status": "queued",
                },
            )
            for kind, match in zip(
                (SearchType.AUTOMATED, SearchType.BULK, SearchType.MANUAL), matches[:3], strict=True
            )
        ]
        running = SearchLog(
            **common, search_type=SearchType.AUTOMATED, details={"run_state": "running"}
        )
        s.add_all([*referrals, running])
        await s.flush()
        expected = {log.id: item.id for log, item in zip(referrals, matches[:3], strict=True)}
        running_id = running.id
        indexer_id, direct_id, dc_id = expected
        recovery_id = matches[-1].id
        # The issue can be renumbered after a search. The old caption must not change.
        issue.issue_number_text = "1B"

    async with factory.begin() as s:
        panel = await logs(s, "Badrock #1A")
        assert panel["review_ids"] == expected
        assert panel["search_log_queued_total"] == 3
        assert panel["search_log_grabbed_total"] == 0
        assert (await logs(s, "#1B"))["search_log_total"] == 0
        (await s.get_one(PendingMatch, expected[indexer_id])).status = PendingMatchStatus.APPROVED
        (await s.get_one(PendingMatch, expected[direct_id])).status = PendingMatchStatus.REJECTED
        # A stale history link must not redirect to recovery, even on the same issue.
        (await s.get_one(PendingMatch, expected[dc_id])).match_details = {
            "source_kind": "dc",
            "failure_class": "post_process",
        }

    async with factory.begin() as s:
        panel = await logs(s, "#1A")
        assert panel["review_ids"] == {}
        assert panel["history_statuses"] == dict.fromkeys(expected, "Sent to Intervention")
        assert panel["search_log_queued_total"] == 3
        await search.delete_search_history_entry(indexer_id, None, s)
        assert (await search.clear_search_history(None, s)).deleted == 2

    async with factory() as s:
        panel = await logs(s)
        assert panel["history_statuses"] == {running_id: "Searching"}
        assert panel["search_history_has_active_logs"]
        assert dict((await s.execute(select(PendingMatch.id, PendingMatch.status))).all()) == {
            expected[indexer_id]: PendingMatchStatus.APPROVED,
            expected[direct_id]: PendingMatchStatus.REJECTED,
            expected[dc_id]: PendingMatchStatus.PENDING,
            recovery_id: PendingMatchStatus.PENDING,
        }
