"""Exercise the real queue on disposable catalogs, including interruption and review."""

import json
import re
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullbox.config import get_settings
from pullbox.core.encryption import encrypt_secret
from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series
from pullbox.models.config import SystemConfig
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.metadata_source_account import MetadataSourceAccount
from pullbox.models.provider_cache import MetadataProviderCacheEntry
from pullbox.models.publisher import Publisher
from pullbox.providers.metadata.sources import ComicVineLocalSource
from pullbox.schemas.metadata_sources import (
    MetadataFetch,
    ProviderIssueRead,
    ProviderSeriesRead,
    SourceCapability,
    SourceStatus,
)
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from pullbox.services.metadata_baselines import load_metadata_baseline
from pullbox.services.metadata_read_cache import MetadataReadCache
from pullbox.utilities import router
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import ItemState, JobState, UtilityJob, UtilityJobItem
from tests.sqlite_schema import create_test_schema
from tests.ui.test_utilities_enrichment import LINK, LOCAL, URL, catalog, seed  # noqa: F401

pytest_plugins = ["conftest_security"]
pytestmark = pytest.mark.usefixtures("catalog")


@pytest.fixture
async def sec_db(tmp_path_factory):
    # A cancellation poll must not share the worker's in-memory SQLite connection.
    path = tmp_path_factory.mktemp("enrichment-db") / "queue.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    try:
        async with engine.begin() as connection:
            await create_test_schema(connection)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.fixture
def manager(sec_db, monkeypatch):
    from pullbox.utilities.executors.metadata_enrichment import EnrichmentExecutor

    queue = JobQueueManager(sec_db)
    queue.register_executor("metadata_enrichment", EnrichmentExecutor)
    monkeypatch.setattr(router, "_queue_manager", queue)
    monkeypatch.setattr(router, "_schedule_dispatch", lambda mgr: None)
    return queue


def headers(client):
    csrf = AuthService.get_csrf_token_from_session(client.cookies[SESSION_COOKIE_NAME])
    return {"X-CSRF-Token": csrf}


async def post(client, path, **data):
    response = await client.post(path, data=data, headers=headers(client), follow_redirects=False)
    assert response.status_code == 303, response.text[:300]
    return response.headers["location"]


async def whole(client, sid):
    return await post(client, URL + "/whole", series_id=sid)


async def test_library_refresh_default_and_explicit_managed_apply(
    authenticated_client, sec_db, manager, monkeypatch
):
    client = authenticated_client
    sid = await seed(sec_db)
    home = await client.get(URL)
    assert "Refresh library metadata" in home.text and "Missing values only" in home.text
    assert "Refresh existing metadata" in home.text and "Verified edition" in home.text
    form = {"series_id": sid, "groups": "pages", "catalog": "all"}
    job = await post(client, URL + "/whole", **form)
    await manager.dispatch_next()
    receipt = await apply(client, job)
    await manager.dispatch_next()
    assert "Filled 1 missing value" in (await client.get(receipt)).text
    old = ComicVineLocalSource.issue

    async def newer(self, identifier, **kw):
        result = await old(self, identifier, **kw)
        return result.model_copy(update={"data": result.data.model_copy(update={"page_count": 41})})

    monkeypatch.setattr(ComicVineLocalSource, "issue", newer)
    missing = await post(client, URL + "/whole", **form, refresh_mode="missing")
    await manager.dispatch_next()
    assert 'name="preview_token"' not in (await client.get(missing)).text
    refresh = await post(client, URL + "/whole", **form, refresh_mode="managed")
    await manager.dispatch_next()
    preview = await client.get(refresh)
    assert "Refresh existing metadata" in preview.text and "Current value" in preview.text
    assert "Apply 1 change" in preview.text
    async with sec_db() as db:
        assert (await db.scalar(select(Issue))).page_count == 37
    applied = await apply(client, refresh)
    await manager.dispatch_next()
    assert "Updated 1 value" in (await client.get(applied)).text
    async with sec_db() as db:
        issue = await db.scalar(select(Issue))
        assert issue.page_count == 41 and issue.description is None and issue.title == "Already set"
        assert (await db.get(Series, sid)).description is None
        assert all(
            j.job_type == "metadata_enrichment" for j in await db.scalars(select(UtilityJob))
        )


@pytest.mark.parametrize("mode", ["", "replace", ["managed", "missing"]])
async def test_library_refresh_rejects_ambiguous_modes(authenticated_client, sec_db, manager, mode):
    sid = await seed(sec_db)
    client = authenticated_client
    response = await client.post(
        URL + "/whole", data={"series_id": sid, "refresh_mode": mode}, headers=headers(client)
    )
    assert response.status_code == 422
    async with sec_db() as db:
        assert not await db.scalar(select(UtilityJob))


async def apply(client, path):
    response = await client.get(path)
    proof = re.search(r'name="preview_token" value="([^"]+)"', response.text)
    assert proof, response.text[-500:]
    return await post(client, path + "/apply", preview_token=proof[1])


async def test_run_history_pages_owned_runs_before_rendering_and_filters_by_saved_mode(
    authenticated_client,
    sec_user,
    sec_db,
    catalog,  # noqa: F811
    monkeypatch,
):
    client = authenticated_client
    stamp = "2026-12-12T19:15:00+00:00"
    monkeypatch.setattr(
        "pullbox.ui.utilities_routes._utility_history_timestamp_label",
        lambda value: "Local time" if value == stamp else "Wrong time",
    )
    async with sec_db.begin() as db:
        for index in range(13):
            config = {"owner": sec_user.id, "mode": "apply" if index == 10 else "preview"}
            if index in (9, 10):
                config["recheck"] = {"job_id": "original"}
            if index == 11:
                config["owner"] += 1
            db.add(
                UtilityJob(
                    id=f"job{index:02d}",
                    display_name=f"Saved run {index:02d}",
                    created_at=stamp,
                    created_by=sec_user.username,
                    total_items=index + 1,
                    state=JobState.PAUSED if index == 6 else JobState.COMPLETED,
                    job_type="metadata_enrichment" if index != 12 else "file_convert",
                    config=json.dumps(config),
                )
            )
    first = await client.get(URL)
    assert first.status_code == 200
    assert "Saved run 11" not in first.text and "Saved run 12" not in first.text
    assert re.findall(r"Saved run (\d\d)", first.text) == [
        "10",
        "09",
        "08",
        "07",
        "06",
        "05",
        "04",
        "03",
    ]
    assert "Local time" in first.text and "11 records" in first.text and "Paused" in first.text
    counts = " ".join(re.sub(r"<[^>]*>", " ", first.text).split())
    assert "All runs 11" in counts and "Previews 9" in counts
    assert "Rechecks 1" in counts and "Apply 1" in counts
    for kind, names in [("all", ["02", "01", "00"]), ("preview", ["00"])]:
        second = await client.get(URL, params={"runs": kind, "page": 2})
        assert re.findall(r"Saved run (\d\d)", second.text) == names
        assert f'href="{URL}/jobs/job00"' in second.text
        assert 'data-page-url="' in second.text and f"runs={kind}&amp;page=1" in second.text
    for kind, expected in [("recheck", "09"), ("apply", "10")]:
        subset = await client.get(URL, params={"runs": kind})
        assert re.findall(r"Saved run (\d\d)", subset.text) == [expected]
    assert (await client.get(URL + "?runs=anything")).status_code == 422
    assert not catalog
    async with sec_db() as db:
        assert len((await db.scalars(select(UtilityJob))).all()) == 13


async def test_run_history_is_hidden_for_api_key_requests(
    authenticated_client, unauthenticated_client, sec_api_key, sec_db, manager
):
    path = await whole(authenticated_client, await seed(sec_db))
    assert path in (await authenticated_client.get(URL)).text
    response = await unauthenticated_client.get(URL, headers={"X-API-Key": sec_api_key})
    assert response.status_code == 401
    assert path not in response.text and 'id="enrichment-runs"' not in response.text


async def test_run_history_opens_older_saved_results_without_another_preview(
    authenticated_client,
    sec_db,
    manager,
    catalog,  # noqa: F811
):
    client = authenticated_client
    sid = await seed(sec_db)
    path = await whole(client, sid)
    await manager.dispatch_next()
    before = catalog.copy()
    for _ in range(8):
        await whole(client, sid)
    assert path not in (await client.get(URL)).text
    older = await client.get(URL + "?runs=preview&page=2")
    assert f'href="{path}"' in older.text
    assert "Catalog overview" in (await client.get(path)).text
    assert catalog == before
    empty = await client.get(URL + "?runs=recheck")
    assert "No rechecks yet" in empty.text and "All runs" in empty.text
    assert "Preview metadata: Gap Finder" not in empty.text


@pytest.fixture
async def publisher_library(sec_db, monkeypatch, catalog):  # noqa: F811
    first = await seed(sec_db)
    async with sec_db.begin() as db:
        publisher = Publisher(name="Twin Press")
        other = Publisher(name="Twin Press")
        db.add_all([publisher, other])
        await db.flush()
        (await db.get(Series, first)).publisher_id = publisher.id
        (await db.scalar(select(Issue))).status = IssueStatus.OWNED
        second = Series(
            title="Second", sort_title="Second", publisher_id=publisher.id, year_start=2024
        )
        empty = Series(title="Missing link", sort_title="Missing link", publisher_id=publisher.id)
        outside = Series(title="Outside", sort_title="Outside", publisher_id=other.id)
        db.add_all([second, empty, outside])
        await db.flush()
        issue = Issue(series_id=second.id, issue_number=1)
        db.add_all([issue, Issue(series_id=outside.id, issue_number=1)])
        await db.flush()
        db.add(SeriesExternalIdentity(series_id=second.id, external_id="43", **LINK))
        db.add(IssueExternalIdentity(issue_id=issue.id, external_id="201", **LINK))
    original = ComicVineLocalSource.issue

    async def fetch(self, identifier, **kwargs):
        if identifier != "201":
            return await original(self, identifier, **kwargs)
        catalog.append(("issue", identifier))
        return MetadataFetch(
            status=SourceStatus.OK,
            data=ProviderIssueRead(
                **LOCAL,
                external_id=identifier,
                series_external_id="43",
                issue_number_text="1",
                title="Second title",
                page_count=45,
            ),
        )

    monkeypatch.setattr(ComicVineLocalSource, "issue", fetch)
    return publisher.id, other.id, first, second.id, empty.id


LIBRARY_FORM = {"scope": "library", "owned_only": "false", "groups": "all", "catalog": "all"}


async def seed_cached_details(factory, source, *, number="1", parent="42", priority=1):
    sid = await seed(factory)
    async with factory.begin() as db:
        issue = await db.scalar(select(Issue))
        for cls in (SeriesExternalIdentity, IssueExternalIdentity):
            (await db.scalar(select(cls))).identity_namespace = source.identity_namespace
        db.add(
            MetadataSourceConfig(
                source=source.value,
                priority=priority,
                revision=3,
                enabled=True,
                credential_secret="unused" if source == MetadataSource.METRON_API else None,
            )
        )
        if source != MetadataSource.METRON_API:
            key = (
                "comicvine_api_key"
                if source == MetadataSource.COMICVINE_API
                else "gcd_www_comics_org_api_token"
            )
            db.add(SystemConfig(key=key, value="unused", value_type="secret"))
    cache = MetadataReadCache(factory)
    series = ProviderSeriesRead(
        source=source,
        identity_namespace=source.identity_namespace,
        external_id="42",
        title="From cache",
        description="Saved series summary",
    )
    detail = ProviderIssueRead(
        source=source,
        identity_namespace=source.identity_namespace,
        external_id="101",
        series_external_id=parent,
        issue_number_text=number,
        title="Saved title",
        description="Saved issue summary",
        page_count=48,
        content_rating="Mature",
    )
    for capability, row in [
        (SourceCapability.SERIES_DETAILS, series),
        (SourceCapability.ISSUE_DETAILS, detail),
    ]:
        await cache.get(
            source,
            3,
            capability,
            row.external_id,
            1,
            MetadataFetch[type(row)],
            AsyncMock(return_value=MetadataFetch(status=SourceStatus.OK, data=row)),
            lambda _: None,
            conditional=False,
        )
    return sid, issue.id


