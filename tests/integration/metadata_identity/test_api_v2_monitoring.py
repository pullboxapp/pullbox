"""Reviewed Pull List and What's New actions on disposable libraries."""

from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.core.api_keys import ApiScope
from pullbox.models import Issue, IssueStatus, Series
from pullbox.models.library import LibraryRoot
from pullbox.models.series_interest import SeriesInterest, SeriesInterestState
from pullbox.services.auth_service import AuthService
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from tests.api.test_whats_new_find_add_api import actions_enabled as actions_enabled
from tests.integration.metadata_identity.test_api_v2_metadata import sec_db as sec_db
from tests.ui.test_whats_new_ui_routes import _issue_summary

pytest_plugins = ["conftest_security"]
WATCH = "/whats-new/watches"


@pytest.fixture
async def review(unauthenticated_client, sec_db, sec_user, actions_enabled):
    scopes = [ApiScope.READ, ApiScope.LIBRARY, ApiScope.ACQUISITION]
    async with sec_db.begin() as db:
        keys = {}
        for name, grants in (
            ("read", scopes[:1]),
            ("library", scopes[:2]),
            ("acquire", scopes[::2]),
            ("no_read", scopes[1:]),
            ("other", scopes),
            ("full", scopes),
        ):
            secret, _ = await AuthService.generate_api_key(db, sec_user.id, name, scopes=grants)
            keys[name] = {"X-API-Key": secret}

    async def call(path, body=None, *, key="full", status=200):
        response = await unauthenticated_client.request(
            "GET" if body is None else "POST", "/api/v2" + path, headers=keys[key], json=body
        )
        assert response.status_code == status, (path, response.text[:260])
        if status == 200 and path != "/capabilities":
            assert "no-store" in response.headers["cache-control"]
        for hidden in (
            "last_actor",
            "fingerprint",
            "tmp/",
            "cover_url",
            "locg_url",
            "target_library_root_id",
        ):
            assert hidden not in response.text
        return response.json()

    return call


def approve(preview, **fields):
    return {**fields, "confirmation": preview["confirmation"], "confirm": True}


async def test_review_grants_and_strict_bodies(review):
    ops = (await review("/capabilities"))["operations"]
    for action in ("/pull-list/{series_id}/monitoring", WATCH, WATCH + "/{watch_id}/cancel"):
        for step in ("/preview", "/confirm"):
            assert "POST /api/v2" + action + step in ops
            path = action.replace("{series_id}", "1").replace("{watch_id}", "1") + step
            for key in ("read", "library", "acquire", "no_read"):
                await review(path, {}, key=key, status=403)
    await review(WATCH, key="no_read", status=403)
    await review(WATCH + "?limit=201", status=422)
    await review("/pull-list/1/monitoring/preview", {"monitored": 1}, status=422)
    await review(WATCH + "/1/cancel/preview", {"confirm": True}, status=422)


async def test_pause_resume_protects_skips_and_requires_separate_acquisition(
    review, sec_db, monkeypatch
):
    bus = AsyncMock()
    monkeypatch.setattr("pullbox.services.api_monitoring.get_event_bus", lambda: bus)
    async with sec_db.begin() as db:
        series = Series(title="Capes", sort_title="Capes", monitored=True)
        db.add(series)
        await db.flush()
        issues = [
            Issue(series_id=series.id, issue_number=1, status=IssueStatus.WANTED),
            Issue(
                series_id=series.id, issue_number=2, status=IssueStatus.SKIPPED, manual_skip=True
            ),
            Issue(series_id=series.id, issue_number=3, status=IssueStatus.OWNED),
            Issue(series_id=series.id, issue_number=4, status=IssueStatus.DOWNLOADING),
        ]
        db.add_all(issues)
    path = f"/pull-list/{series.id}/monitoring"
    pause = await review(path + "/preview", {"monitored": False})
    assert pause["issue_changes"] == 1 and not pause["requires_acquisition_confirmation"]
    decision = approve(pause, monitored=False)
    await review(path + "/confirm", decision, key="other", status=409)
    await review(path + "/confirm", {**decision, "confirm": False}, status=422)
    async with sec_db() as db:
        assert (await db.get(Series, series.id)).monitored
    assert not (await review(path + "/confirm", decision))["monitored"]
    await review(path + "/confirm", decision, status=409)
    resume = await review(path + "/preview", {"monitored": True})
    assert resume["issue_changes"] == 1 and resume["requires_acquisition_confirmation"]
    confirm = approve(resume, monitored=True)
    await review(path + "/confirm", confirm, status=422)
    await review(path + "/confirm", {**confirm, "confirm_acquisition": 1}, status=422)
    bus.emit.assert_not_awaited()
    result = await review(path + "/confirm", {**confirm, "confirm_acquisition": True})
    assert result["monitored"] and result["issue_changes"] == 1
    await review(path + "/confirm", decision, status=409)
    bus.emit.assert_awaited_once()
    assert bus.emit.await_args.args[0].issue_id == issues[0].id
    async with sec_db() as db:
        assert list(await db.scalars(select(Issue.status).order_by(Issue.id))) == [
            i.status for i in issues
        ]


