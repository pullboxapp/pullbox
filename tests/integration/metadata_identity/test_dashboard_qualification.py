"""Offline qualification of Dashboard projections, history and scheduled rollups."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import event, func, select

from pullbox.models import DownloadHistory, DownloadState, Issue, IssueStatus, Series
from pullbox.models.dashboard import DashboardMetricRollup, DashboardStorageSnapshot
from pullbox.models.download import DownloadClientType
from pullbox.models.library import FileFormat, LibraryFile, LibraryFileStorageMode, MatchConfidence
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.dashboard_intelligence_service import DashboardIntelligenceService
from pullbox.services.dashboard_metric_rollups import DASHBOARD_ROLLUP_KEYS
from pullbox.services.pull_list import issue_counts
from pullbox.ui import dashboard_routes as dashboard
from pullbox.ui.formatters import format_filesize, format_issue_number
from pullbox.ui.intervention_context_loaders import load_intervention_queue_context
from tests.integration.metadata_identity.test_dashboard_acquisition import NOW, download, pending
from tests.integration.metadata_identity.test_whats_new_issue_state import add_file, prepare


@pytest.fixture(autouse=True)
def dashboard_dependencies(monkeypatch, identity_probe_db):
    _, factory, _ = identity_probe_db
    # The scheduled writer uses a dedicated transaction, never the reader session.
    monkeypatch.setattr("pullbox.database.get_session_factory", lambda: factory)
    monkeypatch.setattr(dashboard, "_format_filesize", format_filesize)
    monkeypatch.setattr(dashboard, "_format_issue_number", format_issue_number)
    monkeypatch.setattr(dashboard, "_download_client_label", str)


async def read_dashboard(session):
    report = await DashboardIntelligenceService(session).build_dashboard(now=NOW)
    view = await dashboard.build_dashboard_view(session, report)
    assert view.footer.alert_count == len(view.alerts)
    assert view.footer.active_download_count == report.live_pulse.active_downloads
    assert not session.new and not session.dirty and not session.deleted
    return report, view


async def test_download_exception_keeps_exact_number_and_recovery_target(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, _, issue = await prepare(s, tmp_path, number="3A")
        transfer = download(issue, DownloadState.PAUSED)
        s.add(transfer)

    async with factory.begin() as s:
        (row,) = await dashboard.load_dashboard_download_exceptions(s, NOW)
        assert row.detail.startswith("Badrock · #3A ")
        assert row.href == f"/downloads?recovery={transfer.id}"
        # Older records may have only the numeric compatibility value.
        (await s.get(Issue, issue.id)).issue_number_text = None
        await s.flush()
        (legacy,) = await dashboard.load_dashboard_download_exceptions(s, NOW)
        assert legacy.detail.startswith("Badrock · #3 ")
        assert legacy.href == row.href


async def test_transfers_and_registered_copies_agree_with_pull_list_after_reconnect(
    identity_probe_db, tmp_path
):
    engine, factory, _ = identity_probe_db
    states = {
        DownloadClientType.SABNZBD: DownloadState.COMPLETED,
        DownloadClientType.NZBGET: DownloadState.SENT,
        DownloadClientType.QBITTORRENT: DownloadState.PAUSED,
        DownloadClientType.TRANSMISSION: DownloadState.DOWNLOADING,
        DownloadClientType.DELUGE: DownloadState.QUEUED,
        DownloadClientType.DIRECT: DownloadState.RETRY_PENDING,
        DownloadClientType.AIRDCPP: DownloadState.FINALIZING,
    }
    assert set(states) == set(DownloadClientType)
    async with factory.begin() as s:
        root, series, wanted = await prepare(s, tmp_path)
        series.monitored = True
        issues = [
            Issue(series_id=series.id, issue_number=i, status=IssueStatus.WANTED)
            for i in range(4, 4 + len(states))
        ]
        s.add_all(issues)
        await s.flush()
        for issue, (client, state) in zip(issues, states.items(), strict=True):
            transfer = download(issue, state)
            transfer.download_client = client
            s.add(transfer)
        s.add(download(issues[0], DownloadState.QUEUED))

    await engine.dispose()
    async with factory.begin() as s:
        report, view = await read_dashboard(s)
        counts = (await s.execute(select(issue_counts()))).one()
        assert counts.downloading_count == report.library.active == len(states)
        assert counts.wanted_count == report.library.wanted == 1
        assert view.footer.active_download_count == len(states)
        assert {x.state_label for x in view.download_exceptions} == {"Paused", "Retry pending"}
        for transfer in await s.scalars(select(DownloadHistory)):
            transfer.state = DownloadState.COMPLETED
            transfer.imported_at = NOW
        for issue in issues:
            await add_file(s, root, issue)
        s.add(
            LibraryFile(
                library_root_id=root.id,
                copy_issue_id=issues[0].id,
                storage_mode=LibraryFileStorageMode.REFERENCED,
                file_name="copy.cbz",
                file_path=str(tmp_path / "copy.cbz"),
                file_size=11,
                file_modified_at=NOW,
                file_format=FileFormat.CBZ,
                match_confidence=MatchConfidence.MANUAL,
            )
        )

    await engine.dispose()
    async with factory() as s:
        report, view = await read_dashboard(s)
        counts = (await s.execute(select(issue_counts()))).one()
        assert report.library.owned == counts.owned_count == len(states)
        assert report.library.size_bytes == 10 * len(states) + 11
        assert report.library.active == counts.downloading_count == 0
        assert not view.download_exceptions
        assert view.footer.completion_percent == round(100 * len(states) / (len(states) + 1))
        assert (await s.get(Issue, wanted.id)).status == IssueStatus.WANTED


async def test_review_and_recovery_links_follow_the_remaining_run(identity_probe_db, tmp_path):
    engine, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, first, issue = await prepare(s, tmp_path)
        other = Series(title=first.title, sort_title=first.sort_title, year_start=1990)
        s.add(other)
        await s.flush()
        second = Issue(series_id=other.id, issue_number=3, status=IssueStatus.SKIPPED)
        s.add(second)
        await s.flush()
        first_match, second_match = pending(issue, "a"), pending(second, "b")
        recovery = pending(issue, "repair", source_kind="client_file", failure_class="metadata")
        s.add_all([first_match, second_match, recovery])

    async def follow(s, alert):
        url = urlsplit(alert.href)
        assert url.path == "/intervention"
        query = parse_qs(url.query)
        lane = {"queue": "review", "recovery": "recovery"}[query["tab"][0]]
        page = await load_intervention_queue_context(
            s, lane=lane, search_query=query.get("search", [None])[0]
        )
        return {row.id for row in page["pending_matches"]}

    async with factory.begin() as s:
        report, view = await read_dashboard(s)
        assert report.review_debt.pending_matches == 2
        alerts = {a.key: a for a in view.alerts}
        assert await follow(s, alerts["review-matches"]) == {first_match.id, second_match.id}
        assert await follow(s, alerts["download-recovery"]) == {recovery.id}
        for entry in (first_match, recovery):
            (await s.get(PendingMatch, entry.id)).status = PendingMatchStatus.REJECTED
    await engine.dispose()
    async with factory() as s:
        report, view = await read_dashboard(s)
        assert report.live_pulse.pending_decisions == 1
        alerts = {a.key: a for a in view.alerts}
        assert "download-recovery" not in alerts
        assert f"search=series:{other.id}" in alerts["review-matches"].href
        assert await follow(s, alerts["review-matches"]) == {second_match.id}


async def test_scheduled_hourly_baseline_survives_retry_and_reader_restart(
    identity_probe_db, tmp_path
):
    engine, factory, _ = identity_probe_db
    start = NOW - timedelta(days=7)
    async with factory.begin() as s:
        root, series, issue = await prepare(s, tmp_path)
        await add_file(s, root, issue)

    # Both attempts must land in the same hour, even after a reconnect.
    for at in (start, start + timedelta(minutes=1)):
        await engine.dispose()
        async with factory() as s:
            await DashboardIntelligenceService(s).capture_rollups(now=at)

    async with factory.begin() as s:
        rows = (
            await s.execute(select(DashboardMetricRollup.metric_key, DashboardMetricRollup.value))
        ).all()
        assert len(rows) == len(DASHBOARD_ROLLUP_KEYS)
        assert dict(rows)["library_bytes"] == 10
        assert dict(rows)["owned_issues"] == 1
        assert await s.scalar(select(func.count(DashboardStorageSnapshot.id))) == 1
        first = await s.scalar(select(LibraryFile))
        first.file_modified_at = NOW - timedelta(minutes=10)
        added = Issue(series_id=series.id, issue_number=4, status=IssueStatus.OWNED)
        s.add(added)
        await s.flush()
        await add_file(s, root, added)

    await engine.dispose()
    async with factory() as s:
        _, view = await read_dashboard(s)
        changes = {card.key: card.delta_label for card in view.scoreboard}
        assert changes["library-size"] == "+10 B in 7 days"
        assert changes["issues-owned"] == "+1 in 7 days"
        assert await s.scalar(select(func.count(DashboardMetricRollup.id))) == len(rows)


async def test_parallel_dashboard_reads_have_bounded_query_cost_and_no_writes(
    identity_probe_db, tmp_path, monkeypatch
):
    engine, factory, _ = identity_probe_db
    # Hold volume usage constant while the database and other tests write to disk.
    monkeypatch.setattr(
        "pullbox.services.dashboard_intelligence_service.shutil.disk_usage",
        lambda _path: SimpleNamespace(total=10000, used=3000, free=7000),
    )
    async with factory.begin() as s:
        _, _, issue = await prepare(s, tmp_path)
        s.add(pending(issue, "one"))

    statements = []

    def record(conn, cursor, statement, parameters, context, many):
        statements.append(statement.split(None, 1)[0].upper())

    async def read():
        async with factory() as s:
            report, view = await read_dashboard(s)
            return report.live_pulse.pending_decisions, view.revision

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        assert (await read())[0] == 1
        cost = len(statements)
        assert set(statements) <= {"SELECT", "WITH"}
        async with factory.begin() as s:
            issues = [
                Issue(series_id=issue.series_id, issue_number=i, status=IssueStatus.WANTED)
                for i in range(4, 104)
            ]
            s.add_all(issues)
            await s.flush()
            s.add_all(pending(item, f"choice-{item.id}") for item in issues)
        await engine.dispose()
        statements.clear()
        pages = await asyncio.gather(*(read() for _ in range(6)))
        assert len(set(pages)) == 1
        assert pages[0][0] == 101
        assert set(statements) <= {"SELECT", "WITH"}
        assert len(statements) == 6 * cost
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    async with factory() as s:
        assert await s.scalar(select(func.count(DashboardMetricRollup.id))) == 0
        assert await s.scalar(select(func.count(DashboardStorageSnapshot.id))) == 0