def forbid_online(monkeypatch, *, gcd_enabled=True):
    settings = get_settings().model_copy(update={"metadata_gcd_api_v2_enabled": gcd_enabled})
    monkeypatch.setattr(
        "pullbox.services.metadata_enrichment.get_settings", lambda: settings, raising=False
    )

    def forbidden(*args, **kwargs):
        pytest.fail("Offline enrichment must never decrypt credentials or call an API")

    monkeypatch.setattr("pullbox.services.metadata_sources.get_comicvine_api_key", forbidden)
    monkeypatch.setattr("pullbox.services.metadata_sources.decrypt_secret", forbidden)
    monkeypatch.setattr(MetadataReadCache, "get", forbidden)
    for name in ("_api", "_metron", "_gcd_api"):
        monkeypatch.setattr("pullbox.providers.metadata.sources." + name, forbidden)


@pytest.mark.parametrize(
    "source,label",
    [
        (MetadataSource.METRON_API, "Metron"),
        (MetadataSource.COMICVINE_API, "ComicVine API"),
        (MetadataSource.GCD_API_V2, "GCD API"),
    ],
)
async def test_cached_details_are_opt_in_verified_and_rechecked_across_library(
    authenticated_client, sec_db, manager, monkeypatch, source, label
):
    sid, iid = await seed_cached_details(sec_db, source)
    forbid_online(monkeypatch)
    client = authenticated_client
    ordinary = await client.get(URL, params={"series_id": sid})
    assert (
        "Saved issue summary" not in ordinary.text and "Saved series summary" not in ordinary.text
    )
    estimate = await client.get(URL, params={"by": "library", "catalog": "local_cached"})
    assert estimate.status_code == 200
    assert "Linked issues: 1 of 1" in " ".join(re.sub(r"<[^>]*>", "", estimate.text).split())
    path = await post(client, URL + "/library", **{**LIBRARY_FORM, "catalog": "local_cached"})
    await manager.dispatch_next()
    result = await client.get(path)
    assert "Saved issue summary" in result.text and "Saved series summary" in result.text
    assert label + " (cached)" in result.text and "Saved title" not in result.text
    rating = source != MetadataSource.COMICVINE_API
    expected = 4 if rating else 3
    assert f"{expected} suggested values" in result.text
    applied = await apply(client, path)
    await manager.dispatch_next()
    receipt = await client.get(applied)
    assert f"Filled {expected} missing values" in receipt.text
    assert 'name="catalog" value="local_cached"' in receipt.text
    async with sec_db() as db:
        assert (await db.get(Series, sid)).description == "Saved series summary"
        issue = await db.get(Issue, iid)
        assert issue.title == "Already set" and issue.description == "Saved issue summary"
        assert issue.page_count == 48
        assert issue.content_rating == ("Mature" if rating else None)
        assert issue.age_classification == ("Mature" if rating else None)
        saved = await load_metadata_baseline(db, MetadataEntityKind.ISSUE, iid)
        assert {o.source for o in saved.snapshot.origins} == {source}


@pytest.mark.parametrize(
    "case",
    [
        "expired",
        "revision",
        "disabled",
        "flag",
        "parent",
        "number",
        "stale",
        "removed",
        "unnumbered",
    ],
)
async def test_cached_details_reject_untrusted_issue_evidence(
    authenticated_client, sec_db, monkeypatch, case
):
    sid, _ = await seed_cached_details(
        sec_db,
        MetadataSource.GCD_API_V2,
        number="2" if case == "number" else "[nn]" if case == "unnumbered" else "1",
        parent="999" if case == "parent" else "42",
    )
    forbid_online(monkeypatch, gcd_enabled=case != "flag")
    async with sec_db.begin() as db:
        cfg = await db.scalar(select(MetadataSourceConfig))
        if case == "expired":
            for cached in await db.scalars(select(MetadataProviderCacheEntry)):
                cached.expires_at = datetime.now(UTC) - timedelta(seconds=2)
        elif case == "revision":
            cfg.revision += 1
        elif case == "disabled":
            cfg.enabled = False
        elif case == "stale":
            (
                await db.scalar(select(SeriesExternalIdentity))
            ).verification_state = IdentityVerificationState.STALE
        elif case == "removed":
            await db.delete(await db.get(SystemConfig, "gcd_www_comics_org_api_token"))
    response = await authenticated_client.get(
        URL, params={"series_id": sid, "groups": "pages", "catalog": "local_cached"}
    )
    assert response.status_code == 200
    assert "0 suggested values" in response.text and 'name="preview_token"' not in response.text


async def test_cached_details_priority_and_expiration_between_preview_and_apply(
    authenticated_client, sec_db, manager, monkeypatch
):
    sid, iid = await seed_cached_details(sec_db, MetadataSource.COMICVINE_API, priority=100)
    forbid_online(monkeypatch)
    client = authenticated_client
    scope = {"series_id": sid, "groups": "pages", "catalog": "local_cached"}
    page = await client.get(URL, params=scope)
    assert page.status_code == 200 and "ComicVine Local" in page.text
    assert "ComicVine API (cached)" not in page.text
    async with sec_db.begin() as db:
        db.add(MetadataSourceConfig(source="comicvine_local", enabled=False, priority=1))
    path = await post(client, URL + "/whole", **scope)
    await manager.dispatch_next()
    assert "ComicVine API (cached)" in (await client.get(path)).text
    applied = await apply(client, path)
    async with sec_db.begin() as db:
        for cached in await db.scalars(select(MetadataProviderCacheEntry)):
            cached.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await manager.dispatch_next()
    receipt = await client.get(applied)
    assert "Changed since preview" in receipt.text and "Filled 0 missing values" in receipt.text
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).page_count is None


async def online_issue(factory, monkeypatch, *, source=MetadataSource.METRON_API, cached=False):
    sid, iid = await seed_cached_details(factory, source)
    async with factory.begin() as db:
        if not cached:
            for row in await db.scalars(select(MetadataProviderCacheEntry)):
                await db.delete(row)
        if source == MetadataSource.METRON_API:
            (await db.scalar(select(MetadataSourceConfig))).credential_secret = encrypt_secret(
                "test-only-token"
            )
        else:
            (
                await db.scalar(
                    select(SystemConfig).where(
                        SystemConfig.key.in_(("gcd_www_comics_org_api_token", "comicvine_api_key"))
                    )
                )
            ).value = encrypt_secret("test-only-token")
    settings = get_settings().model_copy(update={"metadata_gcd_api_v2_enabled": True})
    monkeypatch.setattr("pullbox.services.metadata_enrichment.get_settings", lambda: settings)
    adapter = AsyncMock(issue=AsyncMock())
    adapter.issue.return_value = MetadataFetch(
        status=SourceStatus.OK,
        data=ProviderIssueRead(
            source=source,
            identity_namespace=source.identity_namespace,
            external_id="101",
            series_external_id="42",
            issue_number_text="1",
            page_count=52,
            content_rating="Mature",
            title="Do not overwrite",
        ),
    )

    def choose(runtime):
        assert runtime.policy.source == source
        return adapter

    for name in ("_api", "_metron", "_gcd_api"):
        monkeypatch.setattr("pullbox.providers.metadata.sources." + name, choose)
    form = dict(
        series_id=sid,
        issue_ids=[iid],
        catalog="local_cached",
        groups="pages",
        online_source=source.value,
    )
    return form, adapter


@pytest.mark.parametrize(
    "source", [MetadataSource.METRON_API, MetadataSource.GCD_API_V2, MetadataSource.COMICVINE_API]
)
async def test_selected_online_preview_rechecks_offline_only(
    authenticated_client, sec_db, manager, monkeypatch, source
):
    form, adapter = await online_issue(sec_db, monkeypatch, source=source)
    if source == MetadataSource.COMICVINE_API:
        async with sec_db.begin() as db:
            db.add(MetadataSourceConfig(source="comicvine_local", enabled=False, priority=1))
    client = authenticated_client
    path = await post(client, URL + "/selected", **form)
    adapter.issue.assert_not_awaited()
    await manager.dispatch_next()
    adapter.issue.assert_awaited_once_with("101", validator=None)
    response = await client.get(path)
    assert "1 suggested value" in response.text and "Online lookup:" in response.text
    assert 'name="online_source"' not in response.text
    async with sec_db() as db:
        assert (await db.get(Issue, form["issue_ids"][0])).page_count is None
    receipt = await apply(client, path)
    await manager.dispatch_next()
    assert "Filled 1 missing value" in (await client.get(receipt)).text
    adapter.issue.assert_awaited_once()
    async with sec_db() as db:
        issue = await db.get(Issue, form["issue_ids"][0])
        assert issue.page_count == 52 and issue.title == "Already set"
        assert issue.content_rating is None
        saved = await load_metadata_baseline(db, MetadataEntityKind.ISSUE, issue.id)
        assert {o.source for o in saved.snapshot.origins} == {source}


@pytest.mark.parametrize("source", [MetadataSource.COMICVINE_API, MetadataSource.METRON_API])
async def test_selected_appearances_take_one_read_and_apply_offline(
    authenticated_client, sec_db, manager, monkeypatch, source
):
    from pullbox.services.metadata_issue_appearances import read_appearances

    form, adapter = await online_issue(sec_db, monkeypatch, source=source)
    form["groups"] = "appearances"
    detail = adapter.issue.return_value.data
    detail.list_choices = {"characters": ("Jo", "Sam"), "locations": ("Mars",)}
    detail.resource_ids = {"characters": ("10", "9")}
    client = authenticated_client
    path = await post(client, URL + "/selected", **form)
    await manager.dispatch_next()
    result = await client.get(path)
    assert (
        "Jo; Sam" in result.text and "Mars" in result.text and "2 suggested values" in result.text
    )
    receipt = await apply(client, path)
    await manager.dispatch_next()
    assert "Filled 2 missing values" in (await client.get(receipt)).text
    adapter.issue.assert_awaited_once()
    async with sec_db() as db:
        iid = form["issue_ids"][0]
        rows = await read_appearances(db, [iid])
        assert rows[iid, "characters"] == [
            (0, "Jo", source.value, "10"),
            (1, "Sam", source.value, "9"),
        ]
        assert (await db.get(Issue, iid)).page_count is None


@pytest.mark.parametrize("case", ["cached", "filled", "stale", "changed", "local", "offline"])
async def test_selected_online_preview_avoids_unneeded_requests(
    authenticated_client, sec_db, manager, monkeypatch, case
):
    source = MetadataSource.COMICVINE_API if case == "local" else MetadataSource.METRON_API
    form, adapter = await online_issue(sec_db, monkeypatch, source=source, cached=case == "cached")
    if case == "offline":
        form.pop("online_source")
    path = await post(authenticated_client, URL + "/selected", **form)
    async with sec_db.begin() as db:
        if case == "filled":
            (await db.get(Issue, form["issue_ids"][0])).page_count = 0
        elif case == "stale":
            (
                await db.scalar(select(SeriesExternalIdentity))
            ).verification_state = IdentityVerificationState.STALE
        elif case == "changed":
            (await db.scalar(select(MetadataSourceConfig))).revision += 1
    await manager.dispatch_next()
    response = await authenticated_client.get(path)
    adapter.issue.assert_not_awaited()
    if case in ("cached", "local"):
        assert "1 suggested value" in response.text
    else:
        assert "0 suggested values" in response.text
    if case == "changed":
        assert "settings changed" in response.text


