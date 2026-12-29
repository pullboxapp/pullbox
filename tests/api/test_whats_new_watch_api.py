"""Watch is cache-independent intent, not a placeholder library or download."""
# ruff: noqa: F811 - fixtures imported from the owning discovery tests.

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import func, select

from pullbox.api.v1.whats_new import cancel_release_watch, create_release_watch
from pullbox.config import get_settings
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Series
from pullbox.models.config import SystemConfig
from pullbox.models.library import LibraryRoot
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.series_interest import SeriesInterest, SeriesInterestState
from pullbox.models.whats_new import WhatsNewReleaseCache
from pullbox.schemas.whats_new import WhatsNewWatchRequest
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_source_series_add_api import source_add_setup  # noqa: F401
from tests.api.test_whats_new_find_add_api import (
    actions_enabled,  # noqa: F401
    context,
    release_cache,  # noqa: F401
)
from tests.ui.test_whats_new_ui_routes import _issue_summary

pytest_plugins = ["conftest_security"]


@pytest.fixture
async def future_release(release_cache, sec_db, source_add_setup):
    async with sec_db.begin() as session:
        row = await session.get(WhatsNewReleaseCache, release_cache)
        release = _issue_summary()
        release["store_date"] = "2099-01-01"
        row.store_date = date(2099, 1, 1)
        row.payload = {**row.payload, "store_date": "2099-01-01", "issues": [release]}
        root = await session.get(LibraryRoot, source_add_setup["body"]["library_root_id"])
        root.is_default_managed_destination = True
    return release_cache


async def watch(client, cache_id, root_id=None):
    body = {"selection": await context(client, cache_id)}
    if root_id is not None:
        body["library_root_id"] = root_id
    return await client.post("/api/v1/whats-new/watch", json=body, headers=csrf(client))


@pytest.mark.parametrize("rewatch", [False, True], ids=["cancel", "rewatch"])
async def test_watch_response_is_durable_before_request_cleanup(
    authenticated_client, future_release, sec_db, sec_user, rewatch
):
    saved = await watch(authenticated_client, future_release)
    assert saved.status_code == 200
    interest_id = saved.json()["id"]
    if rewatch:
        cancel = await authenticated_client.post(
            f"/api/v1/whats-new/watch/{interest_id}/cancel", headers=csrf(authenticated_client)
        )
        assert cancel.status_code == 200
        request = WhatsNewWatchRequest(
            selection=await context(authenticated_client, future_release)
        )

    async with sec_db() as session:
        if rewatch:
            response = await create_release_watch(request, session, sec_user)
        else:
            response = await cancel_release_watch(interest_id, session, sec_user)
    expected = SeriesInterestState.WATCHING if rewatch else SeriesInterestState.CANCELLED
    assert response["id"] == interest_id and response["state"] == expected.value
    async with sec_db() as reader:
        assert (await reader.get(SeriesInterest, interest_id)).state is expected


async def set_series_publication(sec_db, cache_id, state, age_days=0):
    async with sec_db.begin() as session:
        row = await session.get(WhatsNewReleaseCache, cache_id)
        issue = row.payload["issues"][0]
        series = {
            **issue["series"],
            "publication_state": state,
            "publication_as_of": (datetime.now(UTC).date() - timedelta(days=age_days)).isoformat(),
        }
        row.payload = {**row.payload, "issues": [{**issue, "series": series}]}


@pytest.mark.parametrize(
    ("state", "age_days", "can_watch"),
    [
        ("published", 0, False),
        ("unknown", 0, True),
        ("prepublication", 0, True),
        ("published", 1, True),
    ],
)
async def test_future_issue_watch_uses_series_publication(
    authenticated_client, source_add_setup, future_release, sec_db, state, age_days, can_watch
):
    selected = await context(authenticated_client, future_release)
    await set_series_publication(sec_db, future_release, state, age_days)
    page = await authenticated_client.get("/whats-new")
    assert 'data-testid="whats-new-find-add"' in page.text
    lookup = await authenticated_client.get(f"/api/v1/whats-new/resolve/{future_release}/1514020")
    assert lookup.json()["can_watch"] is can_watch and lookup.json()["can_link"]
    result = await authenticated_client.post(
        "/api/v1/whats-new/watch", json={"selection": selected}, headers=csrf(authenticated_client)
    )
    assert result.status_code == (200 if can_watch else 409), result.text
    assert ('@click="startWatch(' in page.text) is can_watch
    if not can_watch:
        assert "already published" in result.text and "Find & Add" in result.text
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(SeriesInterest)) == int(
            can_watch
        )
        assert await session.scalar(select(func.count()).select_from(Series)) == 0
    assert not source_add_setup["calls"] and not source_add_setup["events"]


