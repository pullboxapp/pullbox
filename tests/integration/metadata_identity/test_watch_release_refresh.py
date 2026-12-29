"""Fresh release observations request confirmation, never guess an automatic Add."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event, func, select

from pullbox.config import get_settings
from pullbox.models import (
    Issue,
    LibraryRoot,
    Series,
    SeriesExternalIdentity,
    SeriesInterest,
    SeriesInterestState,
)
from pullbox.models.airdcpp import AirDcppAcquisition
from pullbox.models.direct_acquisition import DirectAcquisitionAttempt
from pullbox.models.download import DownloadHistory
from pullbox.models.issue import IssueStatus
from pullbox.schemas.whats_new import WhatsNewWatchRequest
from pullbox.services import whats_new_actions
from pullbox.services.series_interest import cancel_watch, save_watch
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from pullbox.services.whats_new_refresh_queue import (
    refresh_whats_new_cache_if_needed,
    run_whats_new_refresh,
)
from pullbox.services.whats_new_refresh_service import WhatsNewRefreshService
from tests.integration.metadata_identity.test_series_interest import prepare
from tests.ui.test_whats_new_ui_routes import _issue_summary


@pytest.fixture
def watch_refresh_enabled(monkeypatch):
    monkeypatch.setenv("PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


class ReleaseClient:
    def __init__(self, releases, *, upcoming=False):
        self.releases = releases
        self.upcoming = upcoming

    async def get_current_week(self):
        return {
            "store_date": date.today().isoformat(),
            "issues": [] if self.upcoming else self.releases,
        }

    async def get_upcoming(self):
        return {
            "weeks": [{"store_date": date.today().isoformat(), "issues": self.releases}]
            if self.upcoming
            else [],
        }


async def saved_watch(factory, tmp_path):
    _, actor, contexts = await prepare(factory, tmp_path / "root")
    async with factory.begin() as session:
        interest = await save_watch(
            session, WhatsNewWatchRequest(selection=contexts[0].selection), actor
        )
        return interest.id, actor


@pytest.mark.parametrize(
    "case",
    [
        "exact",
        "unavailable",
        "variant",
        "incomplete",
        "number",
        "stale",
        "disabled",
        "cancel",
        "superseded",
        "wrong_issue",
        "paused",
        "restart",
    ],
)
async def test_locg_only_watch_requires_fresh_complete_catalog(
    identity_probe_db, tmp_path, watch_refresh_enabled, monkeypatch, case
):
    from pullbox.core import metadata_proxy
    from pullbox.core.events import EventBus
    from pullbox.models.metadata_identity import IssueExternalIdentity
    from pullbox.providers.metadata.locg import CatalogPage, Publication, SeriesHit, SeriesPage
    from pullbox.services.locg_cache import LocgStore
    from pullbox.services.whats_new_watch_add import finish_watch_adds

    monkeypatch.setattr(metadata_proxy, "_locg_enabled", case != "disabled")
    emitted = AsyncMock()
    monkeypatch.setattr(EventBus, "emit", emitted)
    _, factory, _ = identity_probe_db
    watch_id, actor = await saved_watch(factory, tmp_path)
    item = _issue_summary()
    item["series"].update(
        publication_state="published", publication_as_of=datetime.now(UTC).date().isoformat()
    )
    if case == "variant":
        item["locg_url"] = (
            "https://leagueofcomicgeeks.com/comic/100/absolute-flash-1?variant=1514020"
        )
    if case == "paused":
        async with factory.begin() as db:
            local = Series(title="Absolute Flash", sort_title="Absolute Flash", monitored=False)
            db.add(local)
            await db.flush()
            db.add(
                SeriesExternalIdentity(
                    series_id=local.id,
                    identity_namespace="locg",
                    external_id="180901",
                    verification_state="verified",
                    evidence_kind="user_selection",
                )
            )
    store = LocgStore(factory)
    await store.save_search(
        "Absolute Flash",
        SeriesPage(items=(SeriesHit(id=180901, title="Absolute Flash", year=2026),), total=1),
    )
    if case != "unavailable":
        await store.save_page(
            CatalogPage(
                series_id=180901,
                offset=0,
                total=2 if case == "incomplete" else 1,
                more=case == "incomplete",
                items=(
                    Publication(
                        id=123 if case == "wrong_issue" else 1514020,
                        title="Absolute Flash #2" if case == "number" else "Absolute Flash #1",
                    ),
                ),
            ),
            "owned-generation",
        )
    client = ReleaseClient([item])
    async with factory.begin() as db:
        result = await WhatsNewRefreshService(client=client).refresh(db)
    if case in {"cancel", "superseded", "stale"}:
        async with factory.begin() as db:
            if case == "cancel":
                await cancel_watch(db, watch_id, actor)
            elif case == "superseded":
                await WhatsNewCacheService().upsert_upcoming(db, payload={"weeks": []})
            else:
                (await WhatsNewCacheService().get_latest_current_week(db)).fetched_at -= timedelta(
                    hours=7
                )
    if case == "restart":
        await refresh_whats_new_cache_if_needed(session_factory=factory, client=client)
    else:
        await finish_watch_adds(factory, result.watch_adds)
    await finish_watch_adds(factory, result.watch_adds)
    async with factory() as db:
        watch = await db.get(SeriesInterest, watch_id)
        if case in {"exact", "restart"}:
            assert watch.state == SeriesInterestState.PROMOTED
            series = (await db.scalars(select(Series))).one()
            assert series.id == watch.resolved_series_id and series.monitored
            assert series.preferred_library_root_id == watch.target_library_root_id
            assert (await db.scalars(select(IssueExternalIdentity))).one().external_id == "1514020"
            assert (
                await db.scalars(select(SeriesExternalIdentity))
            ).one().evidence_kind == "provider_result"
            assert (await db.scalars(select(Issue))).one().status == IssueStatus.WANTED
            emitted.assert_awaited_once()
        else:
            if case == "paused":
                assert not (await db.scalars(select(Series))).one().monitored
            else:
                assert not await db.scalar(select(Series))
            if case == "cancel":
                assert watch.state == SeriesInterestState.CANCELLED
            elif case != "superseded":
                assert watch.state == SeriesInterestState.NEEDS_CONFIRMATION
            emitted.assert_not_awaited()
            assert not any((tmp_path / "root").iterdir())


@pytest.fixture
def evidence_visits(monkeypatch):
    visits = 0
    release_rows = whats_new_actions._release_rows

    def count_visits(payload):
        nonlocal visits
        for row in release_rows(payload):
            visits += 1
            yield row

    monkeypatch.setattr(whats_new_actions, "_release_rows", count_visits)
    return lambda: visits


@pytest.mark.parametrize(
    "history", [None, SeriesInterestState.CANCELLED, SeriesInterestState.PROMOTED]
)
@pytest.mark.parametrize("startup", [False, True], ids=["refresh", "fresh-startup"])
async def test_no_active_watch_skips_release_evidence_not_cache(
    identity_probe_db, tmp_path, watch_refresh_enabled, evidence_visits, history, startup
):
    _, factory, _ = identity_probe_db
    if history:
        interest_id, _ = await saved_watch(factory, tmp_path)
        async with factory.begin() as session:
            (await session.get(SeriesInterest, interest_id)).state = history
    today = date.today()
    weeks = [
        {
            "store_date": (today + timedelta(weeks=week)).isoformat(),
            "count": 123,
            "issues": [{"locg_issue_id": 1 + week * 123 + i} for i in range(123)],
        }
        for week in range(6)
    ]
    current, upcoming = weeks[0], {"weeks": weeks[1:]}
    client = AsyncMock(spec=ReleaseClient)
    client.get_current_week.return_value = current
    client.get_upcoming.return_value = upcoming
    cache = WhatsNewCacheService()
    if startup:
        async with factory.begin() as session:
            await cache.upsert_current_week(session, store_date=today, payload=current)
            await cache.upsert_upcoming(session, payload=upcoming)
        startup_result = await refresh_whats_new_cache_if_needed(
            session_factory=factory, client=client
        )
        assert startup_result.reason == "fresh"
        client.get_current_week.assert_not_awaited()
        client.get_upcoming.assert_not_awaited()
    else:
        async with factory.begin() as session:
            result = await WhatsNewRefreshService(client=client).refresh(session)
        assert (result.current_week_count, result.upcoming_release_count) == (123, 615)
        assert result.watch_adds == ()
    async with factory() as session:
        assert (await cache.get_latest_current_week(session)).payload == current
        assert (await cache.get_upcoming(session)).payload == upcoming
        assert (await session.scalars(select(SeriesInterest.state))).all() == (
            [history] if history else []
        )
        assert await session.scalar(select(func.count()).select_from(Series)) == 0
    assert evidence_visits() == 0


@pytest.mark.parametrize(
    "case",
    ["published", "available_by_date", "provider_collision", "issue_collision", "unique_provider"],
)
async def test_refresh_confirms_only_watched_ids_in_large_feed(
    identity_probe_db, tmp_path, watch_refresh_enabled, evidence_visits, case
):
    engine, factory, _ = identity_probe_db
    interest_id, _ = await saved_watch(factory, tmp_path)
    today = date.today().isoformat()
    observed = datetime.now(UTC).date().isoformat()
    base = _issue_summary()
    releases = []
    for offset in range(738):
        sid = base["locg_series_id"] + offset
        series = dict(base["series"], locg_series_id=sid)
        if offset or case != "available_by_date":
            series.update(publication_state="published", publication_as_of=observed)
        if (
            offset == 0 and case in {"provider_collision", "issue_collision", "unique_provider"}
        ) or (offset == 737 and case == "provider_collision"):
            series["metron_series_id"] = 998
        releases.append(
            dict(
                base,
                series=series,
                locg_series_id=sid,
                locg_issue_id=1 + offset,
                store_date=today,
                locg_url=f"https://leagueofcomicgeeks.com/comic/{1 + offset}/primary",
            )
        )
    if case == "issue_collision":
        releases[-1]["locg_issue_id"] = releases[0]["locg_issue_id"]
    client = AsyncMock(spec=ReleaseClient)
    client.get_current_week.return_value = {"store_date": today, "issues": releases[:123]}
    client.get_upcoming.return_value = {
        "weeks": [{"issues": releases[i : i + 123]} for i in range(123, 738, 123)]
    }
    updated_ids = []
    feed_ids = {str(row["locg_series_id"]) for row in releases}

    def observe_update(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().lower().startswith("update series_interests "):
            updated_ids.extend(value for value in parameters if value in feed_ids)

    event.listen(engine.sync_engine, "before_cursor_execute", observe_update)
    try:
        async with factory.begin() as session:
            result = await WhatsNewRefreshService(client=client).refresh(session)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", observe_update)
    async with factory() as session:
        watch = await session.get(SeriesInterest, interest_id)
        if case == "unique_provider":
            assert watch.state is SeriesInterestState.WATCHING
            assert [job.locg for job in result.watch_adds] == [watch.source_series_id]
            assert not updated_ids
        else:
            assert watch.state is SeriesInterestState.NEEDS_CONFIRMATION
            assert result.watch_adds == ()
            assert updated_ids == [watch.source_series_id]
    assert evidence_visits() == len(releases)


@pytest.mark.parametrize(
    "case",
    [
        "tracked",
        "previous_confirmation",
        "corroborated",
        "published_next_issue_upcoming",
        "cross_feed_disagreement",
        "cancelled",
        "paused",
        "wrong_root",
        "disabled_root",
        "offline_root",
        "stale_link",
        "unknown_publication",
        "yesterday",
        "conflicting_variant",
        "foreign_disagreement",
        "malformed_id",
        "flag_off",
    ],
)
async def test_refresh_settles_only_verified_published_local_watch(
    identity_probe_db, tmp_path, watch_refresh_enabled, monkeypatch, case
):
    _, factory, _ = identity_probe_db
    interest_id, actor = await saved_watch(factory, tmp_path)
    async with factory.begin() as session:
        interest = await session.get(SeriesInterest, interest_id)
        if case == "previous_confirmation":
            interest.state = SeriesInterestState.NEEDS_CONFIRMATION
        if case == "cancelled":
            await cancel_watch(session, interest_id, actor)
        root = await session.get(LibraryRoot, interest.target_library_root_id)
        series = Series(
            title="Different display title",
            sort_title="different",
            monitored=case != "paused",
            preferred_library_root_id=None if case == "wrong_root" else root.id,
        )
        session.add(series)
        await session.flush()
        series_id = series.id
        session.add(Issue(series_id=series_id, issue_number=1, status=IssueStatus.SKIPPED))
        for namespace, identity in [("locg", interest.source_series_id), ("metron", "998")]:
            session.add(
                SeriesExternalIdentity(
                    series_id=series.id,
                    identity_namespace=namespace,
                    external_id=identity,
                    verification_state="stale"
                    if case == "stale_link" and namespace == "locg"
                    else "verified",
                    evidence_kind="user_selection",
                )
            )
        if case == "disabled_root":
            root.enabled = False
    if case == "offline_root":
        (tmp_path / "root").rmdir()
    if case == "flag_off":
        monkeypatch.setenv("PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED", "false")
        get_settings.cache_clear()
    today = datetime.now(UTC).date()
    release = _issue_summary()
    release["store_date"] = date.today().isoformat()
    fields = dict(
        release["series"], publication_state="published", publication_as_of=today.isoformat()
    )
    if case == "yesterday":
        fields["publication_as_of"] = (today - timedelta(days=1)).isoformat()
    if case == "unknown_publication":
        fields["publication_state"] = "unknown"
    if case in {"corroborated", "foreign_disagreement", "malformed_id"}:
        fields["metron_series_id"] = {
            "corroborated": 998,
            "foreign_disagreement": 999,
            "malformed_id": True,
        }[case]
    release["series"] = fields
    if case == "published_next_issue_upcoming":
        release["store_date"] = (today + timedelta(days=30)).isoformat()
    other = {**release, "locg_series_id": 123} if case == "conflicting_variant" else release
    client = ReleaseClient([release, other], upcoming=case == "published_next_issue_upcoming")
    if case == "cross_feed_disagreement":

        class ContradictoryClient(ReleaseClient):
            async def get_upcoming(self):
                variant = {**release, "series": {**fields, "publication_state": "unknown"}}
                return {"weeks": [{"store_date": today.isoformat(), "issues": [variant]}]}

        client = ContradictoryClient([release])
    for _ in range(2):
        await run_whats_new_refresh(session_factory=factory, client=client)
    async with factory() as session:
        interest = await session.get(SeriesInterest, interest_id)
        promoted = case in {
            "tracked",
            "previous_confirmation",
            "corroborated",
            "published_next_issue_upcoming",
        }
        expected = {
            "cancelled": SeriesInterestState.CANCELLED,
            "flag_off": SeriesInterestState.WATCHING,
        }
        assert interest.state is (
            SeriesInterestState.PROMOTED
            if promoted
            else expected.get(case, SeriesInterestState.NEEDS_CONFIRMATION)
        )
        assert interest.resolved_series_id == (series_id if promoted else None)
        assert interest.last_actor_user_id == actor
        assert (await session.get(Series, series_id)).monitored == (case != "paused")
        assert await session.scalar(select(Issue.status)) == IssueStatus.SKIPPED
        assert await session.scalar(select(func.count()).select_from(Series)) == 1
        assert await session.scalar(select(func.count()).select_from(SeriesExternalIdentity)) == 2
    assert not list((tmp_path / "root").glob("*"))


@pytest.mark.parametrize("upcoming", [False, True])
async def test_available_release_requires_confirmation_without_creating_series(
    identity_probe_db, tmp_path, watch_refresh_enabled, upcoming
):
    _, factory, _ = identity_probe_db
    interest_id, _ = await saved_watch(factory, tmp_path)
    release = {**_issue_summary(), "store_date": date.today().isoformat()}
    client = ReleaseClient([release, release], upcoming=upcoming)
    await run_whats_new_refresh(session_factory=factory, client=client)
    await run_whats_new_refresh(session_factory=factory, client=client)
    async with factory() as session:
        interest = await session.get(SeriesInterest, interest_id)
        assert interest.state is SeriesInterestState.NEEDS_CONFIRMATION
        assert interest.resolved_series_id is None
        assert await session.scalar(select(func.count()).select_from(Series)) == 0
        for model in (DownloadHistory, DirectAcquisitionAttempt, AirDcppAcquisition):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
    assert not any((tmp_path / "root").iterdir())


@pytest.mark.parametrize(
    "case",
    [
        "future",
        "absent",
        "invalid_date",
        "conflicting_id",
        "no_id",
        "other_id",
        "no_issue",
        "no_series",
    ],
)
async def test_unavailable_or_invalid_observations_leave_watch_unchanged(
    identity_probe_db, tmp_path, watch_refresh_enabled, case
):
    _, factory, _ = identity_probe_db
    interest_id, _ = await saved_watch(factory, tmp_path)
    release = {**_issue_summary(), "store_date": date.today().isoformat()}
    if case == "future":
        release["store_date"] = (date.today() + timedelta(days=14)).isoformat()
    elif case == "invalid_date":
        release["store_date"] = "not-a-date"
    elif case == "conflicting_id":
        release["locg_series_id"] = 999999
    elif case == "no_id":
        release["locg_series_id"] = None
        release["series"] = {**release["series"], "locg_series_id": None}
    elif case == "other_id":
        release["locg_series_id"] = 999999
        release["series"] = {**release["series"], "locg_series_id": 999999}
    elif case == "no_issue":
        release["locg_issue_id"] = True
    elif case == "no_series":
        release["series"] = None
    await run_whats_new_refresh(
        session_factory=factory, client=ReleaseClient([] if case == "absent" else [release])
    )
    async with factory() as session:
        assert (
            await session.get(SeriesInterest, interest_id)
        ).state is SeriesInterestState.WATCHING


async def test_failed_refresh_preserves_saved_watch(
    identity_probe_db, tmp_path, watch_refresh_enabled
):
    _, factory, _ = identity_probe_db
    interest_id, _ = await saved_watch(factory, tmp_path)

    class FailingClient(ReleaseClient):
        async def get_upcoming(self):
            raise RuntimeError("upstream unavailable")

    with pytest.raises(RuntimeError, match="upstream unavailable"):
        await run_whats_new_refresh(
            session_factory=factory,
            client=FailingClient([{**_issue_summary(), "store_date": date.today().isoformat()}]),
        )
    async with factory() as session:
        assert (
            await session.get(SeriesInterest, interest_id)
        ).state is SeriesInterestState.WATCHING


async def test_cancel_during_fetch_cannot_be_revived_by_refresh(
    identity_probe_db, tmp_path, watch_refresh_enabled
):
    _, factory, _ = identity_probe_db
    interest_id, actor = await saved_watch(factory, tmp_path)
    entered = asyncio.Event()
    resume = asyncio.Event()

    class HeldClient(ReleaseClient):
        async def get_upcoming(self):
            entered.set()
            await resume.wait()
            return await super().get_upcoming()

    task = asyncio.create_task(
        run_whats_new_refresh(
            session_factory=factory,
            client=HeldClient([{**_issue_summary(), "store_date": date.today().isoformat()}]),
        )
    )
    try:
        await entered.wait()
        async with factory.begin() as session:
            await cancel_watch(session, interest_id, actor)
    finally:
        resume.set()
        await task
    async with factory() as session:
        assert (
            await session.get(SeriesInterest, interest_id)
        ).state is SeriesInterestState.CANCELLED


async def test_refresh_feature_flag_off_does_not_change_watch(
    identity_probe_db, tmp_path, watch_refresh_enabled, monkeypatch
):
    _, factory, _ = identity_probe_db
    interest_id, _ = await saved_watch(factory, tmp_path)
    monkeypatch.setenv("PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED", "false")
    get_settings.cache_clear()
    await run_whats_new_refresh(
        session_factory=factory,
        client=ReleaseClient([{**_issue_summary(), "store_date": date.today().isoformat()}]),
    )
    async with factory() as session:
        assert (
            await session.get(SeriesInterest, interest_id)
        ).state is SeriesInterestState.WATCHING


async def test_promoted_watch_history_is_not_reopened_by_refresh(
    identity_probe_db, tmp_path, watch_refresh_enabled
):
    _, factory, _ = identity_probe_db
    interest_id, _ = await saved_watch(factory, tmp_path)
    async with factory.begin() as session:
        interest = await session.get(SeriesInterest, interest_id)
        interest.state = SeriesInterestState.PROMOTED
    await run_whats_new_refresh(
        session_factory=factory,
        client=ReleaseClient([{**_issue_summary(), "store_date": date.today().isoformat()}]),
    )
    async with factory() as session:
        assert (
            await session.get(SeriesInterest, interest_id)
        ).state is SeriesInterestState.PROMOTED