@pytest.mark.parametrize("case", ["all", "ratings", "disabled", "unknown", "multiple"])
async def test_selected_online_preview_requires_explicit_valid_scope(
    authenticated_client, sec_db, manager, monkeypatch, case
):
    form, adapter = await online_issue(sec_db, monkeypatch)
    if case == "all":
        form["catalog"] = "all"
    elif case == "ratings":
        form["groups"] = "ratings"
    elif case == "disabled":
        async with sec_db.begin() as db:
            (await db.scalar(select(MetadataSourceConfig))).enabled = False
    elif case == "multiple":
        form["online_source"] = ["metron_api", "metron_api"]
    else:
        form["online_source"] = "gcd_local"
    response = await authenticated_client.post(
        URL + "/selected", data=form, headers=headers(authenticated_client), follow_redirects=False
    )
    assert response.status_code == 422
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob)) is None
    adapter.issue.assert_not_awaited()


@pytest.mark.parametrize("case", ["rate", "parent", "number", "expired"])
async def test_selected_online_preview_stops_on_bad_evidence(
    authenticated_client, sec_db, manager, monkeypatch, case
):
    from pullbox.services.metadata_discovery import MetadataSourceError

    form, adapter = await online_issue(sec_db, monkeypatch)
    if case == "rate":
        adapter.issue.side_effect = MetadataSourceError(SourceStatus.RATE_LIMITED, 60)
    elif case in ("parent", "number"):
        field = "series_external_id" if case == "parent" else "issue_number_text"
        adapter.issue.return_value = MetadataFetch(
            status=SourceStatus.OK,
            data=adapter.issue.return_value.data.model_copy(update={field: "999"}),
        )
    path = await post(authenticated_client, URL + "/selected", **form)
    await manager.dispatch_next()
    response = await authenticated_client.get(path)
    if case == "expired":
        receipt = await apply(authenticated_client, path)
        async with sec_db.begin() as db:
            for row in await db.scalars(select(MetadataProviderCacheEntry)):
                row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await manager.dispatch_next()
        assert "Changed since preview" in (await authenticated_client.get(receipt)).text
    else:
        assert "0 suggested values" in response.text and 'name="preview_token"' not in response.text
        if case == "rate":
            assert "try again in 60 seconds" in response.text
            assert "Needs attention 1" in result_counts(response)
    adapter.issue.assert_awaited_once()
    async with sec_db() as db:
        assert (await db.get(Issue, form["issue_ids"][0])).page_count is None


async def test_selected_online_preview_respects_metron_rejection_on_next_issue(
    authenticated_client, sec_db, manager, monkeypatch
):
    from pullbox.services.metadata_discovery import MetadataSourceError

    form, adapter = await online_issue(sec_db, monkeypatch)
    async with sec_db.begin() as db:
        second = Issue(series_id=form["series_id"], issue_number=2)
        db.add(second)
        await db.flush()
        db.add(
            IssueExternalIdentity(
                issue_id=second.id,
                external_id="102",
                **{**LINK, "identity_namespace": MetadataSource.METRON_API.identity_namespace},
            )
        )
        form["issue_ids"].append(second.id)
    adapter.issue.side_effect = MetadataSourceError(SourceStatus.AUTHENTICATION_FAILED)
    path = await post(authenticated_client, URL + "/selected", **form)
    await manager.dispatch_next()
    response = await authenticated_client.get(path)
    assert "Needs attention 2" in result_counts(response)
    assert response.text.count("credentials were rejected") == 2
    adapter.issue.assert_awaited_once_with("101", validator=None)


@pytest.mark.parametrize("path", ["/whole", "/library"])
async def test_selected_online_preview_never_widens_to_bulk_jobs(
    authenticated_client, sec_db, manager, monkeypatch, path
):
    form, adapter = await online_issue(sec_db, monkeypatch)
    form.pop("issue_ids")
    if path == "/library":
        form.update(scope="library", owned_only="false")
        form.pop("series_id")
    response = await authenticated_client.post(
        URL + path, data=form, headers=headers(authenticated_client), follow_redirects=False
    )
    assert response.status_code == 422
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob)) is None
    adapter.issue.assert_not_awaited()


async def deferred_preview(client, factory, manager, monkeypatch, status, *, seconds=None):
    from pullbox.services.metadata_discovery import MetadataSourceError

    form, adapter = await online_issue(factory, monkeypatch)
    adapter.issue.side_effect = MetadataSourceError(status, seconds)
    path = await post(client, URL + "/selected", **form)
    await manager.dispatch_next()
    adapter.issue.assert_awaited_once()
    adapter.issue.side_effect = None
    return path, form, adapter


@pytest.mark.parametrize(
    "status", [SourceStatus.RATE_LIMITED, SourceStatus.TIMEOUT, SourceStatus.UNAVAILABLE]
)
async def test_deferred_lookup_waits_for_account_and_only_retries_on_request(
    authenticated_client, sec_db, manager, monkeypatch, status
):
    client = authenticated_client
    path, form, adapter = await deferred_preview(client, sec_db, manager, monkeypatch, status)
    url = path + "?result=deferred"
    assert "Deferred 1" in result_counts(await client.get(path))
    waiting = await client.get(url)
    assert "Check availability" in waiting.text and "Retry 1 Metron lookup" not in waiting.text
    assert (await client.post(path + "/retry-deferred", headers=headers(client))).status_code == 409
    async with sec_db.begin() as db:
        account = await db.scalar(select(MetadataSourceAccount))
        account.retry_at = datetime.now(UTC) - timedelta(seconds=5)
        assert len((await db.scalars(select(UtilityJob))).all()) == 1
    ready = await client.get(url, headers={"HX-Target": "enrichment-job"})
    assert "Retry 1 Metron lookup" in ready.text and "Preview again" in ready.text
    adapter.issue.assert_awaited_once()
    retry = await post(client, path + "/retry-deferred")
    assert retry != path and await post(client, path + "/retry-deferred") == retry
    await manager.dispatch_next()
    assert adapter.issue.await_count == 2
    assert "1 suggested value" in (await client.get(retry)).text
    assert "View retry" in (await client.get(url)).text
    assert "Deferred 1" in result_counts(await client.get(path))
    async with sec_db() as db:
        assert (await db.get(Issue, form["issue_ids"][0])).page_count is None
    receipt = await apply(client, retry)
    await manager.dispatch_next()
    assert "Filled 1 missing value" in (await client.get(receipt)).text
    assert adapter.issue.await_count == 2


async def test_deferred_lookup_preserves_provider_delay_after_account_hold_clears(
    authenticated_client, sec_db, manager, monkeypatch
):
    client = authenticated_client
    path, _, adapter = await deferred_preview(
        client, sec_db, manager, monkeypatch, SourceStatus.RATE_LIMITED, seconds=120
    )
    async with sec_db.begin() as db:
        account = await db.scalar(select(MetadataSourceAccount))
        account.status = None
        account.retry_at = None
    waiting = await client.get(path + "?result=deferred")
    assert "Check availability" in waiting.text and "Retry 1 Metron lookup" not in waiting.text
    assert (await client.post(path + "/retry-deferred", headers=headers(client))).status_code == 409
    adapter.issue.assert_awaited_once()


@pytest.mark.parametrize("case", ["settings", "account", "link", "filled", "ownership"])
async def test_deferred_lookup_rechecks_scope_without_spending_quota(
    authenticated_client, sec_db, manager, monkeypatch, case
):
    from pullbox.services.metadata_discovery import MetadataSourceError

    client = authenticated_client
    form, adapter = await online_issue(sec_db, monkeypatch)
    async with sec_db.begin() as db:
        (await db.scalar(select(Issue))).status = IssueStatus.OWNED
    adapter.issue.side_effect = MetadataSourceError(SourceStatus.TIMEOUT)
    path = await post(client, URL + "/selected", owned_only="true", **form)
    await manager.dispatch_next()
    async with sec_db.begin() as db:
        account = await db.scalar(select(MetadataSourceAccount))
        account.retry_at = datetime.now(UTC) - timedelta(seconds=5)
        if case == "settings":
            (await db.scalar(select(MetadataSourceConfig))).revision += 1
        elif case == "account":
            account.status = SourceStatus.AUTHENTICATION_FAILED.value
            account.retry_at = None
        elif case == "filled":
            (await db.scalar(select(Issue))).page_count = 12
        elif case == "ownership":
            (await db.scalar(select(Issue))).status = IssueStatus.WANTED
        elif case == "link":
            (
                await db.scalar(select(IssueExternalIdentity))
            ).verification_state = IdentityVerificationState.STALE
    if case in {"settings", "account", "ownership"}:
        response = await client.post(path + "/retry-deferred", headers=headers(client))
        assert response.status_code == 409
        if case != "ownership":
            html = (await client.get(path + "?result=deferred")).text
            assert "Metadata settings" in html and "Retry 1 Metron lookup" not in html
    else:
        retry = await post(client, path + "/retry-deferred")
        await manager.dispatch_next()
        assert "0 suggested values" in (await client.get(retry)).text
    adapter.issue.assert_awaited_once()


@pytest.mark.parametrize(
    "status", [SourceStatus.AUTHENTICATION_FAILED, SourceStatus.INCOMPATIBLE_RESPONSE]
)
async def test_deferred_lookup_excludes_permanent_errors(
    authenticated_client, sec_db, manager, monkeypatch, status
):
    client = authenticated_client
    path, _, adapter = await deferred_preview(client, sec_db, manager, monkeypatch, status)
    counts = result_counts(await client.get(path))
    assert "Deferred" not in counts and "Needs attention 1" in counts
    assert (await client.post(path + "/retry-deferred", headers=headers(client))).status_code == 409
    adapter.issue.assert_awaited_once()


async def test_deferred_lookup_uses_only_saved_targets_across_pages(
    authenticated_client, sec_db, manager, monkeypatch
):
    from pullbox.services.metadata_discovery import MetadataSourceError

    client = authenticated_client
    form, adapter = await online_issue(sec_db, monkeypatch)
    async with sec_db.begin() as db:
        for number in range(2, 28):
            issue = Issue(
                series_id=form["series_id"], issue_number=number, status=IssueStatus.OWNED
            )
            db.add(issue)
            await db.flush()
            db.add(
                IssueExternalIdentity(
                    issue_id=issue.id,
                    external_id=str(100 + number),
                    **{**LINK, "identity_namespace": MetadataSource.METRON_API.identity_namespace},
                )
            )
            form["issue_ids"].append(issue.id)
    # First issue succeeds. The other lookups time out locally, without an account hold.
    adapter.issue.side_effect = [adapter.issue.return_value] + [
        MetadataSourceError(SourceStatus.TIMEOUT, account_failure=False) for _ in range(26)
    ]
    path = await post(client, URL + "/selected", **form)
    await manager.dispatch_next()
    assert adapter.issue.await_count == 27
    page = await client.get(path + "?result=deferred&page=2")
    assert "Deferred 26" in result_counts(page) and "Suggestions 1" in result_counts(page)
    assert f'href="/issues/{form["issue_ids"][-1]}"' in page.text
    assert ">#27</a></dt>" in page.text and "#1</" not in page.text
    assert "Retry 26 Metron lookups" in page.text and 'name="preview_token"' not in page.text
    retry = await post(
        client,
        path + "/retry-deferred",
        issue_ids=form["issue_ids"][:1],
        online_source="gcd_api_v2",
        groups="all",
    )
    async with sec_db() as db:
        config = json.loads((await db.get(UtilityJob, retry.rsplit("/", 1)[1])).config)
        assert config["selected_ids"] == form["issue_ids"][1:]
        assert [t["id"] for t in config["targets"]] == form["issue_ids"][1:]
        assert config["online_source"] == "metron_api" and config["groups"] == "pages"
    assert adapter.issue.await_count == 27


