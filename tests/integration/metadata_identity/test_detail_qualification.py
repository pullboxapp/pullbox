"""Cross-page, cross-session and file continuity checks for Series and Issue Details."""

from datetime import date

import pytest
from sqlalchemy import event

from pullbox.core.archive import inspect_archive_page_count
from pullbox.models import DownloadState, Issue, IssueStatus
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.detail_acquisition import detail_state
from pullbox.ui import series_detail_routes as details
from tests.integration.metadata_identity.test_dashboard_acquisition import download, pending
from tests.integration.metadata_identity.test_rescan_identity import _comic, _owned
from tests.integration.metadata_identity.test_whats_new_issue_state import add_file, prepare
from tests.unit.test_series_detail_ui_route_branches import (
    _request,
    _user,
    configured_detail_routes,  # noqa: F401
)


@pytest.mark.usefixtures("configured_detail_routes")
async def test_issue_panel_poll_tracks_other_tabs_even_when_counts_do_not_change(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, item = await prepare(s, tmp_path)
        sid, iid = series.id, item.id

    async def poll(previous=None):
        request = _request()
        if previous:
            request.headers["X-Pullbox-Issues-Version"] = previous["issues_version"]
        async with factory() as s:
            response = await details.htmx_series_issues(
                request, sid, _user(), s, issue_status=None, page=1, issue_sort="-issue_number"
            )
            if response.status_code == 204:
                assert "no-store" in response.headers["Cache-Control"]
                return None
            assert response.status_code == 200
            return response.context

    initial = await poll()
    assert initial["searchable_count"] == 1
    assert await poll(initial) is None

    async with factory.begin() as s:
        match = pending(await s.get(Issue, iid), "candidate")
        s.add(match)
        await s.flush()
        mid = match.id
    queue = await poll(initial)
    assert queue["issue_actions"][iid].match
    assert queue["review_count"] == 1 and queue["searchable_count"] == 0

    async with factory.begin() as s:
        row = await s.get(PendingMatch, mid)
        row.match_details = {"source_kind": "direct", "failure_class": "metadata"}
    recovery = await poll(queue)
    action = recovery["issue_actions"][iid]
    assert recovery["review_count"] == 1 and recovery["searchable_count"] == 0
    assert action.recovery and not action.match
    assert await poll(recovery) is None

    async with factory.begin() as s:
        row = await s.get(PendingMatch, mid)
        row.status = PendingMatchStatus.REJECTED
    resolved = await poll(recovery)
    assert resolved["review_count"] == 0 and resolved["searchable_count"] == 1

    async with factory.begin() as s:
        issue = await s.get(Issue, iid)
        issue.store_date = date(2025, 10, 1)
    updated = await poll(resolved)
    assert updated["issues"][0].store_date == date(2025, 10, 1)
    assert await poll(updated) is None


async def test_tied_dates_page_once_with_series_totals_and_bounded_queries(
    identity_probe_db, tmp_path
):
    engine, factory, _ = identity_probe_db
    async with factory.begin() as s:
        root, series, first = await prepare(s, tmp_path)
        sid = series.id
        issues = [first] + [
            Issue(
                series_id=sid,
                issue_number=n,
                store_date=first.store_date,
                status=IssueStatus.WANTED,
            )
            for n in range(4, 55)
        ]
        s.add_all(issues[1:])
        await s.flush()
        ids = sorted(item.id for item in issues)
        await add_file(s, root, first)
        s.add_all(
            [
                pending(issues[-1], "one"),
                pending(issues[-1], "two"),
                download(issues[-2], DownloadState.DOWNLOADING),
            ]
        )

    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.split()[0].upper())

    pages = []
    costs = []
    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        for page in (1, 2):
            statements.clear()
            async with factory() as s:
                data = await details.load_series_issues_context(
                    s, sid, None, page, user_id=1, sort="release_date"
                )
                assert data["total_pages"] == 2 and data["filtered_total"] == 52
                assert data["owned_count"] == data["downloading_count"] == data["review_count"] == 1
                assert data["wanted_count"] == 50 and data["searchable_count"] == 49
                rows = [i.id for i in data["issues"]]
                assert set(rows) == set(data["issue_actions"]) == set(data["issue_reading_views"])
                pages.append(rows)
                assert not s.dirty
            assert not set(statements).intersection({"UPDATE", "INSERT", "DELETE"})
            costs.append(len(statements))
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    assert pages == [ids[:50], ids[50:]]
    assert costs[0] == costs[1] and costs[0] <= 6


async def test_primary_file_pages_and_reading_agree_with_extra_copy_and_active_download(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    settings = details.get_settings().model_copy(update={"reader_enabled": True})
    monkeypatch.setattr(details, "get_settings", lambda: settings)
    paths = [
        _comic(tmp_path, name, ci="<PageCount>99</PageCount>", mi="<PageCount>101</PageCount>")
        for name in ("first.cbz", "second.cbz")
    ]
    before = [path.read_bytes() for path in paths]
    async with factory.begin() as s:
        root, series, item = await prepare(s, tmp_path)
        sid, iid = series.id, item.id
        primary, extra = [_owned(root, item, path) for path in paths]
        primary.page_count = inspect_archive_page_count(paths[0])
        extra.issue_id, extra.copy_issue_id = None, iid
        extra.storage_mode = LibraryFileStorageMode.REFERENCED
        item.page_count_milli = 32500
        item.page_count_uncertain = True
        s.add_all([primary, extra, download(item, DownloadState.DOWNLOADING)])

    async with factory() as s:
        panel = await details.load_series_issues_context(s, sid, None, 1, user_id=1)
        assert panel["total_issue_count"] == panel["owned_count"] == 1
        assert panel["downloading_count"] == panel["searchable_count"] == 0
        action = await detail_state(s, iid)
        assert panel["issue_actions"][iid] == action
        assert action.status == "owned" and action.active and not action.can_monitor
        issue = await details._load_issue_detail_record(s, iid)
        assert issue.library_file.file_path == str(paths[0])
        assert issue.library_file.page_count == 2
        assert issue.catalog_pages.milli == 32500 and issue.catalog_pages.uncertain
        view = await details._issue_reading_view(s, user_id=1, issue=issue, reader_enabled=True)
        assert panel["issue_reading_views"][iid] == view
        assert view.primary_label == "Read"
        assert not s.dirty
    assert [path.read_bytes() for path in paths] == before