@pytest.mark.parametrize("kind", ["book", "printing", "variant", "published_elsewhere"])
async def test_watch_requires_primary_series_evidence_on_page_resolve_and_save(
    authenticated_client, future_release, sec_db, kind
):
    from pullbox.services.whats_new_cache_service import WhatsNewCacheService

    async with sec_db.begin() as session:
        row = await session.get(WhatsNewReleaseCache, future_release)
        release = dict(row.payload["issues"][0])
        if kind == "book":
            release.update(title="Absolute Flash Vol. 1 TP", issue_number=None)
        elif kind == "printing":
            release["display_title"] = "Absolute Flash #1 2nd Printing"
        elif kind == "variant":
            release["locg_url"] = "https://leagueofcomicgeeks.com/comic/99/flash?variant=1514020"
        else:
            other = {
                **release,
                "series": {
                    **release["series"],
                    "publication_state": "published",
                    "publication_as_of": datetime.now(UTC).date().isoformat(),
                },
            }
            await WhatsNewCacheService().upsert_upcoming(
                session, payload={"weeks": [{"issues": [other]}]}
            )
        row.payload = {**row.payload, "issues": [release]}
    client = authenticated_client
    page = await client.get("/whats-new")
    assert '@click="startWatch(' not in page.text
    resolved = await client.get(f"/api/v1/whats-new/resolve/{future_release}/1514020")
    assert resolved.json()["can_watch"] is False
    assert (await watch(client, future_release)).status_code == 409
    async with sec_db() as session:
        assert await session.scalar(select(SeriesInterest)) is None


async def test_published_feed_stays_published_across_utc_midnight(
    authenticated_client, future_release, sec_db, monkeypatch
):
    from pullbox.services import whats_new_exact_add

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 29, 1, tzinfo=UTC)

    monkeypatch.setattr(whats_new_exact_add, "datetime", Clock)
    async with sec_db.begin() as session:
        row = await session.get(WhatsNewReleaseCache, future_release)
        row.fetched_at = datetime(2026, 12, 28, 22, tzinfo=UTC)
        item = row.payload["issues"][0]
        series = {
            **item["series"],
            "publication_state": "published",
            "publication_as_of": "2026-12-28",
        }
        row.payload = {**row.payload, "issues": [{**item, "series": series}]}
        other = {**item, "series": {**series, "publication_as_of": "2026-12-29"}}
        upcoming = WhatsNewReleaseCache(
            fetched_at=Clock.now(UTC), payload={"weeks": [{"issues": [other]}]}
        )
        evidence = await whats_new_exact_add.current_release_evidence([row, upcoming])
        assert evidence.published == {"180901"}
        row.fetched_at -= timedelta(hours=4)
        assert not (await whats_new_exact_add.current_release_evidence([row, upcoming])).published
        row.fetched_at += timedelta(hours=4)
    page = await authenticated_client.get("/whats-new")
    assert '@click="startWatch(' not in page.text
    lookup = await authenticated_client.get(f"/api/v1/whats-new/resolve/{future_release}/1514020")
    assert lookup.json()["can_watch"] is False
    assert (await watch(authenticated_client, future_release)).status_code == 409


