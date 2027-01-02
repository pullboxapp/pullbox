"""Read-only library summaries, download snapshots and local release discovery."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, IssueStatus, LibraryRoot, Series, SeriesExternalIdentity
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.pending_match import PendingMatch
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcResolutionState
from pullbox.models.whats_new import WhatsNewReleaseCache
from pullbox.services.submission_guard import AIRDC_RETRY_PENDING
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from tests.integration.metadata_identity.test_api_v2_foundation import access as access
from tests.integration.metadata_identity.test_api_v2_foundation import issue_key
from tests.integration.metadata_identity.test_api_v2_foundation import sec_db as sec_db
from tests.integration.metadata_identity.test_whats_new_issue_state import (
    DAY,
    add_download,
    add_file,
    prepare,
    release,
)

pytest_plugins = ["conftest_security"]
ROUTES = ("/pull-list", "/whats-new", "/downloads")


async def test_overview_grants_and_no_commands(authenticated_client, unauthenticated_client):
    guest = unauthenticated_client
    key, _ = await issue_key(authenticated_client, ["library:read"])
    other, _ = await issue_key(authenticated_client, ["reading:read"])
    ops = (await guest.get("/api/v2/capabilities", headers=key)).json()["operations"]
    for suffix in ROUTES:
        path = "/api/v2" + suffix
        expected = ["GET " + path]
        assert sorted(op for op in ops if op.split(" ")[1].startswith(path)) == expected
        assert (await authenticated_client.get(path)).status_code == 401
        assert (await guest.get(path, headers=other)).status_code == 403
        assert (await guest.post(path, headers=key)).status_code == 405
        assert (await guest.get(path + "?refresh=true", headers=key)).status_code == 422
        result = await guest.get(path, headers=key)
        assert result.status_code == 200 and "no-store" in result.headers["cache-control"]


async def test_downloads_are_safe_paged_snapshots(access, sec_db, tmp_path):
    now = datetime(2026, 10, 1, tzinfo=UTC)
    async with sec_db.begin() as db:
        _, series, issue = await prepare(db, tmp_path, number="3A")

        def add(state, client=DownloadClientType.SABNZBD, **fields):
            row = DownloadHistory(
                issue_id=issue.id,
                title="private-value.cbz",
                download_url="https://private-value.invalid/",
                download_client=client,
                state=state,
                created_at=now,
                updated_at=now,
                **fields,
            )
            db.add(row)
            return row

        active = add(
            DownloadState.DOWNLOADING,
            DownloadClientType.QBITTORRENT,
            file_size=1234,
            external_id="private-value",
        )
        add(DownloadState.PAUSED, DownloadClientType.DIRECT)
        add(DownloadState.RETRY_PENDING, DownloadClientType.AIRDCPP)
        add(DownloadState.QUEUED, DownloadClientType.AIRDCPP, error_message=AIRDC_RETRY_PENDING)
        held = add(DownloadState.QUEUED, submission_hold={"manual": True, "id": "private-value"})
        add(DownloadState.COMPLETED, downloaded_path="/private-value")
        add(DownloadState.FAILED, error_message="private-value")
        add(DownloadState.FAILED, error_message="Cancelled by user")
        # Imported copies and post-processing failures belong to another workflow.
        add(DownloadState.COMPLETED, imported_at=now)
        add(DownloadState.FAILED, downloaded_path="/private-value")
        add(DownloadState.FAILED, DownloadClientType.DIRECT, final_path="/private-value")
        add(DownloadState.IMPORTED)
        add(DownloadState.POST_PROCESSING)

    first = await access("/downloads?limit=3")
    assert first["total"] == 5 and first["has_more"]
    assert [item["state"] for item in first["items"]] == [
        "needs_review",
        "confirming",
        "retry_pending",
    ]
    last = await access("/downloads?view=queue&offset=3&limit=2")
    assert not last["has_more"]
    paused, item = last["items"]
    assert paused["state"] == "paused" and paused["protocol"] == "direct"
    assert item == {
        "id": active.id,
        "series_id": series.id,
        "series_title": series.title,
        "issue_id": issue.id,
        "number": "3A",
        "state": "downloading",
        "protocol": "torrent",
        "size_bytes": 1234,
        "created_at": "2026-10-01T00:00:00Z",
        "updated_at": "2026-10-01T00:00:00Z",
    }
    history = await access("/downloads?view=history")
    assert history["total"] == 3
    assert [item["state"] for item in history["items"]] == ["cancelled", "failed", "completed"]
    async with sec_db() as db:
        saved = await db.get(DownloadHistory, held.id)
        assert saved.state == DownloadState.QUEUED
        assert saved.submission_hold == held.submission_hold and saved.updated_at == now


async def test_download_bounds_and_permissions(access):
    await access("/downloads", key="health", status=403)
    for query in ("limit=201", "offset=-1", "view=all", "cancel=1"):
        await access("/downloads?" + query, status=422)
    assert (await access("/downloads"))["items"] == []


async def test_pull_list_summary_preserves_all_ten_totals_when_filtered(
    access, authenticated_client, sec_db, tmp_path
):
    # Distinct totals catch swapped columns in the positional summary mapping.
    async with sec_db.begin() as db:
        root = LibraryRoot(name="Comics", path=str(tmp_path))
        arc = StoryArc(name="Crossover", monitored=True)
        db.add_all([root, arc])

        def add_run(title, statuses, *, monitored=True):
            series = Series(title=title, sort_title=title, monitored=monitored)
            issues = [
                Issue(series=series, issue_number=n, status=status)
                for n, status in enumerate(statuses, 1)
            ]
            db.add_all(issues)
            return issues

        owned = add_run("Complete", [IssueStatus.OWNED] * 6)
        active = [
            add_run(title, [IssueStatus.WANTED] * 3 + [IssueStatus.DOWNLOADING])
            for title in ("First", "Second")
        ]
        add_run("Waiting", [IssueStatus.WANTED] * 2)
        paused = add_run(
            "Paused", [IssueStatus.SKIPPED] * 9 + [IssueStatus.UNKNOWN] * 2, monitored=False
        )
        await db.flush()
        for issue in owned:
            await add_file(db, root, issue)
        for run in active:
            await add_download(db, run[-1], DownloadState.DOWNLOADING)
        for n, issue in enumerate(paused[:9], 1):
            db.add(
                IssueStoryArc(
                    story_arc_id=arc.id,
                    issue_id=issue.id,
                    sequence_number=n,
                    source_ordinal=n,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                )
            )
        for issue in paused[:5]:
            db.add(
                PendingMatch(
                    issue_id=issue.id,
                    release_title=f"Candidate {issue.id}",
                    download_url=f"https://example.test/{issue.id}",
                    confidence="medium",
                )
            )

    page = await access("/pull-list?filter=paused")
    assert page["total"] == 1
    assert page["summary"] == {
        "monitored_series": 4,
        "paused_series": 1,
        "wanted_series": 3,
        "total_wanted": 8,
        "downloading_series": 2,
        "owned_issues": 6,
        "monitored_issues": 16,
        "review_total": 7,
        "arc_total": 9,
        "review_arc_total": 5,
        "completion_pct": 38,
    }
    # The HTML gauge uses the raw counts, before API validation can coerce them.
    rendered = await authenticated_client.get("/pull-list?filter=paused")
    assert rendered.status_code == 200
    assert "8 total wanted" in rendered.text


async def test_pull_list_uses_real_ownership_and_keeps_paused_reviews(access, sec_db, tmp_path):
    call = access
    async with sec_db.begin() as db:
        root, series, issue = await prepare(db, tmp_path)
        series.monitored = True
        await add_file(db, root, issue)
        other = Series(title="100% Comics", sort_title="Comics", monitored=True)
        paused = Series(title="Paused", sort_title="Paused", monitored=False)
        db.add_all([other, paused])
        await db.flush()
        db.add_all(
            [
                Issue(series_id=other.id, issue_number=1, status=IssueStatus.WANTED),
                Issue(series_id=paused.id, issue_number=1, status=IssueStatus.OWNED),
            ]
        )
    first = await call("/pull-list?limit=1", key="read")
    assert first["total"] == 2 and first["has_more"]
    assert first["items"][0]["series_id"] == series.id
    assert first["items"][0]["completion_pct"] == 100
    summary = first["summary"]
    assert (
        summary["monitored_series"],
        summary["paused_series"],
        summary["total_wanted"],
        summary["review_total"],
    ) == (2, 1, 1, 1)
    assert summary["completion_pct"] == 50
    for query, expected in [
        ("filter=paused", paused),
        ("filter=review", paused),
        ("filter=complete", series),
        ("filter=wanted", other),
        ("q=%25", other),
        ("q=2026", series),
        ("offset=1", other),
        ("sort=-wanted&limit=1", other),
    ]:
        page = await call("/pull-list?" + query)
        assert [row["series_id"] for row in page["items"]] == [expected.id]
        assert page["summary"] == summary
    for query in ("filter=arcs", "offset=50"):
        assert not (await call("/pull-list?" + query))["items"]
    for query in ("filter=all", "sort=bad", "limit=101", "offset=-1"):
        await call("/pull-list?" + query, status=422)


def listing(**kw):
    return {
        **release(),
        "title": "Badrock #3",
        "display_title": "Badrock #3",
        "store_date": DAY.isoformat(),
        "locg_url": "https://leagueofcomicgeeks.com/comic/8204875/badrock-3",
        "cover_url": "https://private-value/art",
        "publisher": {"name": "Image Comics"},
        "debug": "private-value",
        **kw,
    }


async def test_empty_stale_and_historical_feeds_do_not_trigger_refresh(access, sec_db):
    call = access
    for window in ("current", "upcoming"):
        empty = await call("/whats-new?window=" + window, key="read")
        assert empty["cache"]["status"] == "missing" and empty["items"] == []
    cache = WhatsNewCacheService(now_func=lambda: datetime.now(UTC) - timedelta(days=1))
    async with sec_db.begin() as db:
        await cache.upsert_current_week(
            db,
            store_date=DAY,
            payload={
                "store_date": DAY.isoformat(),
                "issues": [listing(), listing(store_date="2024-01-01")],
            },
        )
    latest = await call("/whats-new")
    assert latest["cache"]["status"] == "stale" and latest["total"] == 1
    assert (await call("/whats-new?date=" + DAY.isoformat())) == latest
    assert (await call("/whats-new?date=2024-01-01"))["cache"]["status"] == "missing"
    assert (await call("/whats-new?window=upcoming"))["cache"]["status"] == "missing"
    for query in ("window=other", "sort=no", "limit=101", "date=bad"):
        await call("/whats-new?" + query, status=422)
    async with sec_db() as db:
        assert len((await db.scalars(select(WhatsNewReleaseCache))).all()) == 1


async def test_release_groups_before_paging_and_verifies_library_identity(access, sec_db, tmp_path):
    call = access
    primary = listing()
    variant = listing(
        locg_issue_id=8204876,
        locg_url=primary["locg_url"] + "?variant=8204876",
        display_title="Artist Cover B",
    )
    reprint = listing(title="Badrock #3 Second Printing", display_title="Second Printing")
    payload = {"store_date": DAY.isoformat(), "issues": [variant, primary, reprint]}
    async with sec_db.begin() as db:
        root, series, issue = await prepare(db, tmp_path)
        await add_file(db, root, issue)
        db.add(
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace=IdentityNamespace.LOCG,
                external_id="210209",
                verification_state=IdentityVerificationState.VERIFIED,
                evidence_kind=IdentityEvidenceKind.USER_SELECTION,
            )
        )
        await WhatsNewCacheService().upsert_current_week(db, store_date=DAY, payload=payload)
    result = await call("/whats-new?limit=1", key="read")
    assert result["total"] == 2 and result["has_more"] and result["cache"]["status"] == "fresh"
    item = result["items"][0]
    assert item["locg_issue_id"] == "8204875" and item["variant_count"] == 1
    assert (item["series_id"], item["issue_id"], item["state"]) == (series.id, issue.id, "owned")
    assert "cover_url" not in item and "locg_url" not in item
    printing = (await call("/whats-new?offset=1"))["items"][0]
    assert printing["state"] == "printing" and printing["issue_id"] is None
    assert (await call("/whats-new?q=artist&publisher=image%20comics"))["items"] == [item]
    assert (await call("/whats-new?publisher=Marvel"))["total"] == 0
    async with sec_db() as db:
        assert (await db.scalar(select(WhatsNewReleaseCache))).payload == payload


async def test_upcoming_date_filter_uses_week_not_individual_store_day(access, sec_db):
    call = access
    day = DAY.isoformat()
    later = (DAY + timedelta(days=7)).isoformat()
    weeks = [
        {"store_date": day, "issues": [listing(store_date="2026-10-01", issue_number="3A")]},
        {"store_date": later, "issues": [listing(store_date=later, display_title="Another book")]},
    ]
    async with sec_db.begin() as db:
        await WhatsNewCacheService().upsert_upcoming(db, payload={"weeks": weeks})
    query = "/whats-new?window=upcoming"
    page = await call(query + "&sort=date&limit=1")
    assert page["weeks"] == [day, later] and page["total"] == 2 and page["has_more"]
    filtered = await call(query + "&date=" + day)
    assert filtered["total"] == 1
    assert filtered["items"][0]["store_date"] == "2026-10-01"
    assert filtered["items"][0]["number"] == "3A"
    assert not (await call(query + "&date=2026-10-01"))["items"]
