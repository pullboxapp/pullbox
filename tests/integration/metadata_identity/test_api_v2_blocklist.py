"""Scoped Blocklist reads and single-entry unblocking using offline release evidence."""

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from pullbox.models import Issue, Series
from pullbox.models.blocklist import BlocklistEntry, BlocklistReason
from pullbox.models.config import SystemConfig
from pullbox.models.pending_match import InterventionDecision
from pullbox.services.blocklist_service import BlocklistService as Blocks
from pullbox.services.intervention_decisions import reject_title
from tests.integration.metadata_identity.test_api_v2_acquisition import call as call
from tests.integration.metadata_identity.test_api_v2_acquisition import offline as offline
from tests.integration.metadata_identity.test_api_v2_acquisition import sec_db as sec_db
from tests.integration.metadata_identity.test_dashboard_acquisition import pending
from tests.integration.metadata_identity.test_whats_new_issue_state import prepare

pytest_plugins = ["conftest_security"]
PATH = "/blocklist"
TITLE = "Badrock 0.5 (2026)"
ROUTES = {"route:first", "route:second"}


async def seed(db, tmp_path):
    _, series, issue = await prepare(db, tmp_path, number="0.5")
    old = Series(title="Old parent", sort_title="Old parent")
    db.add(old)
    await db.flush()
    title = await Blocks.add_entry(
        db,
        TITLE,
        BlocklistReason.MANUAL,
        issue_id=issue.id,
        series_id=old.id,
        download_url="https://example.com/private-path?key=client-secret",
        release_group="Scan Team",
        error_message="private-path",
    )
    routes = []
    for route in sorted(ROUTES):
        entry = await Blocks.add_direct_artifact_entry(
            db,
            TITLE,
            route_identity=route,
            artifact_host="Offline host",
            series_id=series.id,
            issue_id=issue.id,
            error_message="opaque-result",
        )
        routes.append(entry.id)
    return title.id, routes, series.id, issue.id


def action(entry_id):
    return f"{PATH}/{entry_id}/unblock"


def approval(plan):
    return {
        "confirmation": plan["confirmation"],
        "confirm_unblock": True,
        "block_type": plan["entry"]["block_type"],
    }


async def test_only_reviewed_actions_with_acquisition_scopes(
    call, authenticated_client, unauthenticated_client, sec_app
):
    ops = (await call("/capabilities"))["operations"]
    expected = {"GET /api/v2/blocklist", "GET /api/v2/blocklist/{entry_id}"}
    assert {
        op for op in (await call("/capabilities", key="read"))["operations"] if "/blocklist" in op
    } == expected
    for step in ("preview", "confirm"):
        path = f"/api/v2/blocklist/{{entry_id}}/unblock/{step}"
        expected.add("POST " + path)
        assert sec_app.openapi()["paths"][path]["post"]["x-required-scopes"] == [
            "read",
            "acquisition:write",
        ]
        await call(action(1) + "/" + step, {}, key="read", status=403)
    assert {op for op in ops if "/blocklist" in op} == expected
    assert (await authenticated_client.get("/api/v2/blocklist")).status_code == 401
    assert (await unauthenticated_client.get("/api/v2/blocklist")).status_code == 401
    await call(PATH + "/1", status=404)
    await call(PATH + "?limit=201", status=422)
    await call(PATH + "?block_type=host", status=422)
    await call(PATH + "?sort=download_url", status=422)
    await call(action(1) + "/preview", {"ids": [1, 2]}, status=422)
    await call(action(1) + "/preview", {}, status=404)


async def test_filtered_reads_match_current_library_and_hide_route_evidence(call, sec_db, tmp_path):
    async with sec_db.begin() as db:
        title, routes, sid, iid = await seed(db, tmp_path)
        standalone = await Blocks.add_entry(db, "Standalone 100%", BlocklistReason.REJECTED)
        db.add(SystemConfig(key="blocklist.expiry_days", value="7"))
    page = await call(PATH + "?limit=1&sort=title", key="read")
    assert page["total"] == 4 and page["has_more"]
    assert page["items"][0]["id"] == routes[1]
    assert (await call(PATH + "?offset=1&sort=title"))["items"][0]["id"] == routes[0]
    for query, ids in (
        ("q=Badrock%20%230.5", {title, *routes}),
        ("q=Badrock%20%230", set()),
        ("q=%25", {standalone.id}),
        ("q=Scan%20Team", {title}),
        ("reason=rejected", {standalone.id}),
        ("block_type=direct_route", set(routes)),
        ("block_type=title&reason=failed", set()),
        (f"series_id={sid}", {title, *routes}),
    ):
        result = await call(PATH + "?" + query, key="read")
        assert {row["id"] for row in result["items"]} == ids
        assert result["total"] == len(ids)
    row = await call(f"{PATH}/{title}", key="read")
    assert row["series_title"] == "Badrock" and row["series_id"] == sid
    assert row["issue_number_text"] == "0.5" and row["issue_id"] == iid and row["publication"]
    assert row["block_type"] == "title" and row["release_group"] == "Scan Team"
    assert row["cleanup_eligible_at"] is None and row["route_host"] is None
    route = await call(f"{PATH}/{routes[0]}")
    assert route["route_host"] == "Offline host" and route["release_group"] is None
    assert route["block_type"] == "direct_route"
    for secret in (
        "direct-artifact",
        "route:first",
        "pullbox-direct",
        "normalized",
        "error_message",
        "confirmation",
    ):
        assert secret not in str(route)
    async with sec_db() as db:
        saved = await db.get(BlocklistEntry, routes[0])
        assert route["cleanup_eligible_at"] == (
            saved.created_at + timedelta(days=7)
        ).isoformat().replace("+00:00", "Z")
    single = await call(f"{PATH}/{standalone.id}")
    assert single["series_id"] is single["issue_id"] is single["publication"] is None