def result_counts(response):
    assert response.status_code == 200
    nav = re.search(r'<nav [^>]*aria-label="Result filters".*?</nav>', response.text, re.S)
    assert nav, "The run must summarize records across every page."
    return " ".join(re.sub(r"<[^>]*>", " ", nav[0]).split())


async def test_match_filters_distinguish_stale_wrong_parent_number_and_outage(
    authenticated_client,
    sec_db,
    manager,
    catalog,  # noqa: F811
):
    client = authenticated_client
    sid = await seed(sec_db, 6)
    async with sec_db.begin() as db:
        missing = Issue(series_id=sid, issue_number=7)
        db.add(missing)
        await db.flush()
        ids = list(await db.scalars(select(Issue.id).order_by(Issue.issue_number)))
    path = await post(client, URL + "/whole", series_id=sid, groups="pages")
    await manager.dispatch_next()
    calls = catalog.copy()
    counts = result_counts(await client.get(path))
    assert "Unmatched 1" in counts and "Check match 3" in counts
    assert "Needs attention 4" in counts and "Review links 1" in counts
    check = await client.get(path + "?result=check_match")
    assert 'name="preview_token"' not in check.text and "Review all suggestions" in check.text
    for iid in ids[1:4]:
        assert f'href="/issues/{iid}"' in check.text
    assert "The saved issue link is not verified." in check.text
    assert "ComicVine Local lists #6. Your library has #4." in check.text
    assert "unavailable" not in check.text and "#link-provider=" not in check.text
    unmatched = await client.get(path + "?result=unmatched")
    assert "No verified issue link for the selected sources." in unmatched.text
    assert f'href="/issues/{missing.id}#link-provider=comicvine_local"' in unmatched.text
    assert "Review the provider issue number." not in unmatched.text
    assert "unavailable" in (await client.get(path + "?result=attention")).text
    assert catalog == calls


async def test_match_filters_use_the_right_parent_and_leave_old_results_alone(
    authenticated_client, sec_db, manager, publisher_library
):
    client = authenticated_client
    _, _, _, _, empty = publisher_library
    async with sec_db() as db:
        outside = await db.scalar(select(Series.id).where(Series.title == "Outside"))
    path = await post(client, URL + "/library", **LIBRARY_FORM)
    await manager.dispatch_next()
    missing = await client.get(path + "?result=unmatched")
    assert "Unmatched 3" in result_counts(missing)
    assert f'href="/series/{empty}#link-provider=comicvine_local"' in missing.text
    assert f'href="/series/{outside}"' in missing.text
    assert 'href="/issues/' not in missing.text
    assert "Link the series before matching this issue." in missing.text
    async with sec_db.begin() as db:
        for item in await db.scalars(select(UtilityJobItem)):
            record = json.loads(item.after_state)
            record.pop("match_review", None)
            item.after_state = json.dumps(record)
    counts = result_counts(await client.get(path))
    assert "Unmatched" not in counts and "Check match" not in counts and "Review links 2" in counts


@pytest.mark.parametrize("status", [SourceStatus.NOT_FOUND, SourceStatus.UNAVAILABLE])
async def test_local_miss_needs_evidence_not_relinking_and_differs_from_unavailability(
    authenticated_client, sec_db, manager, monkeypatch, status
):
    from pullbox.services.metadata_discovery import MetadataSourceError

    sid = await seed(sec_db)
    read = AsyncMock(return_value=MetadataFetch(status=SourceStatus.NOT_FOUND))
    if status == SourceStatus.UNAVAILABLE:
        read.side_effect = MetadataSourceError(status)
    monkeypatch.setattr(ComicVineLocalSource, "issue", read)
    path = await post(authenticated_client, URL + "/whole", series_id=sid, groups="pages")
    await manager.dispatch_next()
    counts = result_counts(await authenticated_client.get(path))
    assert "Unmatched" not in counts and "Needs attention 1" in counts
    async with sec_db() as db:
        receipts = [
            json.loads(item.after_state) for item in await db.scalars(select(UtilityJobItem))
        ]
    assert {r["outcome"] for r in receipts if r["target"]} == {
        "needs_retrieval" if status == SourceStatus.NOT_FOUND else "unavailable"
    }
    assert "Check match" not in counts and "Suggestions 0" in counts
    if status == SourceStatus.UNAVAILABLE:
        assert "unavailable" in (await authenticated_client.get(path + "?result=attention")).text


@pytest.mark.parametrize("case", ["not_found", "parent", "number", "offline", "timeout", "auth"])
async def test_match_filters_use_the_actual_online_outcome(
    authenticated_client, sec_db, manager, monkeypatch, case
):
    from pullbox.services.metadata_discovery import MetadataSourceError

    form, adapter = await online_issue(sec_db, monkeypatch)
    if case == "offline":
        form.pop("online_source")
    elif case == "not_found":
        adapter.issue.return_value = MetadataFetch(status=SourceStatus.NOT_FOUND)
    elif case in ("parent", "number"):
        field = "series_external_id" if case == "parent" else "issue_number_text"
        adapter.issue.return_value = MetadataFetch(
            status=SourceStatus.OK,
            data=adapter.issue.return_value.data.model_copy(update={field: "999"}),
        )
    else:
        adapter.issue.side_effect = MetadataSourceError(
            SourceStatus.TIMEOUT if case == "timeout" else SourceStatus.AUTHENTICATION_FAILED
        )
    path = await post(authenticated_client, URL + "/selected", **form)
    await manager.dispatch_next()
    counts = result_counts(await authenticated_client.get(path))
    assert ("Unmatched 1" in counts) == (case == "not_found")
    assert ("Check match 1" in counts) == (case in ("parent", "number"))
    assert ("Deferred 1" in counts) == (case == "timeout")
    assert adapter.issue.await_count == int(case != "offline")


def recheck_item(page):
    match = re.search(r'name="source_item" value="([^"]+)"', page.text)
    assert match, "A completed match review needs a one-record recheck."
    return match[1]


def recheck_page(page):
    match = re.search(r'name="source_page" value="([^"]+)"', page.text)
    assert match, "A filtered page with several matches needs a bounded offline recheck."
    return match[1]


async def test_latest_recheck_per_original_record_across_filters(
    authenticated_client,
    sec_db,
    manager,
    catalog,  # noqa: F811
):
    client = authenticated_client
    sid = await seed(sec_db)
    async with sec_db.begin() as db:
        seventh = Issue(series_id=sid, issue_number=7)
        eighth = Issue(series_id=sid, issue_number=8)
        db.add_all([seventh, eighth])
    path = await post(client, URL + "/whole", series_id=sid, groups="pages")
    await manager.dispatch_next()
    origin = path + "?result=unmatched"
    original = await client.get(origin)
    assert "View recheck" not in original.text
    async with sec_db.begin() as db:
        db.add(IssueExternalIdentity(issue_id=eighth.id, external_id="108", **LINK))
    batch = await post(
        client, path + "/recheck?result=unmatched", source_page=recheck_page(original)
    )
    await manager.dispatch_next()
    after = await client.get(origin)
    assert after.text.count(f'href="{batch}"') == 2
    assert "At preview: No verified issue link" in after.text
    assert "Last recheck: Unmatched." in after.text
    assert "Last recheck: 1 suggestion." in after.text
    receipt = await apply(client, batch)
    await manager.dispatch_next()
    async with sec_db.begin() as db:
        (await db.get(Issue, seventh.id)).page_count = 32
    links = await client.get(path + "?result=links")
    single = await post(client, path + "/recheck?result=links", source_item=recheck_item(links))
    pending = await client.get(origin)
    assert single not in pending.text and pending.text.count(f'href="{batch}"') == 2
    await manager.dispatch_next()
    catalog.clear()
    for suffix in ("?result=unmatched", "?result=links", ""):
        result = await client.get(path + suffix)
        assert result_counts(result) == result_counts(original)
        assert receipt not in result.text
        assert f'href="{single}"' in result.text and f'href="{batch}"' in result.text
        assert "Last recheck: No eligible gaps." in result.text
        assert "Last recheck: 1 suggestion." in result.text
        assert "Last recheck: Unmatched." not in result.text
        assert result.text.index(single) < result.text.index(batch)
    assert not catalog
    assert "View recheck" not in (await client.get(path + "?result=suggestions")).text
    assert "View recheck" not in (await client.get(batch)).text
    async with sec_db.begin() as db:
        job = await db.get(UtilityJob, single.rsplit("/", 1)[1])
        config = json.loads(job.config)
        config["owner"] += 1
        job.config = json.dumps(config)
    private = await client.get(origin)
    assert single not in private.text and private.text.count(f'href="{batch}"') == 2
    assert "Last recheck: No eligible gaps." not in private.text
    assert not catalog


@pytest.mark.parametrize("result", ["unmatched", "links"])
async def test_page_recheck_keeps_the_filtered_page_through_apply_and_preview_again(
    authenticated_client,
    sec_db,
    manager,
    result,
    catalog,  # noqa: F811
):
    client = authenticated_client
    sid = await seed(sec_db)
    async with sec_db.begin() as db:
        extras = [Issue(series_id=sid, issue_number=i) for i in range(2, 29)]
        db.add_all(extras)
    path = await post(
        client, URL + "/whole", series_id=sid, groups="pages", catalog="comicvine_local"
    )
    await manager.dispatch_next()
    origin = f"{path}?result={result}&page=2"
    action = f"{path}/recheck?result={result}&page=2"
    original = await client.get(origin)
    proof = recheck_page(original)
    assert "Recheck 2 records on this page" in original.text
    assert 'name="source_page"' not in (await client.get(path)).text
    first = await client.get(f"{path}?result={result}")
    assert "Recheck 25 records on this page" in first.text
    async with sec_db.begin() as db:
        for number in (26, 27, 28):
            db.add(
                IssueExternalIdentity(
                    issue_id=extras[number - 2].id, external_id=str(100 + number), **LINK
                )
            )
    catalog.clear()
    child = await post(client, action, source_page=proof, groups="all", online_source="metron_api")
    await manager.dispatch_next()
    page = await client.get(child)
    assert "2 of 2 records processed" in page.text
    assert "Apply 2 missing values to these records" in page.text
    assert "Comic Vine Local only" in page.text and "Field groups: Catalog page count" in page.text
    assert "Online lookup:" not in page.text and f'action="{URL}/whole"' not in page.text
    assert f'href="{path}?result={result}&amp;page=2"' in page.text
    # Local lookups may finish in either order. Receipts must retain the reviewed order.
    assert sorted(catalog) == [("issue", "127"), ("issue", "128")]
    async with sec_db.begin() as db:
        results = await db.scalars(
            select(UtilityJobItem.after_state)
            .where(UtilityJobItem.job_id == child.rsplit("/", 1)[1])
            .order_by(UtilityJobItem.item_index)
        )
        assert [json.loads(row)["target"] for row in results] == [extras[-2].id, extras[-1].id]
        assert (await db.get(Issue, extras[-1].id)).page_count is None
        (await db.get(Issue, extras[-1].id)).page_count = 44
    receipt = await apply(client, child)
    await manager.dispatch_next()
    saved = await client.get(receipt)
    assert "Filled 1 missing value" in saved.text and "Changed since preview" in saved.text
    assert f'action="{action.replace("&", "&amp;")}"' in saved.text
    async with sec_db() as db:
        assert (await db.get(Issue, extras[-3].id)).page_count is None
        assert (await db.get(Issue, extras[-2].id)).page_count == 37
        assert (await db.get(Issue, extras[-1].id)).page_count == 44
    again = await post(client, action, source_page=recheck_page(saved))
    await manager.dispatch_next()
    repeat = await client.get(again)
    assert "2 of 2 records processed" in repeat.text and "0 suggested values" in repeat.text
    assert result_counts(await client.get(origin)) == result_counts(original)
    assert (await client.get(origin)).text.count(f'href="{again}"') == 2
    assert "View recheck" not in (await client.get(f"{path}?result={result}")).text
    assert ("issue", "126") not in catalog


