"""Downloads and Search History use the same issue identity, not the same timeline."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select
from starlette.requests import Request

from pullbox.api.v1 import downloads, search
from pullbox.models import DownloadHistory, DownloadState, Issue, IssueStatus
from pullbox.models.download import DownloadClientType
from pullbox.models.issue import IssueType
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.search_log import SearchLog, SearchType
from pullbox.schemas.publication import PublicationRead
from pullbox.services.search_targets import IssueSearchTarget
from pullbox.tasks.search_task import _create_pending_wanted_search_logs
from pullbox.ui import downloads_routes as dr
from pullbox.ui import routes  # noqa: F401 - configure the real template and queue bridges.
from pullbox.ui import search_history_routes as sh
from tests.integration.metadata_identity.test_dashboard_acquisition import download
from tests.integration.metadata_identity.test_whats_new_issue_state import add_file, prepare


def request(path):
    return Request({"type": "http", "path": path, "headers": [], "query_string": b""})


async def history(s, q="", status=None, sort="issue"):
    return await dr.load_download_history_context(
        s, status=status, client=None, search_query=q, sort=sort, page=1
    )


async def test_download_history_sorts_displayed_status(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as s:
        _, _, issue = await prepare(s, tmp_path)
        failed = download(issue, DownloadState.FAILED)
        cancelled = download(issue, DownloadState.FAILED, error_message="Cancelled by user")
        completed = download(issue, DownloadState.COMPLETED)
        s.add_all([failed, cancelled, completed])
        await s.flush()
        for sort, expected in (
            ("status", [cancelled, completed, failed]),
            ("-status", [failed, completed, cancelled]),
        ):
            assert (await history(s, sort=sort))["history_items"] == expected


async def logs(s, q="", sort="series_title", page=1):
    return await sh.load_search_history_context(
        s,
        search_type_filter=None,
        confidence_filter=None,
        search_query=q,
        sort=sort,
        requested_page=page,
    )


async def test_historical_review_only_links_the_exact_pending_match(identity_probe_db, tmp_path):
    from pullbox.ui.intervention_context_loaders import load_intervention_queue_context

    _, factory, _ = identity_probe_db
    async with factory() as s:
        _, series, issue = await prepare(s, tmp_path)
        user = SimpleNamespace(id=1, username="test", is_admin=True)
        common = dict(issue_id=issue.id, series_title=series.title, issue_number=1)
        best = {"title": "Book 001", "indexer": "Example", "size_bytes": 100}
        details = {"action_status": "queued", "acquisition_method": "indexer", "best_match": best}
        started = datetime(2025, 1, 1, tzinfo=UTC)
        log = SearchLog(
            **common,
            created_at=started,
            updated_at=started,
            search_type=SearchType.AUTOMATED,
            results_found=4,
            results_queued=1,
            best_confidence="low",
            details=details,
        )

        def pending(key, created_at):
            return PendingMatch(
                issue_id=issue.id,
                created_at=created_at,
                release_title=best["title"],
                file_size=100,
                confidence="low",
                download_url=f"test:{key}",
                match_details={"indexer_name": "Example"},
            )

        first = pending(1, started)
        second = pending(2, started + timedelta(seconds=1))
        s.add_all([first, log])
        await s.flush()

        async def page():
            return (
                await sh.search_history_page(
                    request("/search-history"), user, s, None, None, None, "series_title", 1
                )
            ).body.decode()

        assert "Sent to Intervention" in await page()
        assert f"/intervention?search=match:{first.id}" in await page()
        s.add(second)
        await s.flush()
        # The later match only makes the legacy link ambiguous once the search includes it.
        assert f"/intervention?search=match:{first.id}" in await page()
        log.updated_at = second.created_at
        await s.flush()
        assert "Review match" not in await page()
        log.details = {**details, "pending_match_id": second.id}
        await s.flush()
        assert f"/intervention?search=match:{second.id}" in await page()
        queue = await load_intervention_queue_context(s, search_query=f"match:{second.id}")
        assert [item.id for item in queue["pending_matches"]] == [second.id]
        second.status = PendingMatchStatus.REJECTED
        await s.flush()
        refreshed = await page()
        assert "Sent to Intervention" in refreshed and "Review match" not in refreshed
        assert log.results_queued == 1 and log.details["pending_match_id"] == second.id
        log.details = details
        first.file_size = 101
        await s.flush()
        assert "Review match" not in await page()


async def test_legacy_partial_sources_do_not_invent_a_winner(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as s:
        _, series, issue = await prepare(s, tmp_path)
        user = SimpleNamespace(id=1, username="test", is_admin=True)
        details = {
            "action_status": "no_match",
            "results_count": 29,
            "query_diagnostics": [
                {
                    "indexers": [
                        {
                            "indexer": "Example",
                            "status": "failed",
                            "elapsed_ms": 12,
                            "error": "raw transport exception",
                        }
                    ]
                }
            ],
            "direct_search": {
                "failures": [{"provider_name": "Example direct", "code": "source_contract_changed"}]
            },
        }
        log = SearchLog(
            issue_id=issue.id,
            series_title=series.title,
            issue_number=22,
            search_type=SearchType.AUTOMATED,
            results_found=39,
            results_rejected=39,
            details=details,
        )
        s.add(log)
        await s.flush()
        body = (await sh.search_history_log_detail(request("/"), log.id, user, s)).body.decode()
        assert "No match" in body and "Partial results" in body
        assert "raw transport exception" not in body
        assert "Example: Search failed" in body
        assert "Example direct" in body and "response format" in body
        assert "Indexers: 29 found" in body and "Other sources: 10 found" in body
        assert "Direct: 10 found" not in body and "Review match" not in body
        assert not s.dirty and log.details == details


async def test_delayed_results_do_not_overwrite_another_search(identity_probe_db, tmp_path):
    from pullbox.services.airdcpp_search_types import DcSearchOutcome
    from pullbox.services.search_history import record_dc_stream

    _, factory, _ = identity_probe_db
    async with factory() as s:
        _, series, issue = await prepare(s, tmp_path)
        log = SearchLog(
            issue_id=issue.id,
            series_title=series.title,
            issue_number=1,
            search_type=SearchType.MANUAL,
            results_found=1,
            results_rejected=0,
            details={"source_counts": {}, "validated_count": 1},
        )
        s.add(log)
        await s.flush()
        empty = DcSearchOutcome((), (), (), 0, 0, 0, 100, True)
        assert await record_dc_stream(s, issue.id + 1, log.id, empty) is None
        assert await record_dc_stream(s, issue.id, log.id, empty) == log.id
        assert await record_dc_stream(s, issue.id, log.id, empty) is None
        await s.refresh(log)
        assert log.details["dc_partial"] and log.details["source_counts"]["dc"]["found"] == 0
        assert log.results_found == 1 and log.details["validated_count"] == 1


async def test_exact_issue_queries_and_search_time_snapshot(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as s:
        _, series, issue = await prepare(s, tmp_path, number="1A")
        series.title = "Badrock 100%_"
        issue.issue_type = IssueType.ANNUAL
        other = Issue(series_id=series.id, issue_number=1)
        s.add(other)
        await s.flush()
        targets = [
            IssueSearchTarget(
                issue_id=i.id,
                series_id=series.id,
                series_title=series.title,
                issue_number=i.issue_number,
                issue_number_text=i.issue_number_text,
                issue_type=i.issue_type,
                publication=PublicationRead(
                    issue_designation="annual" if i is issue else "regular"
                ),
            )
            for i in (issue, other)
        ]
        s.add_all([download(i, DownloadState.FAILED) for i in (issue, other)])
        await _create_pending_wanted_search_logs(s, targets, trigger_type="test")
        for q, expected in [
            ("#1", [other.id]),
            ("1a", [issue.id]),
            ("Badrock 100%_ #1a", [issue.id]),
            ("Badrock #1A", [issue.id]),
            ("Badrock 1A", [issue.id]),
            ("100%_", [other.id, issue.id]),
            ("#11", []),
            ("else #1A", []),
        ]:
            assert [d.issue_id for d in (await history(s, q))["history_items"]] == expected, q
            assert [x.issue_id for x in (await logs(s, q))["search_logs"]] == expected, q
        series.title = "Renamed"
        issue.issue_number_text = "1B"
        await s.flush()
        (log,) = (await logs(s, "Badrock #1A"))["search_logs"]
        assert log.issue_number_text == "1A"
        assert (await logs(s, "Renamed #1B"))["search_log_total"] == 0
        assert (await history(s, "Renamed #1B"))["history_total"] == 1
        assert (await history(s, "Badrock #1A"))["history_total"] == 0
        user = SimpleNamespace(id=1, username="test", is_admin=True)
        resp = await sh.search_history_page(
            request("/search-history"), user, s, None, None, None, "series_title", 1
        )
        assert "Badrock 100%_ #1A" in resp.body.decode()
        assert "Annual" in resp.body.decode()
        resp = await dr.downloads(
            request("/downloads"), user, s, "history", None, None, "", "issue", 1, None
        )
        assert "Renamed #1B" in resp.body.decode()
        assert "Annual" in resp.body.decode()


async def test_legacy_search_stable_numbers_and_running_history_protection(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, i = await prepare(s, tmp_path, number="1A")
        for n in [10, 2, -1, 0.5] + [1] * 28:
            s.add(
                SearchLog(
                    issue_id=i.id,
                    series_title=series.title,
                    issue_number=n,
                    search_type=SearchType.MANUAL,
                    details={"run_state": "running"} if n == -1 else {},
                )
            )
        await s.flush()
        assert (await logs(s, "#1A"))["search_log_total"] == 0
        assert (await logs(s, "#1"))["search_log_total"] == 28
        assert (await logs(s, "Badrock #1/2"))["search_log_total"] == 1
        assert (await logs(s, "#-1"))["search_log_total"] == 1
        rows = (await logs(s))["search_logs"] + (await logs(s, page=2))["search_logs"]
        assert [(r.issue_number, -r.id) for r in rows] == sorted(
            (r.issue_number, -r.id) for r in rows
        )
        with pytest.raises(HTTPException) as exc:
            await search.delete_search_history_entry(rows[0].id, None, s)
        assert exc.value.status_code == 409
        assert (await search.clear_search_history(None, s)).deleted == 31
        assert (await s.scalars(select(SearchLog))).all() == [rows[0]]


async def test_already_owned_or_busy_retries_stop_before_client_dispatch(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        root, series, i = await prepare(s, tmp_path)
        await add_file(s, root, i)
        assert i.status == IssueStatus.WANTED
        busy = Issue(series_id=series.id, issue_number=4)
        s.add(busy)
        await s.flush()
        attempts = []
        for item in (i, busy):
            for client in DownloadClientType:
                row = download(item, DownloadState.FAILED)
                row.download_client = client
                attempts.append(row)
        s.add_all([*attempts, download(busy, DownloadState.COMPLETED)])
        await s.flush()
        user = SimpleNamespace(id=1, username="test", is_admin=True)
        resp = await dr.downloads(
            request("/downloads"), user, s, "history", None, None, "", "issue", 1, None
        )
        html = resp.body.decode()
        assert "downloads-history-retry-" not in html
        assert "Already owned" in html and "In progress" in html
        for row in attempts:
            with pytest.raises(HTTPException) as exc:
                await downloads.retry_download(row.id, user, s)
            assert exc.value.status_code == 409
            assert row.state == DownloadState.FAILED
        assert i.status == IssueStatus.WANTED
        assert (await history(s, status="failed"))["history_total"] == len(attempts)


async def test_queue_parity_and_safe_removal(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, _, i = await prepare(s, tmp_path, number="1A")
        active = [
            download(i, state) for state in (DownloadState.PAUSED, DownloadState.RETRY_PENDING)
        ]
        protected = [
            download(i, DownloadState.COMPLETED),
            download(i, DownloadState.COMPLETED, downloaded_path="waiting"),
            download(
                i,
                DownloadState.COMPLETED,
                post_processing_claim_token="busy",
                post_processing_claimed_at=datetime.now(UTC),
            ),
            download(i, DownloadState.POST_PROCESSING),
        ]
        failed = download(i, DownloadState.FAILED)
        s.add_all([*active, *protected, failed])
        await s.flush()
        ctx = await dr.load_download_queue_context(s)
        assert (ctx["queue_count"], ctx["queued_count"], ctx["paused_count"]) == (2, 1, 1)
        queue = await downloads.download_queue(None, s)
        assert {r.id for r in queue} == {x.id for x in active}
        assert all(r.issue_number_text == "1A" and r.issue_number == 1 for r in queue)
        for row in protected:
            with pytest.raises(HTTPException) as exc:
                await downloads.cancel_download(row.id, None, s, False)
            assert exc.value.status_code == 409
        assert await downloads.clear_download_history(None, s) == {"deleted": 1}
        assert set(await s.scalars(select(DownloadHistory.id))) == {
            x.id for x in active + protected
        }


async def test_queue_poll_uses_one_edition_lookup_and_excludes_paused_from_gauges(
    identity_probe_db, tmp_path
):
    engine, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, _, issue = await prepare(s, tmp_path)
        issue.issue_type = IssueType.ANNUAL
        s.add_all(
            [download(issue, DownloadState.PAUSED), download(issue, DownloadState.RETRY_PENDING)]
        )
    edition_reads = []

    def observe(conn, cursor, statement, params, context, many):
        if "FROM issue_editions" in statement:
            edition_reads.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", observe)
    try:
        async with factory() as s:
            user = SimpleNamespace(id=1, username="test", is_admin=True)
            resp = await dr.downloads(
                request("/downloads"), user, s, "queue", None, None, "", "issue", 1, None
            )
            html = resp.body.decode()
            assert "1 queued · 1 paused" in html
            assert "Annual" in html
            assert len(edition_reads) == 1
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe)