async def test_equal_counts_do_not_authorize_different_issues(review, sec_db):
    async with sec_db.begin() as db:
        series = Series(title="Capes", sort_title="Capes", monitored=True)
        db.add(series)
        await db.flush()
        issue = Issue(series_id=series.id, issue_number=1, status=IssueStatus.WANTED)
        db.add(issue)
    path = f"/pull-list/{series.id}/monitoring"
    preview = await review(path + "/preview", {"monitored": False})
    async with sec_db.begin() as db:
        (await db.get(Issue, issue.id)).status = IssueStatus.OWNED
        db.add(Issue(series_id=series.id, issue_number=2, status=IssueStatus.WANTED))
    await review(path + "/confirm", approve(preview, monitored=False), status=409)
    async with sec_db() as db:
        assert (await db.get(Series, series.id)).monitored


async def test_changed_during_apply_rolls_back_before_event(review, sec_db, monkeypatch):
    from pullbox.services import api_monitoring

    async with sec_db.begin() as db:
        series = Series(title="Capes", sort_title="Capes", monitored=False)
        db.add(series)
        await db.flush()
        issue = Issue(series_id=series.id, issue_number=1, status=IssueStatus.SKIPPED)
        db.add(issue)
    path = f"/pull-list/{series.id}/monitoring"
    plan = await review(path + "/preview", {"monitored": True})
    assert plan["issue_changes"] == 1
    bus = AsyncMock()
    monkeypatch.setattr(api_monitoring, "get_event_bus", lambda: bus)
    transition = api_monitoring.transition_issues

    async def changed(db, ids, *, enabled):
        (await db.get(Issue, issue.id)).manual_skip = True
        await db.flush()
        return await transition(db, ids, enabled=enabled)

    monkeypatch.setattr(api_monitoring, "transition_issues", changed)
    await review(
        path + "/confirm", approve(plan, monitored=True, confirm_acquisition=True), status=409
    )
    bus.emit.assert_not_awaited()
    async with sec_db() as db:
        assert not (await db.get(Series, series.id)).monitored
        saved = await db.get(Issue, issue.id)
        assert not saved.manual_skip and saved.status == IssueStatus.SKIPPED


@pytest.fixture
async def release(sec_db, tmp_path):
    future = (date.today() + timedelta(days=7)).isoformat()
    row = {**_issue_summary(), "store_date": future}
    destination = tmp_path / "comics"
    destination.mkdir()
    async with sec_db.begin() as db:
        root = LibraryRoot(
            name="Comics", path=str(destination), enabled=True, allow_managed_writes=True
        )
        db.add(root)
        await WhatsNewCacheService().upsert_upcoming(
            db, payload={"weeks": [{"store_date": future, "issues": [row]}]}
        )
    return {
        "window": "upcoming",
        "locg_series_id": "180901",
        "locg_issue_id": "1514020",
        "library_root_id": root.id,
    }


async def test_watch_cancel_rewatch_with_review(review, release, sec_db, tmp_path):
    plan = await review(WATCH + "/preview", release)
    assert plan["title"] == "Absolute Flash" and plan["requires_acquisition_confirmation"]
    assert plan["library_root_name"] == "Comics"
    confirm = approve(plan, **release)
    await review(WATCH + "/confirm", confirm, status=422)
    confirm["confirm_acquisition"] = True
    await review(WATCH + "/confirm", confirm, key="other", status=409)
    await review(WATCH + "/confirm", {**confirm, "locg_series_id": "180902"}, status=409)
    assert not (await review(WATCH, key="read"))["items"]
    watch = await review(WATCH + "/confirm", confirm)
    assert watch["state"] == "watching" and watch["library_root_id"] == release["library_root_id"]
    await review(WATCH + "/confirm", confirm, status=409)
    assert (await review(WATCH + "?limit=1", key="read"))["items"] == [watch]
    path = f"{WATCH}/{watch['id']}/cancel"
    cancel = await review(path + "/preview", {})
    assert cancel["watch"] == watch
    await review(path + "/confirm", approve(cancel), key="other", status=409)
    assert (await review(path + "/confirm", approve(cancel)))["state"] == "cancelled"
    assert (await review(WATCH))["total"] == 0
    await review(WATCH + "/confirm", confirm, status=409)
    again = await review(WATCH + "/preview", release)
    assert (await review(WATCH + "/confirm", approve(again, **release, confirm_acquisition=True)))[
        "id"
    ] == watch["id"]
    await review(path + "/confirm", approve(cancel), status=409)
    async with sec_db() as db:
        assert await db.scalar(select(Series.id)) is None
        assert await db.scalar(select(SeriesInterest.state)) == SeriesInterestState.WATCHING
    assert not list((tmp_path / "comics").iterdir())