async def test_page_recheck_keeps_each_library_parent_and_series_record(
    authenticated_client, sec_db, manager, publisher_library
):
    client = authenticated_client
    _, _, _, _, empty = publisher_library
    path = await post(client, URL + "/library", **LIBRARY_FORM)
    await manager.dispatch_next()
    proof = recheck_page(await client.get(path + "?result=unmatched"))
    async with sec_db.begin() as db:
        db.add(SeriesExternalIdentity(series_id=empty, external_id="44", **LINK))
    child = await post(client, path + "/recheck?result=unmatched", source_page=proof)
    await manager.dispatch_next()
    page = await client.get(child)
    assert "3 of 3 records processed" in page.text
    assert "Missing link" in page.text and "Outside" in page.text
    assert "Second (2024)" not in page.text and f'action="{URL}/library"' not in page.text
    assert "Apply 1 missing value to these records" in page.text
    assert "Unmatched 2" in result_counts(page)
    returned = await client.get(path + "?result=unmatched")
    assert returned.text.count("Last recheck: Unmatched.") == 2
    assert returned.text.count("Last recheck: 1 suggestion.") == 1
    assert returned.text.count(f'href="{child}"') == 3


async def test_page_recheck_from_selected_issues_is_offline_and_revalidates_ownership(
    authenticated_client, sec_db, manager, monkeypatch
):
    client = authenticated_client
    form, adapter = await online_issue(sec_db, monkeypatch)
    async with sec_db.begin() as db:
        (await db.scalar(select(Issue))).status = IssueStatus.OWNED
        issue = Issue(series_id=form["series_id"], issue_number=2, status=IssueStatus.OWNED)
        db.add(issue)
        await db.flush()
        db.add(
            IssueExternalIdentity(
                issue_id=issue.id,
                external_id="102",
                **{**LINK, "identity_namespace": MetadataSource.METRON_API.identity_namespace},
            )
        )
        form["issue_ids"].append(issue.id)
    adapter.issue.return_value = MetadataFetch(status=SourceStatus.NOT_FOUND)
    path = await post(client, URL + "/selected", **form, owned_only="true")
    await manager.dispatch_next()
    assert adapter.issue.await_count == 2
    proof = recheck_page(await client.get(path + "?result=unmatched"))
    async with sec_db.begin() as db:
        (await db.get(Issue, issue.id)).status = IssueStatus.WANTED
    child = await post(client, path + "/recheck?result=unmatched", source_page=proof)
    await manager.dispatch_next()
    page = await client.get(child)
    assert "no longer owned" in page.text and "2 of 2 records processed" in page.text
    assert "Online lookup:" not in page.text and "Local catalogs + cached API" in page.text
    assert adapter.issue.await_count == 2


async def test_page_recheck_binds_check_match_to_the_original_page_and_job(
    authenticated_client, sec_db, manager
):
    client = authenticated_client
    sid = await seed(sec_db, 4)
    path = await whole(client, sid)
    await manager.dispatch_next()
    other = await whole(client, sid)
    await manager.dispatch_next()
    check = await client.get(path + "?result=check_match")
    proof = recheck_page(check)
    assert "Recheck 3 records on this page" in check.text
    action = path + "/recheck?result=check_match"
    for url, form in [
        (action + "&page=2", {"source_page": proof}),
        (path + "/recheck?result=links", {"source_page": proof}),
        (other + "/recheck?result=check_match", {"source_page": proof}),
        (action, {"source_page": proof + "bad"}),
        (action, {"source_page": proof, "source_item": recheck_item(check)}),
    ]:
        denied = await client.post(url, data=form, headers=headers(client))
        assert denied.status_code == 409
    child = await post(client, action, source_page=proof)
    await manager.dispatch_next()
    followup = await client.get(child + "?result=check_match")
    assert "3 of 3 records processed" in followup.text
    assert "Recheck 3 records on this page" not in followup.text
    async with sec_db.begin() as db:
        assert len((await db.scalars(select(UtilityJob))).all()) == 3
        item = await db.get(UtilityJobItem, recheck_item(check))
        item.state = ItemState.FAILED
    denied = await client.post(action, data={"source_page": proof}, headers=headers(client))
    assert denied.status_code == 409


@pytest.mark.parametrize("result", ["links", "unmatched"])
async def test_record_recheck_after_link_on_second_page_stays_offline_and_narrow(
    authenticated_client,
    sec_db,
    manager,
    result,
    catalog,  # noqa: F811
):
    client = authenticated_client
    sid = await seed(sec_db)
    async with sec_db.begin() as db:
        first = await db.scalar(select(Issue))
        extras = [Issue(series_id=sid, issue_number=i) for i in range(2, 28)]
        db.add_all(extras)
        await db.flush()
        iid = extras[-1].id
    scope = {"series_id": sid, "groups": "pages", "catalog": "comicvine_local"}
    path = await post(client, URL + "/whole", **scope)
    await manager.dispatch_next()
    origin = f"{path}?result={result}&page=2"
    original = await client.get(origin)
    item = recheck_item(original)
    assert "Recheck #27" in original.text and "Recheck #26" not in original.text
    assert f'action="{path}/recheck?result={result}&amp;page=2"' in original.text
    assert f'action="{URL}/whole"' in original.text
    async with sec_db.begin() as db:
        db.add(IssueExternalIdentity(issue_id=iid, external_id="127", **LINK))
    catalog.clear()
    action = f"{path}/recheck?result={result}&page=2"
    child = await post(
        client,
        action,
        source_item=item,
        issue_ids=[first.id],
        groups="all",
        online_source="metron_api",
    )
    await manager.dispatch_next()
    assert catalog == [("issue", "127")]
    page = await client.get(child)
    assert "1 of 1 records processed" in page.text and "1 suggested value" in page.text
    assert "Apply 1 missing value to this issue" in page.text
    assert "Comic Vine Local only" in page.text and "Field groups: Catalog page count" in page.text
    assert "Online lookup:" not in page.text and "Back to results" in page.text
    assert f'href="{path}?result={result}&amp;page=2"' in page.text
    assert f'action="{URL}/whole"' not in page.text
    assert recheck_item(page) == item
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).page_count is None
    receipt = await apply(client, child)
    await manager.dispatch_next()
    assert catalog == [("issue", "127")] * 2
    saved = await client.get(receipt)
    assert "Filled 1 missing value" in saved.text and recheck_item(saved) == item
    assert f'action="{URL}/whole"' not in saved.text
    async with sec_db() as db:
        assert (await db.get(Issue, iid)).page_count == 37
        assert (await db.get(Issue, first.id)).page_count is None
    again = await post(client, action, source_item=item)
    await manager.dispatch_next()
    assert "No eligible gaps" in (await client.get(again)).text
    assert result_counts(await client.get(origin)) == result_counts(original)


@pytest.mark.parametrize("by", ["library", "publisher"])
async def test_record_recheck_series_never_includes_issues_or_other_series(
    authenticated_client,
    sec_db,
    manager,
    publisher_library,
    by,
    catalog,  # noqa: F811
):
    client = authenticated_client
    pid, other, first, _, empty = publisher_library
    data = LIBRARY_FORM if by == "library" else {"publisher_id": pid}
    path = await post(client, URL + "/" + by, **data)
    await manager.dispatch_next()
    links = await client.get(path + "?result=links")
    item = recheck_item(links)
    async with sec_db.begin() as db:
        db.add(SeriesExternalIdentity(series_id=empty, external_id="44", **LINK))
        db.add(Issue(series_id=empty, issue_number=1))
    catalog.clear()
    child = await post(client, path + "/recheck?result=links", source_item=item)
    await manager.dispatch_next()
    page = await client.get(child)
    assert "Missing link" in page.text and "1 of 1 records processed" in page.text
    assert "Apply 1 missing value to this series record" in page.text
    assert f'action="{URL}/{by}"' not in page.text
    assert catalog == [("series", "44")]
    if by == "publisher":
        async with sec_db.begin() as db:
            (await db.get(Series, empty)).publisher_id = other
    receipt = await apply(client, child)
    await manager.dispatch_next()
    saved = await client.get(receipt)
    assert ("no longer belongs" in saved.text) == (by == "publisher")
    async with sec_db() as db:
        assert (await db.get(Series, first)).description is None
        expected = "Catalog overview" if by == "library" else None
        assert (await db.get(Series, empty)).description == expected


async def test_record_recheck_no_live_api_or_ownership_expansion(
    authenticated_client, sec_db, manager, monkeypatch
):
    client = authenticated_client
    form, adapter = await online_issue(sec_db, monkeypatch)
    async with sec_db.begin() as db:
        (await db.scalar(select(Issue))).status = IssueStatus.OWNED
    adapter.issue.return_value = MetadataFetch(status=SourceStatus.NOT_FOUND)
    path = await post(client, URL + "/selected", **form, owned_only="true")
    await manager.dispatch_next()
    item = recheck_item(await client.get(path + "?result=unmatched"))
    child = await post(client, path + "/recheck?result=unmatched", source_item=item)
    await manager.dispatch_next()
    response = await client.get(child)
    assert "Online lookup:" not in response.text and "Local catalogs + cached API" in response.text
    assert "0 suggested values" in response.text
    async with sec_db.begin() as db:
        (await db.scalar(select(Issue))).status = IssueStatus.WANTED
    child = await post(client, path + "/recheck?result=unmatched", source_item=item)
    await manager.dispatch_next()
    assert "no longer owned" in (await client.get(child)).text
    adapter.issue.assert_awaited_once()


async def test_record_recheck_refuses_unrelated_or_ineligible_receipts(
    authenticated_client, sec_db, manager
):
    client = authenticated_client
    sid = await seed(sec_db, 2)
    path = await whole(client, sid)
    await manager.dispatch_next()
    good = recheck_item(await client.get(path + "?result=check_match"))
    async with sec_db() as db:
        suggestion = await db.scalar(
            select(UtilityJobItem.id).where(UtilityJobItem.item_index == 0)
        )
    other = await whole(client, sid)
    await manager.dispatch_next()
    applied = await apply(client, path)
    await manager.dispatch_next()
    action = path + "/recheck?result=check_match"
    assert (await client.post(action, data={"source_item": good})).status_code == 403
    for url, item in [
        (action, suggestion),
        (action, "missing"),
        (action, ""),
        (path + "/recheck?result=unmatched", good),
        (other + "/recheck?result=check_match", good),
        (applied + "/recheck?result=check_match", good),
    ]:
        denied = await client.post(url, data={"source_item": item}, headers=headers(client))
        assert denied.status_code == 409
    async with sec_db.begin() as db:
        (await db.get(UtilityJob, path.rsplit("/", 1)[1])).state = JobState.CANCELLED
    assert "Recheck #2" not in (await client.get(path + "?result=check_match")).text
    assert (
        await client.post(action, data={"source_item": good}, headers=headers(client))
    ).status_code == 409
    async with sec_db() as db:
        assert len((await db.scalars(select(UtilityJob))).all()) == 3