async def test_legacy_locators_stay_private_and_restart_invalidates_review(call, sec_db, sec_app):
    async with sec_db.begin() as db:
        row = await Blocks.add_entry(
            db,
            "https://example.com/private-path?token=client-secret",
            BlocklistReason.MANUAL,
            release_group="/private-path/secret",
            error_message="opaque-result",
        )
    entry = await call(f"{PATH}/{row.id}", key="read")
    assert entry["release_title"] == entry["release_group"] == "[hidden]"
    assert (await call(PATH))["items"] == [entry]
    path = action(row.id)
    plan = await call(path + "/preview", {})
    assert plan["entry"] == entry
    del sec_app.state.blocklist_reviews
    await call(path + "/confirm", approval(plan), status=409)
    assert await call(f"{PATH}/{row.id}") == entry


async def test_review_is_invalidated_when_private_route_changes(call, sec_db, tmp_path):
    async with sec_db.begin() as db:
        _, routes, _, _ = await seed(db, tmp_path)
    path = action(routes[0])
    plan = await call(path + "/preview", {})
    async with sec_db.begin() as db:
        row = await db.get(BlocklistEntry, routes[0])
        row.release_title_normalized = "direct-artifact:route:replacement"
        row.download_url = "pullbox-direct://artifact/route:replacement"
    await call(path + "/confirm", approval(plan), status=409)
    async with sec_db() as db:
        assert await Blocks.get_blocked_direct_artifact_routes(db, {"route:replacement"}) == {
            "route:replacement"
        }


@pytest.mark.parametrize("kind", ["title", "direct_route"])
async def test_unblock_one_exact_entry_no_retries_or_other_decisions(
    call, offline, sec_db, tmp_path, kind
):
    async with sec_db.begin() as db:
        title, routes, _, iid = await seed(db, tmp_path)
        match = pending(await db.get(Issue, iid), "abc")
        match.release_title = TITLE
        await reject_title(db, match)
        db.add(SystemConfig(key="blocklist.release_groups", value="KeepMe"))
    target = title if kind == "title" else routes[0]
    path = action(target)
    plan = await call(path + "/preview", {})
    assert plan["entry"] == await call(f"{PATH}/{target}")
    assert plan["entry"]["block_type"] == kind
    assert "route:first" not in str(plan) and "direct-artifact" not in str(plan)
    assert plan["effect"] == (
        "remove_title_block" if kind == "title" else "remove_direct_route_block"
    )
    body = approval(plan)
    await call(path + "/confirm", body, key="read", status=403)
    await call(path + "/confirm", body, key="other", status=409)
    await call(action(routes[1]) + "/confirm", body, status=409)
    await call(
        path + "/confirm",
        body | {"block_type": "title" if kind == "direct_route" else "direct_route"},
        status=409,
    )
    for change in (
        {"confirm_unblock": False},
        {"confirm_unblock": 1},
        {"retry": True},
        {"ids": [title]},
        {"block_type": None},
    ):
        await call(path + "/confirm", body | change, status=422)
    assert (await call(PATH))["total"] == 3
    result = await call(path + "/confirm", body)
    assert result == {"entry_id": target, "block_type": kind, "removed": True}
    await call(path + "/confirm", body, status=409)
    await call(f"{PATH}/{target}", status=404)
    async with sec_db() as db:
        assert await Blocks.count_entries(db) == 2
        assert await Blocks.is_release_blocked(db, TITLE) == (kind != "title")
        assert await Blocks.get_blocked_direct_artifact_routes(db, ROUTES) == (
            ROUTES if kind == "title" else {"route:second"}
        )
        assert await Blocks.get_blocked_groups(db) == {"keepme"}
        assert await db.scalar(select(InterventionDecision.issue_id)) == iid
        assert not await Blocks.filter_results(db, [SimpleNamespace(title=TITLE)], issue_id=iid)
    offline.lookup.assert_not_called()
    offline.send.assert_not_called()


@pytest.mark.parametrize(
    "change", ["promoted", "evidence", "number", "expired", "removed", "expiry_policy", "recreated"]
)
async def test_stale_review_never_unblocks_current_entry(
    call, sec_db, tmp_path, change, monkeypatch
):
    async with sec_db.begin() as db:
        _, series, item = await prepare(db, tmp_path, number="1A")
        row = await Blocks.add_entry(
            db, TITLE, BlocklistReason.FAILED, issue_id=item.id, series_id=series.id
        )
    path = action(row.id)
    decision = approval(await call(path + "/preview", {}))
    async with sec_db.begin() as db:
        block = await db.get(BlocklistEntry, row.id)
        if change == "promoted":
            await Blocks.add_entry(db, TITLE.upper(), BlocklistReason.MANUAL)
        elif change == "number":
            (await db.get(Issue, item.id)).issue_number_text = "1B"
        elif change == "evidence":
            block.download_url = "https://example.com/opaque-result"
        elif change == "expiry_policy":
            db.add(SystemConfig(key="blocklist.expiry_days", value="0"))
        elif change in ("removed", "recreated"):
            await Blocks.remove_entry(db, row.id)
            if change == "recreated":
                await Blocks.add_entry(
                    db, TITLE, BlocklistReason.FAILED, issue_id=item.id, series_id=series.id
                )
        else:
            monkeypatch.setattr("pullbox.services.api_acquisition.monotonic", lambda: float("inf"))
    await call(path + "/confirm", decision, status=409)
    async with sec_db() as db:
        assert await Blocks.is_release_blocked(db, TITLE) == (change != "removed")
    if change == "expiry_policy":
        assert (await call(f"{PATH}/{row.id}"))["cleanup_eligible_at"] is None
