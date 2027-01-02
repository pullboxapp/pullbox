"""Phase 15: read-only library summaries and local release discovery."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, IssueStatus, Series, SeriesExternalIdentity
from pullbox.models.dashboard import DashboardMetricRollup, DashboardStorageSnapshot
from pullbox.models.whats_new import WhatsNewReleaseCache
from pullbox.services.dashboard_intelligence_service import DashboardIntelligenceService
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from tests.integration.metadata_identity.test_api_v2_foundation import issue_key
from tests.integration.metadata_identity.test_api_v2_metadata import access as access
from tests.integration.metadata_identity.test_api_v2_metadata import sec_db as sec_db
from tests.integration.metadata_identity.test_whats_new_issue_state import (
    DAY,
    add_file,
    prepare,
    release,
)

pytest_plugins = ["conftest_security"]
ROUTES = ("/dashboard", "/pull-list", "/whats-new")


async def test_overview_grants_and_no_commands(authenticated_client, unauthenticated_client):
    guest = unauthenticated_client
    key, _ = await issue_key(authenticated_client, ["read"])
    other, _ = await issue_key(authenticated_client, ["reading:read", "admin"])
    ops = (await guest.get("/api/v2/capabilities", headers=key)).json()["operations"]
    for suffix in ROUTES:
        path = "/api/v2" + suffix
        expected = ["GET " + path]
        if suffix == "/whats-new":
            expected.append("GET " + path + "/watches")
        assert sorted(op for op in ops if op.split(" ")[1].startswith(path)) == expected
        assert (await authenticated_client.get(path)).status_code == 401
        assert (await guest.get(path, headers=other)).status_code == 403
        assert (await guest.post(path, headers=key)).status_code == 405
        assert (await guest.get(path + "?refresh=true", headers=key)).status_code == 422
        result = await guest.get(path, headers=key)
        assert result.status_code == 200 and "no-store" in result.headers["cache-control"]


async def test_dashboard_summary_matches_registered_files_without_writes(
    access, sec_db, tmp_path, monkeypatch
):
    call, _ = access
    async with sec_db.begin() as db:
        root, series, issue = await prepare(db, tmp_path / "private-value")
        series.monitored = True
        await add_file(db, root, issue)
        db.add(Issue(series_id=series.id, issue_number=4, status=IssueStatus.WANTED))
    for name in ("_ensure_daily_storage_snapshot", "_persist_rollups"):
        monkeypatch.setattr(
            DashboardIntelligenceService, name, AsyncMock(side_effect=AssertionError)
        )
    data = await call("/dashboard", key="read")
    assert data["library"]["total"] == 2
    assert data["library"]["owned"] == data["library"]["wanted"] == 1
    assert data["library"]["size_bytes"] == 10
    assert data["live_pulse"]["active_downloads"] == 0
    assert not {"storage", "reading", "recent_activity", "files"} & data.keys()
    assert all(set(row) == {"key", "state", "score"} for row in data["priorities"])
    async with sec_db() as db:
        assert await db.scalar(select(DashboardStorageSnapshot)) is None
        assert await db.scalar(select(DashboardMetricRollup)) is None


async def test_pull_list_uses_real_ownership_and_keeps_paused_reviews(access, sec_db, tmp_path):
    call, _ = access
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
    call, _ = access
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
    call, _ = access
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
    call, _ = access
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