async def test_result_filters_page_before_display_but_never_narrow_apply(
    authenticated_client,
    sec_db,
    manager,
    catalog,  # noqa: F811
):
    client = authenticated_client
    sid = await seed(sec_db, 31)
    path = await post(client, URL + "/whole", series_id=sid, groups="pages")
    await manager.dispatch_next()
    calls = catalog.copy()
    first = await client.get(path + "?result=suggestions")
    counts = result_counts(first)
    assert "All records 31" in counts and "Suggestions 26" in counts
    assert "Needs attention 4" in counts and "No changes 1" in counts
    assert "Skipped records and catalog notices (5 on this page)" in (await client.get(path)).text
    assert ">#30</a></th>" in first.text and "#31</" not in first.text
    assert "No eligible gaps" not in first.text
    assert f'data-page-url="{path}?result=suggestions&amp;page=2"' in first.text
    last = await client.get(
        path + "?result=suggestions&page=2", headers={"HX-Target": "enrichment-job"}
    )
    assert result_counts(last) == counts
    assert ">#31</a></th>" in last.text and "#30</" not in last.text
    assert "Apply will recheck 26 of 31 records across all pages" in last.text
    assert f'href="{path}?result=attention"' in last.text
    attention = await client.get(path + "?result=attention")
    assert "Review the provider issue number." in attention.text
    async with sec_db() as db:
        stale = await db.scalar(select(Issue.id).where(Issue.issue_number == 2))
    assert f'href="/issues/{stale}"' in attention.text
    assert "No eligible gaps" not in attention.text and 'name="preview_token"' not in attention.text
    assert "Review all suggestions" in attention.text
    unchanged = await client.get(path + "?result=unchanged")
    assert "No eligible gaps." in unchanged.text and "Review the provider" not in unchanged.text
    assert (await client.get(path + "?result=not-a-filter")).status_code == 422
    assert catalog == calls
    async with sec_db.begin() as db:
        (await db.scalar(select(Issue).where(Issue.issue_number == 1))).page_count = 123
    proof = re.search(r'name="preview_token" value="([^"]+)"', last.text)
    assert proof
    applied = await post(client, path + "/apply", preview_token=proof[1])
    await manager.dispatch_next()
    skipped = await client.get(applied + "?result=attention")
    saved_counts = result_counts(skipped)
    assert "All records 26" in saved_counts and "Updated 25" in saved_counts
    assert "Needs attention 1" in saved_counts and "Suggestions" not in saved_counts
    assert "Changed since preview" in skipped.text and "Saved metadata" not in skipped.text
    assert "Open issue #1 (opens in a new tab)" in skipped.text
    async with sec_db() as db:
        pages = list(await db.scalars(select(Issue.page_count).order_by(Issue.issue_number)))
        assert pages[0] == 123 and pages[6:] == [37] * 25


async def test_result_record_links_use_saved_parents_and_skip_moved_or_deleted_records(
    authenticated_client,
    sec_db,
    publisher_library,
    manager,
    catalog,  # noqa: F811
):
    client = authenticated_client
    _, _, first, second, empty = publisher_library
    path = await post(client, URL + "/library", **LIBRARY_FORM)
    await manager.dispatch_next()
    async with sec_db() as db:
        one = await db.scalar(select(Issue.id).where(Issue.series_id == first))
        two = await db.scalar(select(Issue.id).where(Issue.series_id == second))
    applied = await apply(client, path)
    await manager.dispatch_next()
    catalog.clear()
    for url in (path + "?result=suggestions", applied + "?result=updated"):
        page = await client.get(url)
        for sid, iid, title in ((first, one, "Gap Finder (2010)"), (second, two, "Second (2024)")):
            assert re.search(
                rf'href="/issues/{iid}"[^>]*>{re.escape(title)} &middot; #1</a>', page.text
            )
            assert re.search(
                rf'href="/series/{sid}"[^>]*>{re.escape(title)} &middot; Series</a>', page.text
            )
    async with sec_db.begin() as db:
        (await db.get(Issue, one)).series_id = empty
        await db.delete(await db.get(Issue, two))
    saved = await client.get(applied + "?result=updated")
    assert f'href="/issues/{one}"' not in saved.text and f'href="/issues/{two}"' not in saved.text
    assert (
        "Gap Finder (2010) &middot; #1" in saved.text and "Second (2024) &middot; #1" in saved.text
    )
    assert f'href="/series/{first}"' in saved.text and "Updated 4" in result_counts(saved)
    assert not catalog


async def test_result_filters_keep_series_and_distinguish_record_counts_from_fields(
    authenticated_client, publisher_library, manager
):
    _, _, _, _, empty = publisher_library
    client = authenticated_client
    path = await post(client, URL + "/library", **LIBRARY_FORM)
    await manager.dispatch_next()
    links = await client.get(path + "?result=links")
    counts = result_counts(links)
    assert "All records 7" in counts and "Suggestions 4" in counts and "Review links 2" in counts
    assert "6 suggested values across the library" in links.text
    assert f'href="/series/{empty}#link-provider=comicvine_local"' in links.text
    assert "Missing link" in links.text and "Catalog overview" not in links.text
    assert 'name="preview_token"' not in links.text
    suggested = await client.get(path + "?result=suggestions")
    assert "Gap Finder (2010)" in suggested.text and "Second (2024)" in suggested.text
    assert "Missing link" not in suggested.text and "Apply 6 missing values" in suggested.text
    no_matches = await client.get(path + "?result=unchanged")
    assert "No records match this filter." in no_matches.text
    assert "Apply 6 missing values" not in no_matches.text


async def test_result_filters_include_saved_suggestions_with_link_options_and_failed_items(
    authenticated_client, sec_db, manager
):
    client = authenticated_client
    sid = await seed(sec_db, 2)
    path = await post(client, URL + "/whole", series_id=sid, groups="pages")
    await manager.dispatch_next()
    async with sec_db.begin() as db:
        first, failed = (
            await db.scalars(select(UtilityJobItem).order_by(UtilityJobItem.item_index))
        ).all()
        receipt = json.loads(first.after_state)
        receipt["link_options"] = [
            {"source": "gcd_local", "label": "GCD Local", "issue_id": receipt["target"]}
        ]
        first.after_state = json.dumps(receipt)
        failed.state, failed.after_state = ItemState.FAILED, None
        job = await db.get(UtilityJob, first.job_id)
        job.skipped_items, job.failed_items = 0, 1
    links = await client.get(path + "?result=links")
    counts = result_counts(links)
    assert "All records 2" in counts and "Suggestions 1" in counts
    assert "Review links 1" in counts and "Failed 1" in counts
    assert "A record can appear in more than one filter." in links.text
    assert "Review GCD Local" in links.text and "Metadata preview" not in links.text
    assert "Catalog page count" in (await client.get(path + "?result=suggestions")).text
    failures = await client.get(path + "?result=failed")
    assert (
        "Could not finish this record" in failures.text and "Review GCD Local" not in failures.text
    )


async def test_result_filters_cancelled_before_dispatch_are_not_successes(
    authenticated_client, sec_db, manager
):
    client = authenticated_client
    sid = await seed(sec_db)
    path = await whole(client, sid)
    assert "Result filters" not in (await client.get(path)).text
    await post(client, path + "/cancel")
    stopped = await client.get(path + "?result=unfinished")
    assert "Not processed 2" in result_counts(stopped)
    assert "Not processed." in stopped.text and 'name="preview_token"' not in stopped.text


async def test_entire_library_estimate_counts_unassigned_and_empty_series_without_catalogs(
    authenticated_client,
    sec_db,
    publisher_library,
    catalog,  # noqa: F811
):
    _, _, first, _, _ = publisher_library
    async with sec_db.begin() as db:
        (await db.get(Series, first)).publisher_id = None
    client = authenticated_client
    for filters, total, linked, issues in [
        ({}, 7, 2, 3),
        ({"groups": "pages"}, 3, 2, 3),
        ({"owned_only": True}, 1, 1, 1),
        ({"catalog": "gcd_local"}, 7, 0, 3),
    ]:
        result = await client.get(URL, params={"by": "library", **filters})
        assert result.status_code == 200
        assert "Preview library" in result.text and "Preview publisher" not in result.text
        assert 'name="scope" value="library"' in result.text
        rendered = " ".join(re.sub(r"<[^>]*>", "", result.text).split())
        assert "4 series" in rendered
        assert f"Records to check: {total}" in rendered
        assert f"Linked issues: {linked} of {issues}" in rendered
    assert not catalog
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob)) is None


async def test_entire_library_preview_keeps_parents_and_only_applies_reviewed_proposals(
    authenticated_client, sec_db, publisher_library, manager
):
    _, _, first, second, empty = publisher_library
    async with sec_db.begin() as db:
        (await db.get(Series, first)).publisher_id = None
    client = authenticated_client
    path = await post(client, URL + "/library", **LIBRARY_FORM)
    async with sec_db.begin() as db:
        db.add(Series(title="Late addition", sort_title="Late addition"))
    await manager.dispatch_next()
    preview = await client.get(path)
    assert "7 of 7 records processed" in preview.text
    assert "Apply will recheck 4 of 7 records" in preview.text
    assert "Late addition" not in preview.text
    assert "Gap Finder (2010)" in preview.text and "Second (2024)" in preview.text
    assert f'href="/series/{empty}#link-provider=comicvine_local"' in preview.text
    async with sec_db.begin() as db:
        assert await db.scalar(select(Issue).where(Issue.page_count.is_not(None))) is None
        (await db.scalar(select(Issue).where(Issue.series_id == second))).page_count = 100
    applied = await apply(client, path)
    await manager.dispatch_next()
    saved = await client.get(applied)
    assert "Changed since preview" in saved.text and "4 of 4 records processed" in saved.text
    assert f'action="{URL}/library"' in saved.text
    assert 'name="scope" value="library"' in saved.text
    assert 'name="publisher_id"' not in saved.text and 'name="series_id"' not in saved.text
    async with sec_db() as db:
        assert await db.scalar(select(Issue.page_count).where(Issue.series_id == first)) == 37
        other = await db.scalar(select(Issue).where(Issue.series_id == second))
        assert other.page_count == 100 and other.title is None
        assert (await db.get(Series, first)).description == "Catalog overview"
        assert (await db.get(Series, second)).description == "Catalog overview"
        assert (await db.get(Series, empty)).description is None


async def test_entire_library_requires_explicit_scope_and_eligible_records(
    authenticated_client, sec_db, manager
):
    client = authenticated_client
    assert "Preview library" not in (await client.get(URL + "?by=library")).text
    path = URL + "/library"
    empty = await client.post(path, data=LIBRARY_FORM, headers=headers(client))
    assert empty.status_code == 409
    sid = await seed(sec_db)
    for stale in ({"q": "Gap"}, {"series_id": sid}, {"publisher_id": 5}):
        assert (await client.get(URL, params={"by": "library", **stale})).status_code == 422
    assert (await client.post(path, data=LIBRARY_FORM)).status_code == 403
    for invalid in (
        {},
        {"scope": "publisher"},
        {"scope": ["library", "library"]},
        {"publisher_id": 5},
        {"series_id": sid},
        {"issue_ids": [1]},
        {"groups": "bad"},
        {"catalog": "online"},
        {"owned_only": ["true", "false"]},
    ):
        data = {**LIBRARY_FORM, **invalid} if invalid else {}
        response = await client.post(
            path, data=data, headers=headers(client), follow_redirects=False
        )
        assert response.status_code == 422
    for endpoint in ("publisher", "whole", "selected"):
        response = await client.post(
            URL + "/" + endpoint, data=LIBRARY_FORM, headers=headers(client)
        )
        assert response.status_code == 422
    unavailable = await client.post(
        path, data={**LIBRARY_FORM, "owned_only": "true"}, headers=headers(client)
    )
    assert unavailable.status_code == 409
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob)) is None


