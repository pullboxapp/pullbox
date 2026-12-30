"""Downloads and Search History use the same issue identity, not the same timeline."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select
from starlette.requests import Request

from pullbox.api.v1 import downloads, search
from pullbox.models import DownloadHistory, DownloadState, Issue, IssueStatus
from pullbox.models.download import DownloadClientType
from pullbox.models.issue import IssueType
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


async def history(s, q="", status=None):
    return await dr.load_download_history_context(
        s, status=status, client=None, search_query=q, sort="issue", page=1
    )


async def logs(s, q="", sort="series_title", page=1):
    return await sh.load_search_history_context(
        s,
        search_type_filter=None,
        confidence_filter=None,
        search_query=q,
        sort=sort,
        requested_page=page,
    )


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