async def test_existing_watch_for_paused_owner_can_be_cancelled_without_reactivating(
    authenticated_client, future_release, sec_db
):
    client = authenticated_client
    saved = (await watch(client, future_release)).json()
    async with sec_db.begin() as db:
        owner = Series(title="Bleeding Hearts", sort_title="Bleeding Hearts", monitored=False)
        db.add(owner)
        await db.flush()
        db.add(
            SeriesExternalIdentity(
                series_id=owner.id,
                identity_namespace="locg",
                external_id="180901",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        owner_id = owner.id
        interest = await db.get(SeriesInterest, saved["id"])
        interest.state = SeriesInterestState.NEEDS_CONFIRMATION
    page = await client.get("/whats-new")
    assert f'@click="cancelWatch({saved["id"]},' in page.text
    assert "Needs confirmation" in page.text and 'data-watchable="false"' in page.text
    assert "data-locg-release=" not in page.text
    async with sec_db() as db:
        assert not (await db.get(Series, owner_id)).monitored


async def test_existing_watch_after_publication_can_be_cancelled_but_not_reopened(
    authenticated_client, future_release, sec_db
):
    saved = (await watch(authenticated_client, future_release)).json()
    await set_series_publication(sec_db, future_release, "published")
    repeated = await watch(authenticated_client, future_release)
    assert repeated.status_code == 200 and repeated.json()["id"] == saved["id"]
    page = await authenticated_client.get("/whats-new")
    assert f'@click="cancelWatch({saved["id"]},' in page.text
    assert 'data-watchable="false"' in page.text
    cancelled = await authenticated_client.post(
        f"/api/v1/whats-new/watch/{saved['id']}/cancel", headers=csrf(authenticated_client)
    )
    assert cancelled.status_code == 200 and cancelled.json()["state"] == "cancelled"
    assert (await watch(authenticated_client, future_release)).status_code == 409
    async with sec_db() as session:
        assert (
            await session.get(SeriesInterest, saved["id"])
        ).state is SeriesInterestState.CANCELLED


@pytest.mark.parametrize(
    "case", ["same_title", "renamed", "absent", "stale", "conflicting", "cancelled"]
)
async def test_find_watched_series_resolves_identity_not_title(
    authenticated_client, source_add_setup, future_release, sec_db, case
):
    saved = (await watch(authenticated_client, future_release)).json()
    url = f"/api/v1/whats-new/watch/{saved['id']}/resolve"
    async with sec_db.begin() as session:
        row = await session.get(WhatsNewReleaseCache, future_release)
        original = row.payload["issues"][0]
        other = {
            **original,
            "locg_series_id": 55,
            "series": {**original["series"], "locg_series_id": 55},
        }
        moved = {
            **original,
            "locg_issue_id": 72,
            "series": {**original["series"], "title": "Renamed series"},
        }
        if case == "same_title":
            moved["series"] = original["series"]
        if case == "conflicting":
            moved["locg_series_id"] = 55
        row.payload = {**row.payload, "issues": [other] + ([] if case == "absent" else [moved])}
        if case == "stale":
            row.fetched_at -= timedelta(days=2)
    if case == "cancelled":
        await authenticated_client.post(
            url.replace("/resolve", "/cancel"), headers=csrf(authenticated_client)
        )
    response = await authenticated_client.get(url)
    if case in {"renamed", "same_title"}:
        assert response.status_code == 200, response.text
        resolved = response.json()
        assert resolved["title"] == ("Renamed series" if case == "renamed" else "Absolute Flash")
        assert resolved["locg_series_id"] == "180901"
        assert resolved["selection"]["release_id"] == 72
        assert [root["id"] for root in resolved["roots"]] == [saved["library_root_id"]]
    else:
        assert response.status_code == 409, response.text
        assert "selection" not in response.json()
    assert not source_add_setup["calls"] and not source_add_setup["events"]
    assert not list(source_add_setup["root"].iterdir())


@pytest.mark.parametrize("problem", ["disabled", "reference_only", "offline", "removed"])
async def test_watch_finder_reports_its_own_unavailable_destination(
    authenticated_client, source_add_setup, future_release, sec_db, tmp_path, problem
):
    library = tmp_path / "alternate-shelf"
    library.mkdir()
    async with sec_db.begin() as session:
        root = LibraryRoot(name="Alternate shelf", path=str(library), allow_managed_writes=True)
        session.add(root)
        await session.flush()
        root_id = root.id
    saved = (await watch(authenticated_client, future_release, root_id)).json()
    async with sec_db.begin() as session:
        root = await session.get(LibraryRoot, root_id)
        if problem == "removed":
            await session.delete(root)
        elif problem == "disabled":
            root.enabled = False
        elif problem == "reference_only":
            root.allow_managed_writes = False
        else:
            library.rmdir()

    for route in (
        f"/api/v1/whats-new/watch/{saved['id']}/resolve",
        f"/api/v1/whats-new/resolve/{future_release}/1514020",
    ):
        response = await authenticated_client.get(route)
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["watch_default_id"] == source_add_setup["body"]["library_root_id"]
        assert data["roots"] == []
        info = data["watch_destination_problem"]
        assert info["removed"] is (problem == "removed")
        if problem == "removed":
            assert "Cancel Watch" in info["message"] and "removed" in info["message"]
        else:
            assert "Alternate shelf" in info["message"]
            assert {
                "disabled": "disabled",
                "reference_only": "managed writes",
                "offline": "folder",
            }[problem] in info["message"]
    async with sec_db() as session:
        record = await session.get(SeriesInterest, saved["id"])
        assert record.state is SeriesInterestState.WATCHING
        assert record.target_library_root_id == (None if problem == "removed" else root_id)
    assert not source_add_setup["calls"] and not source_add_setup["events"]


async def test_rechecking_watched_root_rejects_a_changed_or_cancelled_watch(
    authenticated_client, source_add_setup, future_release, sec_db, tmp_path
):
    saved = (await watch(authenticated_client, future_release)).json()
    root_id = saved["library_root_id"]
    lookup = f"/api/v1/whats-new/watch/{saved['id']}/resolve?expected_root_id={root_id}"
    other = tmp_path / "new-shelf"
    other.mkdir()
    cancel_url = f"/api/v1/whats-new/watch/{saved['id']}/cancel"
    assert (
        await authenticated_client.post(cancel_url, headers=csrf(authenticated_client))
    ).is_success
    assert (await authenticated_client.get(lookup)).status_code == 409
    async with sec_db.begin() as session:
        root = LibraryRoot(name="New shelf", path=str(other), allow_managed_writes=True)
        session.add(root)
        await session.flush()
        new_id = root.id
    renewed = (await watch(authenticated_client, future_release, new_id)).json()
    assert renewed["id"] == saved["id"]
    response = await authenticated_client.get(lookup)
    assert response.status_code == 409 and "destination changed" in response.text
    assert not source_add_setup["calls"] and not list(other.iterdir())


async def test_watch_repeat_cache_eviction_cancel_and_pull_list_are_durable(
    authenticated_client, source_add_setup, future_release, sec_db
):
    result = await watch(authenticated_client, future_release)
    assert result.status_code == 200, result.text
    saved = result.json()
    assert saved["state"] == "watching" and saved["locg_series_id"] == "180901"
    again = await watch(authenticated_client, future_release)
    assert again.status_code == 200 and again.json()["id"] == saved["id"]
    async with sec_db.begin() as session:
        assert await session.scalar(select(func.count()).select_from(Series)) == 0
        await session.delete(await session.get(WhatsNewReleaseCache, future_release))
    pull_list = await authenticated_client.get("/pull-list")
    assert 'data-testid="pull-list-watching"' in pull_list.text
    assert "Absolute Flash" in pull_list.text and "Watching" in pull_list.text
    assert not source_add_setup["calls"] and not source_add_setup["events"]
    assert not list(source_add_setup["root"].iterdir())
    for _ in range(2):
        cancelled = await authenticated_client.post(
            f"/api/v1/whats-new/watch/{saved['id']}/cancel", headers=csrf(authenticated_client)
        )
        assert cancelled.status_code == 200 and cancelled.json()["state"] == "cancelled"
    assert "Absolute Flash" not in (await authenticated_client.get("/pull-list")).text


async def test_watch_explicit_find_add_promotes_and_always_monitors(
    authenticated_client, source_add_setup, future_release, sec_db
):
    async with sec_db.begin() as session:
        setting = await session.get(SystemConfig, "search_on_add_default")
        setting.value = "false"
    saved = await watch(authenticated_client, future_release)
    assert saved.status_code == 200, saved.text
    selection = await context(authenticated_client, future_release)
    result = await authenticated_client.post(
        "/api/v1/series",
        json={**source_add_setup["body"], "whats_new_selection": selection},
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 201, result.text
    assert result.json()["monitored"] is True and result.json()["wanted_count"] == 3
    assert (
        'data-testid="pull-list-watch-row"'
        not in (await authenticated_client.get("/pull-list")).text
    )
    cancelled = await authenticated_client.post(
        f"/api/v1/whats-new/watch/{saved.json()['id']}/cancel", headers=csrf(authenticated_client)
    )
    assert cancelled.status_code == 409
    async with sec_db() as session:
        series = await session.get(Series, result.json()["id"])
        assert series.monitored is True


@pytest.mark.parametrize("change", ["appeared", "cancelled", "unchanged"])
async def test_existing_release_link_requires_the_reviewed_watch(
    authenticated_client, source_add_setup, future_release, sec_db, change
):
    client = authenticated_client
    async with sec_db.begin() as session:
        (await session.get(SystemConfig, "search_on_add_default")).value = "false"
    original = await client.post(
        "/api/v1/series", json=source_add_setup["body"], headers=csrf(client)
    )
    assert original.status_code == 201 and not original.json()["monitored"]
    owner = original.json()["id"]
    saved = await watch(client, future_release)
    assert saved.status_code == 200
    watch_id = saved.json()["id"]
    lookup = await client.get(f"/api/v1/whats-new/resolve/{future_release}/1514020")
    assert lookup.json()["active_watch_id"] == watch_id
    if change == "cancelled":
        cancelled = await client.post(
            f"/api/v1/whats-new/watch/{watch_id}/cancel", headers=csrf(client)
        )
        assert cancelled.status_code == 200
    body = {
        **source_add_setup["body"],
        "whats_new_selection": lookup.json()["selection"],
        "whats_new_existing_link": {
            "series_id": owner,
            "watch_id": None if change == "appeared" else watch_id,
        },
    }
    response = await client.post("/api/v1/series", json=body, headers=csrf(client))
    if change == "unchanged":
        assert response.status_code == 201 and response.json()["monitored"] is True, response.text
        assert (
            await client.post("/api/v1/series", json=body, headers=csrf(client))
        ).status_code == 201
    else:
        assert response.status_code == 409 and "Watch changed" in response.text
        async with sec_db() as session:
            assert not (await session.get(Series, owner)).monitored
            assert not await session.scalar(
                select(SeriesExternalIdentity).where(
                    SeriesExternalIdentity.identity_namespace == IdentityNamespace.LOCG
                )
            )


@pytest.mark.parametrize("reason", ["sparse", "past", "root", "owner", "stale"])
async def test_watch_refuses_unsafe_or_unavailable_context(
    authenticated_client, source_add_setup, future_release, sec_db, reason
):
    selected = await context(authenticated_client, future_release)
    async with sec_db.begin() as session:
        row = await session.get(WhatsNewReleaseCache, future_release)
        release = _issue_summary()
        release["store_date"] = "2099-01-01"
        if reason == "sparse":
            release["series"] = {**release["series"], "locg_series_id": None}
            release["locg_series_id"] = None
        elif reason == "past":
            release["store_date"] = "2000-01-01"
        elif reason == "stale":
            release["series"] = {**release["series"], "title": "Changed"}
        elif reason == "owner":
            owner = Series(title="Exact owner", sort_title="owner")
            session.add(owner)
            await session.flush()
            session.add(
                SeriesExternalIdentity(
                    series_id=owner.id,
                    identity_namespace=IdentityNamespace.LOCG,
                    external_id="180901",
                    verification_state=IdentityVerificationState.VERIFIED,
                    evidence_kind="user_selection",
                )
            )
        row.payload = {**row.payload, "issues": [release]}
    if reason in {"sparse", "past"}:
        selected = await context(authenticated_client, future_release)
    result = await authenticated_client.post(
        "/api/v1/whats-new/watch",
        json={"selection": selected, **({"library_root_id": 99999} if reason == "root" else {})},
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 409, result.text
    assert not source_add_setup["calls"] and not source_add_setup["events"]
    assert not list(source_add_setup["root"].iterdir())


async def test_watch_requires_interactive_auth_csrf_and_feature_flag(
    authenticated_client,
    unauthenticated_client,
    sec_api_key,
    source_add_setup,
    future_release,
    monkeypatch,
):
    body = {"selection": await context(authenticated_client, future_release)}
    assert (
        await authenticated_client.post("/api/v1/whats-new/watch", json=body)
    ).status_code == 403
    denied = await unauthenticated_client.post(
        "/api/v1/whats-new/watch", json=body, headers={"X-API-Key": sec_api_key}
    )
    assert denied.status_code in {401, 403}
    lookup = "/api/v1/whats-new/watch/1/resolve"
    assert (await unauthenticated_client.get(lookup)).status_code in {401, 403}
    assert (
        await unauthenticated_client.get(lookup, headers={"X-API-Key": sec_api_key})
    ).status_code in {401, 403}
    monkeypatch.setenv("PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED", "false")
    get_settings.cache_clear()
    result = await authenticated_client.post(
        "/api/v1/whats-new/watch", json=body, headers=csrf(authenticated_client)
    )
    assert result.status_code == 404
    assert (await authenticated_client.get(lookup)).status_code == 404


async def test_cancel_during_provider_fetch_does_not_force_monitoring(
    authenticated_client, source_add_setup, future_release, sec_db, monkeypatch
):
    from pullbox.api.v1 import series as routes

    async with sec_db.begin() as session:
        (await session.get(SystemConfig, "search_on_add_default")).value = "false"
    saved = (await watch(authenticated_client, future_release)).json()
    selected = await context(authenticated_client, future_release)
    fetch = routes.fetch_source_series_bundle

    async def cancel_after_fetch(*args, **kwargs):
        result = await fetch(*args, **kwargs)
        response = await authenticated_client.post(
            f"/api/v1/whats-new/watch/{saved['id']}/cancel", headers=csrf(authenticated_client)
        )
        assert response.status_code == 200
        return result

    monkeypatch.setattr(routes, "fetch_source_series_bundle", cancel_after_fetch)
    result = await authenticated_client.post(
        "/api/v1/series",
        json={**source_add_setup["body"], "whats_new_selection": selected},
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 201 and result.json()["monitored"] is False


async def test_watch_without_default_requires_explicit_safe_destination(
    authenticated_client, source_add_setup, future_release, sec_db
):
    root_id = source_add_setup["body"]["library_root_id"]
    async with sec_db.begin() as session:
        (await session.get(LibraryRoot, root_id)).is_default_managed_destination = False
    assert (await watch(authenticated_client, future_release)).status_code == 409
    result = await watch(authenticated_client, future_release, root_id)
    assert result.status_code == 200 and result.json()["library_root_id"] == root_id
    resolver = await authenticated_client.get(f"/api/v1/whats-new/resolve/{future_release}/1514020")
    assert resolver.json()["watch_default_id"] is None
    assert resolver.json()["roots"][0]["id"] == root_id


async def test_changed_watch_destination_rolls_back_entire_add(
    authenticated_client, source_add_setup, future_release, sec_db, tmp_path
):
    saved = await watch(authenticated_client, future_release)
    assert saved.status_code == 200
    other = tmp_path / "other"
    other.mkdir()
    async with sec_db.begin() as session:
        root = LibraryRoot(name="Other", path=str(other), allow_managed_writes=True)
        session.add(root)
        await session.flush()
        other_id = root.id
    selected = await context(authenticated_client, future_release)
    result = await authenticated_client.post(
        "/api/v1/series",
        json={
            **source_add_setup["body"],
            "library_root_id": other_id,
            "whats_new_selection": selected,
        },
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 409 and "watched destination" in result.text
    assert not source_add_setup["events"] and not list(other.iterdir())
    async with sec_db() as session:
        assert await session.scalar(select(func.count()).select_from(Series)) == 0
        assert await session.scalar(select(func.count()).select_from(SeriesExternalIdentity)) == 0


async def test_watch_cancel_and_rewatch_reuses_intent_and_requires_csrf(
    authenticated_client, source_add_setup, future_release
):
    saved = (await watch(authenticated_client, future_release)).json()
    url = f"/api/v1/whats-new/watch/{saved['id']}/cancel"
    assert (await authenticated_client.post(url)).status_code == 403
    assert (
        await authenticated_client.post(url, headers=csrf(authenticated_client))
    ).status_code == 200
    repeated = await watch(authenticated_client, future_release)
    assert repeated.status_code == 200 and repeated.json()["id"] == saved["id"]
    assert repeated.json()["state"] == "watching"


async def test_repeated_watch_rejects_a_different_destination_without_changing_intent(
    authenticated_client, source_add_setup, future_release, sec_db, tmp_path
):
    saved = (await watch(authenticated_client, future_release)).json()
    other = tmp_path / "other-watch-root"
    other.mkdir()
    async with sec_db.begin() as session:
        root = LibraryRoot(name="Other", path=str(other), allow_managed_writes=True)
        session.add(root)
        await session.flush()
        other_id = root.id
    changed = await watch(authenticated_client, future_release, other_id)
    assert changed.status_code == 409 and "already watches" in changed.text
    unchanged = (await watch(authenticated_client, future_release)).json()
    assert (
        unchanged["id"] == saved["id"] and unchanged["library_root_id"] == saved["library_root_id"]
    )
    assert not list(other.iterdir())