@pytest.mark.parametrize("stop", ["pause", "cancel"])
async def test_entire_library_apply_stops_between_series_and_resumes_only_when_paused(
    authenticated_client, sec_db, publisher_library, manager, monkeypatch, stop
):
    _, _, first, second, _ = publisher_library
    client = authenticated_client
    path = await post(
        client,
        URL + "/library",
        **{**LIBRARY_FORM, "groups": "pages", "catalog": "comicvine_local"},
    )
    await manager.dispatch_next()
    preview = await client.get(path)
    assert "3 of 3 records processed" in preview.text
    assert "Apply 2 missing values across the library" in preview.text
    applied = await apply(client, path)
    original = ComicVineLocalSource.issue
    seen = []

    async def intercept(self, identifier, **kwargs):
        seen.append(identifier)
        if len(seen) == 1:
            await post(client, applied + "/" + stop)
        return await original(self, identifier, **kwargs)

    monkeypatch.setattr(ComicVineLocalSource, "issue", intercept)
    await manager.dispatch_next()
    assert seen == ["101"]
    if stop == "pause":
        await post(client, applied + "/resume")
        await manager.dispatch_next()
        assert seen == ["101", "201"]
    else:
        assert "Cancelled" in (await client.get(applied)).text
    async with sec_db() as db:
        assert await db.scalar(select(Issue.page_count).where(Issue.series_id == first)) == 37
        remaining = await db.scalar(select(Issue).where(Issue.series_id == second))
        assert remaining.page_count == (45 if stop == "pause" else None)
        assert remaining.title is None and (await db.get(Series, first)).description is None


async def test_publisher_search_counts_series_once_including_empty_series(
    authenticated_client,
    sec_db,
    publisher_library,
    catalog,  # noqa: F811
):
    pid, _, *_ = publisher_library
    for options, total, issues in [
        ({}, 5, 2),
        ({"groups": "pages"}, 2, 2),
        ({"owned_only": True}, 1, 1),
    ]:
        response = await authenticated_client.get(
            URL, params={"by": "publisher", "q": "twin", **options}
        )
        assert response.status_code == 200
        assert "Preview publisher" in response.text and "Preview whole series" not in response.text
        assert f'name="publisher_id" value="{pid}"' in response.text
        rendered = " ".join(re.sub(r"<[^>]*>", "", response.text).split())
        assert f"Records to check: {total}" in rendered
        assert f"Linked issues: {issues} of {issues}" in rendered
    assert not catalog
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob)) is None


async def test_publisher_preview_and_apply_keep_each_parent_and_series_link(
    authenticated_client,
    sec_db,
    publisher_library,
    manager,
    catalog,  # noqa: F811
):
    pid, _, first, second, empty = publisher_library
    client = authenticated_client
    path = await post(client, URL + "/publisher", publisher_id=pid)
    await manager.dispatch_next()
    result = await client.get(path)
    assert "5 of 5 records processed" in result.text
    assert "Gap Finder (2010)" in result.text and "Second (2024)" in result.text
    assert "Outside" not in result.text
    assert f'href="/series/{empty}#link-provider=comicvine_local"' in result.text
    assert "Apply will recheck 4 of 5 records" in result.text
    assert sorted(catalog) == [
        ("issue", "101"),
        ("issue", "201"),
        ("series", "42"),
        ("series", "43"),
    ]
    async with sec_db() as db:
        assert await db.scalar(select(Issue).where(Issue.page_count.is_not(None))) is None
    applied = await apply(client, path)
    await manager.dispatch_next()
    saved = await client.get(applied)
    assert f'action="{URL}/publisher"' in saved.text
    assert f'name="publisher_id" value="{pid}"' in saved.text
    assert "4 of 4 records processed" in saved.text
    async with sec_db() as db:
        rows = dict((await db.execute(select(Issue.series_id, Issue.page_count))).tuples().all())
        assert rows.pop(first) == 37 and rows.pop(second) == 45
        assert list(rows.values()) == [None]
        assert (await db.get(Series, first)).description == "Catalog overview"
        assert (await db.get(Series, second)).description == "Catalog overview"
        assert (await db.get(Series, empty)).description is None


@pytest.mark.parametrize("when", ["before_preview", "during_apply"])
async def test_publisher_moved_to_same_name_is_out_of_scope(
    authenticated_client, sec_db, publisher_library, manager, monkeypatch, when
):
    pid, other, first, second, _ = publisher_library
    client = authenticated_client
    path = await post(client, URL + "/publisher", publisher_id=pid, groups="pages")

    async def move():
        async with sec_db.begin() as db:
            (await db.get(Series, first)).publisher_id = other
            late = Series(title="Late entry", sort_title="Late entry", publisher_id=pid)
            db.add(late)
            await db.flush()
            db.add(Issue(series_id=late.id, issue_number=1))

    if when == "before_preview":
        await move()
    await manager.dispatch_next()
    preview = await client.get(path)
    assert "2 of 2 records processed" in preview.text
    if when == "before_preview":
        assert "no longer belongs" in preview.text
    applied = await apply(client, path)
    original = ComicVineLocalSource.issue

    async def intercept(self, identifier, **kwargs):
        if identifier == "101":
            await move()
        return await original(self, identifier, **kwargs)

    if when == "during_apply":
        monkeypatch.setattr(ComicVineLocalSource, "issue", intercept)
    await manager.dispatch_next()
    result = await client.get(applied)
    assert "Filled 1 missing value" in result.text
    async with sec_db() as db:
        assert await db.scalar(select(Issue.page_count).where(Issue.series_id == first)) is None
        assert await db.scalar(select(Issue.page_count).where(Issue.series_id == second)) == 45


async def test_publisher_pause_and_resume_apply_across_review_pages(
    authenticated_client, sec_db, publisher_library, manager, monkeypatch
):
    pid, _, first, second, _ = publisher_library
    client = authenticated_client
    async with sec_db.begin() as db:
        db.add_all(Issue(series_id=first, issue_number=i) for i in range(2, 26))
    path = await post(client, URL + "/publisher", publisher_id=pid, groups="pages")
    await manager.dispatch_next()
    page = await client.get(path + "?page=2")
    assert "Second (2024)" in page.text
    assert "Apply will recheck 2 of 26 records across all pages" in page.text
    applied = await apply(client, path)
    seen = []
    original = ComicVineLocalSource.issue

    async def intercept(self, identifier, **kwargs):
        seen.append(identifier)
        if len(seen) == 1:
            await post(client, applied + "/pause")
        return await original(self, identifier, **kwargs)

    monkeypatch.setattr(ComicVineLocalSource, "issue", intercept)
    await manager.dispatch_next()
    assert seen == ["101"]
    assert "Resume" in (await client.get(applied)).text
    await post(client, applied + "/resume")
    await manager.dispatch_next()
    assert seen == ["101", "201"]
    async with sec_db() as db:
        assert await db.scalar(select(Issue.page_count).where(Issue.series_id == second)) == 45


async def test_publisher_owned_only_keeps_filters_and_rejects_empty_runs(
    authenticated_client,
    sec_db,
    publisher_library,
    manager,
    catalog,  # noqa: F811
):
    pid, other, *_ = publisher_library
    client = authenticated_client
    for invalid in (other, 999999):
        response = await client.post(
            URL + "/publisher",
            data={"publisher_id": invalid, "owned_only": "true"},
            headers=headers(client),
            follow_redirects=False,
        )
        assert response.status_code in (404, 409)
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob)) is None
    path = await post(
        client,
        URL + "/publisher",
        publisher_id=pid,
        owned_only="true",
        groups="pages",
        catalog="gcd_local",
    )
    await manager.dispatch_next()
    page = await client.get(path)
    assert "1 of 1 records processed" in page.text and "0 suggested values" in page.text
    assert 'name="catalog" value="gcd_local"' in page.text
    assert 'name="groups" value="pages"' in page.text
    assert 'name="owned_only" value="true"' in page.text and not catalog


async def test_whole_offer_is_separate_from_page_apply(authenticated_client, sec_db):
    sid = await seed(sec_db, 26)
    response = await authenticated_client.get(URL, params={"q": "Gap"})
    assert "Preview whole series" in response.text
    assert (
        await authenticated_client.post(URL + "/whole", data={"series_id": sid})
    ).status_code == 403
    async with sec_db() as session:
        assert await session.scalar(select(UtilityJob)) is None


async def test_selected_issues_picker_is_local_paged_and_searchable(
    authenticated_client,
    sec_db,
    catalog,  # noqa: F811
):
    sid = await seed(sec_db, 26)
    async with sec_db.begin() as db:
        last = await db.scalar(select(Issue).where(Issue.issue_number == 26))
        last.title = "One of a kind"
        last.status = IssueStatus.OWNED
    client = authenticated_client
    path = f"{URL}/issues?series_id={sid}"
    first = await client.get(path)
    assert first.status_code == 200
    assert "Already set" in first.text and "One of a kind" not in first.text
    for query in ("page=2", "term=%2326", "term=of+a+kind", "owned_only=true"):
        response = await client.get(f"{path}&{query}")
        assert "One of a kind" in response.text and "Already set" not in response.text
    exact = await client.get(f"{path}&term=%231")
    assert "Already set" in exact.text and "#10" not in exact.text
    not_an_issue_number = await client.get(f"{path}&term=%231e1")
    assert "No matching issues" in not_an_issue_number.text
    assert not catalog
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob)) is None


async def test_selected_issues_only_recheck_proposals_but_preview_again_keeps_original_scope(
    authenticated_client,
    sec_db,
    manager,
    catalog,  # noqa: F811
):
    sid = await seed(sec_db, 26)
    async with sec_db() as db:
        ids = list(await db.scalars(select(Issue.id).order_by(Issue.issue_number)))
    client = authenticated_client
    chosen = [ids[-1], ids[1], ids[0]]
    path = await post(client, URL + "/selected", series_id=sid, issue_ids=chosen, groups="pages")
    await manager.dispatch_next()
    page = await client.get(path)
    assert "3 of 3 records processed" in page.text
    assert "Apply will recheck 2 of 3 records" in page.text
    assert sorted(catalog) == [("issue", "101"), ("issue", "126")]
    applied = await apply(client, path)
    await manager.dispatch_next()
    result = await client.get(applied)
    assert "Filled 2 missing values" in result.text
    assert 'name="groups" value="pages"' in result.text
    for response in (page, result):
        assert f'action="{URL}/selected"' in response.text
        assert re.findall(r'name="issue_ids" value="(\d+)"', response.text) == [
            str(pk) for pk in reversed(chosen)
        ]
    async with sec_db() as db:
        changed = set(await db.scalars(select(Issue.id).where(Issue.page_count == 37)))
        assert changed == {ids[0], ids[-1]}
        assert (await db.get(Series, sid)).description is None


async def test_selected_issues_single_owned_issue_keeps_catalog_and_skips_lost_ownership(
    authenticated_client,
    sec_db,
    manager,
    catalog,  # noqa: F811
):
    sid = await seed(sec_db)
    async with sec_db.begin() as db:
        issue = await db.scalar(select(Issue))
        issue.status = IssueStatus.OWNED
    client = authenticated_client
    path = await post(
        client,
        URL + "/selected",
        series_id=sid,
        issue_ids=[issue.id],
        owned_only="true",
        catalog="comicvine_local",
        groups="pages",
    )
    await manager.dispatch_next()
    applied = await apply(client, path)
    async with sec_db.begin() as db:
        (await db.get(Issue, issue.id)).status = IssueStatus.WANTED
    await manager.dispatch_next()
    result = await client.get(applied)
    assert "no longer owned" in result.text
    assert 'name="catalog" value="comicvine_local"' in result.text
    assert 'name="owned_only" value="true"' in result.text
    assert catalog == [("issue", "101")]
    async with sec_db() as db:
        assert (await db.get(Issue, issue.id)).page_count is None