async def test_current_release_and_action_gate(review, sec_db, release, monkeypatch):
    from pullbox.config import get_settings

    async with sec_db.begin() as db:
        cache = WhatsNewCacheService()
        await db.delete(await cache.get_upcoming(db))
        day = date.today() + timedelta(days=1)
        payload = {
            "store_date": day.isoformat(),
            "issues": [{**_issue_summary(), "store_date": day.isoformat()}],
        }
        await cache.upsert_current_week(db, store_date=day, payload=payload)
    await review(WATCH + "/preview", release, status=409)
    selection = {**release, "window": "current"}
    plan = await review(WATCH + "/preview", selection)
    assert plan["store_date"] == day.isoformat()
    request = approve(plan, **selection, confirm_acquisition=True)
    disabled = get_settings().model_copy(update={"metadata_whats_new_actions_enabled": False})
    with monkeypatch.context() as flags:
        flags.setattr("pullbox.api.v2.monitoring.get_settings", lambda: disabled)
        await review(WATCH, status=404)
        await review(WATCH + "/confirm", request, status=404)
    async with sec_db.begin() as db:
        await cache.upsert_current_week(db, store_date=day + timedelta(days=7), payload=payload)
    await review(WATCH + "/confirm", request, status=409)
    assert (await review(WATCH))["total"] == 0


async def test_expired_review_and_held_wanted_issues(review, sec_db, monkeypatch):
    from itsdangerous import TimestampSigner

    async with sec_db.begin() as db:
        series = Series(title="Capes", sort_title="Capes", monitored=False)
        db.add(series)
        await db.flush()
        db.add(Issue(series_id=series.id, issue_number=1, status=IssueStatus.WANTED))
    path = f"/pull-list/{series.id}/monitoring"
    with monkeypatch.context() as clock:
        clock.setattr(TimestampSigner, "get_timestamp", lambda _: 1)
        preview = await review(path + "/preview", {"monitored": True})
    assert preview["issue_changes"] == 0 and preview["reactivated"] == 1
    await review(
        path + "/confirm", approve(preview, monitored=True, confirm_acquisition=True), status=409
    )
    async with sec_db() as db:
        assert not (await db.get(Series, series.id)).monitored


@pytest.mark.parametrize(
    "change",
    ["older", "updated", "root", "binding", "published", "unavailable", "variant", "conflict"],
)
async def test_watch_rechecks_release_and_destination(review, release, sec_db, change, tmp_path):
    preview = await review(WATCH + "/preview", release)
    async with sec_db.begin() as db:
        feed = await WhatsNewCacheService().get_upcoming(db)
        root = await db.get(LibraryRoot, release["library_root_id"])
        if change == "older":
            feed.fetched_at = datetime.now(UTC) - timedelta(days=90)
        elif change == "updated":
            feed.payload = {**feed.payload, "count": 2}
        elif change == "root":
            folder = tmp_path / "new"
            folder.mkdir()
            root.path = str(folder)
        elif change == "unavailable":
            root.enabled = False
        else:
            week = feed.payload["weeks"][0]
            row = {**week["issues"][0]}
            if change == "binding":
                row["title"] = row["display_title"] = "Absolute Flash TPB"
                row["issue_number"] = None
            elif change == "variant":
                row["locg_url"] = "https://leagueofcomicgeeks.com/comic/99/flash?variant=1514020"
            elif change == "conflict":
                row["locg_series_id"] = 180902
            else:
                row["store_date"] = date.today().isoformat()
            feed.payload = {"weeks": [{**week, "issues": [row]}]}
    await review(
        WATCH + "/confirm", approve(preview, **release, confirm_acquisition=True), status=409
    )
    if change not in ("root", "updated"):
        await review(WATCH + "/preview", release, status=409)
    assert (await review(WATCH))["total"] == 0


async def test_cancel_needs_confirmation_without_feed_but_never_promoted(review, release, sec_db):
    plan = await review(WATCH + "/preview", release)
    watch = await review(WATCH + "/confirm", approve(plan, **release, confirm_acquisition=True))
    path = f"{WATCH}/{watch['id']}/cancel"
    old = await review(path + "/preview", {})
    async with sec_db.begin() as db:
        await db.delete(await WhatsNewCacheService().get_upcoming(db))
        (await db.get(SeriesInterest, watch["id"])).state = SeriesInterestState.NEEDS_CONFIRMATION
    await review(path + "/confirm", approve(old), status=409)
    plan = await review(path + "/preview", {})
    assert plan["watch"]["state"] == "needs_confirmation"
    async with sec_db.begin() as db:
        (await db.get(SeriesInterest, watch["id"])).state = SeriesInterestState.PROMOTED
    await review(path + "/confirm", approve(plan), status=409)
    await review(path + "/preview", {}, status=409)