async def test_selected_issues_reject_invalid_or_changed_scope_without_queueing(
    authenticated_client, sec_db, manager
):
    sid = await seed(sec_db, 2)
    async with sec_db.begin() as db:
        first, second = list(await db.scalars(select(Issue).order_by(Issue.issue_number)))
        first.status = IssueStatus.OWNED
        other = Series(title="Another series", sort_title="Another series")
        db.add(other)
        await db.flush()
        foreign = Issue(series_id=other.id, issue_number=1)
        db.add(foreign)
    client = authenticated_client
    for ids, owned in (
        ([], False),
        ([0], False),
        ([first.id, first.id], False),
        ([first.id, foreign.id], False),
        ([first.id, second.id], True),
        ([first.id, 2**64], False),
        (list(range(1, 102)), False),
    ):
        response = await client.post(
            URL + "/selected",
            data={"series_id": sid, "issue_ids": ids, "owned_only": str(owned).lower()},
            headers=headers(client),
            follow_redirects=False,
        )
        assert response.status_code in (409, 422)
    stale = await client.post(
        URL + "/selected",
        data={"series_id": sid, "issue_ids": [foreign.id]},
        headers={**headers(client), "HX-Request": "true"},
    )
    assert "No run was started." in stale.text and "HX-Redirect" not in stale.headers
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob)) is None


async def test_field_groups_survive_review_apply_and_preview_again(
    authenticated_client,
    sec_db,
    manager,
    catalog,  # noqa: F811
):
    sid = await seed(sec_db, 7)
    client = authenticated_client
    path = await post(client, URL + "/whole", series_id=sid, groups="pages")
    await manager.dispatch_next()
    page = await client.get(path)
    assert "7 of 7 records processed" in page.text
    assert "Apply will recheck 2 of 7 records" in page.text
    assert 'name="groups" value="pages"' in page.text
    assert "Catalog summary" not in page.text and "Catalog overview" not in page.text
    assert ("series", "42") not in catalog
    applied = await apply(client, path)
    await manager.dispatch_next()
    result = await client.get(applied)
    assert "Filled 2 missing values" in result.text
    assert 'name="groups" value="pages"' in result.text
    async with sec_db() as db:
        assert (await db.get(Series, sid)).description is None
        issues = list(await db.scalars(select(Issue).order_by(Issue.issue_number)))
        assert issues[0].page_count == issues[-1].page_count == 37
        assert all(issue.description is None for issue in issues)
        assert issues[-1].title is None


@pytest.mark.parametrize("groups", ["bad", "", "pages,pages", ["pages", "all"]])
async def test_field_groups_invalid_job_is_rejected(authenticated_client, sec_db, manager, groups):
    sid = await seed(sec_db)
    client = authenticated_client
    response = await client.post(
        URL + "/whole",
        data={"series_id": sid, "groups": groups},
        headers=headers(client),
        follow_redirects=False,
    )
    assert response.status_code == 422
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob)) is None


async def test_catalog_filter_never_widens_for_whole_series(
    authenticated_client,
    sec_db,
    catalog,  # noqa: F811
    manager,
):
    sid = await seed(sec_db, 26)
    path = await post(authenticated_client, URL + "/whole", series_id=sid, catalog="gcd_local")
    await manager.dispatch_next()
    page = await authenticated_client.get(path)
    assert "27 of 27 records processed" in page.text
    assert 'name="catalog" value="gcd_local"' in page.text
    assert "0 suggested values" in page.text
    assert 'name="preview_token"' not in page.text and not catalog


@pytest.mark.parametrize(
    "choice", ["gcd_api_v2", "", ["comicvine_local", "all"], "comicvine_local"]
)
async def test_catalog_filter_invalid_job_cannot_run(authenticated_client, sec_db, manager, choice):
    sid = await seed(sec_db)
    client = authenticated_client
    response = await client.post(
        URL + "/whole",
        data={"series_id": sid, "catalog": choice, "groups": "ratings"},
        headers=headers(client),
        follow_redirects=False,
    )
    assert response.status_code == 422
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob)) is None


async def test_owned_only_empty_run_does_not_queue_anything(authenticated_client, sec_db, manager):
    sid = await seed(sec_db)
    client = authenticated_client
    response = await client.post(
        URL + "/whole",
        data={"series_id": sid, "owned_only": "true"},
        headers=headers(client),
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"{URL}?series_id={sid}&owned_only=true"
    async with sec_db() as db:
        assert await db.scalar(select(UtilityJob)) is None


async def test_owned_only_job_keeps_fixed_targets_and_skips_lost_ownership(
    authenticated_client,
    sec_db,
    manager,
    catalog,  # noqa: F811
):
    sid = await seed(sec_db, 8)
    client = authenticated_client
    async with sec_db.begin() as db:
        issues = list(await db.scalars(select(Issue).order_by(Issue.issue_number)))
        issues[0].status = issues[6].status = IssueStatus.OWNED
    path = await post(client, URL + "/whole", series_id=sid, owned_only="true")
    async with sec_db.begin() as db:
        (await db.get(Issue, issues[7].id)).status = IssueStatus.OWNED
    await manager.dispatch_next()
    response = await client.get(path)
    assert "2 of 2 records processed" in response.text
    assert 'name="owned_only" value="true"' in response.text
    assert "Owned issues only" in response.text
    assert sorted(catalog) == [("issue", "101"), ("issue", "107")]
    catalog.clear()
    applied = await apply(client, path)
    async with sec_db.begin() as db:
        (await db.get(Issue, issues[0].id)).status = IssueStatus.WANTED
    await manager.dispatch_next()
    result = await client.get(applied)
    assert "Filled 3 missing values" in result.text and "no longer owned" in result.text
    assert catalog == [("issue", "107")]
    async with sec_db() as db:
        assert (await db.get(Series, sid)).description is None
        changed = list(await db.scalars(select(Issue.id).where(Issue.description.is_not(None))))
        assert changed == [issues[6].id]


async def test_whole_preview_keeps_link_review_separate_from_apply(
    authenticated_client, sec_db, manager
):
    sid = await seed(sec_db)
    async with sec_db.begin() as db:
        missing = Issue(series_id=sid, issue_number=2)
        db.add(missing)
    client = authenticated_client
    path = await whole(client, sid)
    await manager.dispatch_next()
    preview = await client.get(path)
    assert f'href="/issues/{missing.id}#link-provider=comicvine_local"' in preview.text
    assert "Review provider links" in preview.text
    applied = await apply(client, path)
    await manager.dispatch_next()
    result = await client.get(applied)
    assert "Review provider links" not in result.text
    async with sec_db() as db:
        assert (await db.get(UtilityJob, applied.split("/")[-1])).total_items == 2
        assert (await db.get(Issue, missing.id)).page_count is None


async def test_whole_preview_then_apply_skips_only_changed_records(
    authenticated_client, sec_db, manager
):
    client = authenticated_client
    sid = await seed(sec_db, 26)
    path = await whole(client, sid)
    assert "Queued" in (await client.get(path)).text
    await manager.dispatch_next()
    preview = await client.get(path)
    assert "Catalog title 126" in (await client.get(path + "?page=2")).text
    assert "Apply" in preview.text
    async with sec_db.begin() as session:
        assert (await session.get(Series, sid)).description is None
        first = await session.scalar(select(Issue).where(Issue.issue_number == 1))
        assert first.page_count is None
        first.description = "Manual change"
    proof = re.search(r'name="preview_token" value="([^"]+)"', preview.text)
    assert proof
    applied = await post(client, path + "/apply", preview_token=proof[1])
    assert await post(client, path + "/apply", preview_token=proof[1]) == applied
    assert "View Apply run" in (await client.get(path)).text
    await manager.dispatch_next()
    result = await client.get(applied)
    assert "Changed since preview" in result.text
    assert "Filled" in result.text
    async with sec_db() as session:
        assert (await session.get(Series, sid)).description == "Catalog overview"
        rows = list(await session.scalars(select(Issue).order_by(Issue.issue_number)))
        assert rows[0].description == "Manual change" and rows[0].page_count is None
        assert all(i.description is None for i in rows[1:6])
        assert all(i.description == "Catalog summary" for i in rows[6:])
        assert rows[-1].title == "Catalog title 126"
        assert len((await session.scalars(select(UtilityJob))).all()) == 2


async def test_edit_during_apply_is_preserved_with_a_skipped_receipt(
    authenticated_client, sec_db, manager, monkeypatch
):
    client = authenticated_client
    sid = await seed(sec_db)
    path = await whole(client, sid)
    await manager.dispatch_next()
    path = await apply(client, path)
    original = ComicVineLocalSource.issue

    async def edit(*args, **kwargs):
        async with sec_db.begin() as db:
            (await db.scalar(select(Issue))).page_count = 123
        return await original(*args, **kwargs)

    monkeypatch.setattr(ComicVineLocalSource, "issue", edit)
    await manager.dispatch_next()
    result = await client.get(path)
    assert "Changed since preview" in result.text
    assert "Filled 1 missing value in the library" in result.text
    async with sec_db() as db:
        issue = await db.scalar(select(Issue))
        assert issue.page_count == 123 and issue.description is None
        assert (await db.get(Series, sid)).description == "Catalog overview"
        job = await db.get(UtilityJob, path.split("/")[-1])
        assert (job.completed_items, job.skipped_items, job.failed_items) == (1, 1, 0)


@pytest.mark.parametrize("action,groups", [("pause", "all"), ("cancel", "all"), ("pause", "pages")])
async def test_apply_stops_at_record_boundary_and_resumes_without_replaying(
    authenticated_client, sec_db, manager, monkeypatch, action, groups
):
    client = authenticated_client
    sid = await seed(sec_db, 8)
    path = await post(
        client, URL + "/whole", series_id=sid, groups=groups, catalog="comicvine_local"
    )
    await manager.dispatch_next()
    path = await apply(client, path)
    seen = []
    original = ComicVineLocalSource.issue

    async def intercept(self, identifier, **kwargs):
        seen.append(identifier)
        if len(seen) == 1:
            await post(client, path + "/" + action)
        return await original(self, identifier, **kwargs)

    monkeypatch.setattr(ComicVineLocalSource, "issue", intercept)
    await manager.dispatch_next()
    assert seen == ["101"]
    page = await client.get(path)
    async with sec_db() as session:
        assert (await session.scalar(select(Issue).where(Issue.issue_number == 1))).page_count == 37
        assert (await session.get(Series, sid)).description is None
    if action == "pause":
        assert "Resume" in page.text
        assert "Comic Vine Local only" in page.text
        await post(client, path + "/resume")
        await manager.dispatch_next()
        assert seen == ["101", "107", "108"]
        async with sec_db() as session:
            series = await session.get(Series, sid)
            last = await session.scalar(select(Issue).where(Issue.issue_number == 8))
            assert last.page_count == 37
            if groups == "pages":
                assert (
                    series.description is None and last.title is None and last.description is None
                )
            else:
                assert series.description == "Catalog overview"
    else:
        assert "Cancelled" in page.text
        await manager.dispatch_next()
        assert seen == ["101"]


async def test_interrupted_preview_and_unapproved_submission(
    authenticated_client, sec_db, manager, monkeypatch
):
    client = authenticated_client
    sid = await seed(sec_db)
    generic = await client.post(
        "/api/v1/utilities/jobs",
        json={
            "job_type": "metadata_enrichment",
            "display_name": "Unsafe",
            "config": {"mode": "apply"},
        },
        headers=headers(client),
    )
    assert generic.status_code in (400, 422)
    path = await whole(client, sid)
    async with sec_db.begin() as session:
        job = await session.scalar(select(UtilityJob))
        job.state = JobState.RUNNING
    await manager.recover_and_dispatch()
    assert "Resume" in (await client.get(path)).text
    await post(client, path + "/resume")
    await manager.dispatch_next()
    response = await client.post(
        path + "/apply", data={"preview_token": "forged"}, headers=headers(client)
    )
    assert response.status_code == 409
    async with sec_db() as session:
        assert (await session.get(Series, sid)).description is None
        assert len((await session.scalars(select(UtilityJob))).all()) == 1
