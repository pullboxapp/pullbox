"""Variant discovery must not add library issues or request artwork."""

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.models import Issue, IssueCoverListing
from pullbox.schemas.metadata_sources import SourceCapability
from pullbox.services.metadata_discovery import MetadataSourceRegistry, SourceRegistration
from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
from pullbox.services.metadata_read_cache import MetadataReadCache
from pullbox.services.metadata_sources import SourceRuntime
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.unit.test_gcd_api_v2 import issue_row, source
from tests.unit.test_metadata_discovery import runtime

API = Source.GCD_API_V2
SIGNED = "https://files1.comics.org/img/gcd/covers_by_id/100/w400/100001.jpg?verify=123-a%2Fb%3D"


def reader(factory, handle, now=None):
    return MetadataSourceRegistry(
        [SourceRuntime(runtime(API, revision=1).policy, SecretStr("test-token"))],
        gcd_api_enabled=True,
        read_cache=MetadataReadCache(factory, now=now),
        revalidate_reads=True,
        factories={
            API: SourceRegistration(
                frozenset({SourceCapability.ISSUE_LIST, SourceCapability.ISSUE_DETAILS}),
                lambda _: source(handle),
            )
        },
    )


def variant(identifier=9001, base=9000):
    return {
        **issue_row(identifier),
        "series": {"id": 2999},
        "variant_of": base,
        "variant_name": "Cover B",
        "price": "4.99",
        "barcode": "123",
        "cover_url": SIGNED,
    }


async def test_upc_proof_requires_complete_cached_gcd_variants_and_never_fetches_extra_pages(
    identity_probe_db,
):
    from pullbox.models.issue import IssueType
    from pullbox.providers.metadata.gcd_api_normalization import issue
    from pullbox.services import gcd_variants, series_issue_linking
    from pullbox.services.metadata_series_adoption import SourceSeriesBundle
    from pullbox.services.series_issue_linking import LibraryMember, corroborated_ids
    from tests.unit.test_metadata_discovery import row

    _, factory, _ = identity_probe_db
    first, second = "75960621641300111", "75960621641300211"
    base = {**variant(9000, None), "barcode": first}
    other = {**variant(9010, None), "barcode": second, "number": "2"}
    bundle = SourceSeriesBundle(row(API, "2999"), (issue(base), issue(other)), 1, 2)
    members = [
        LibraryMember(n, str(n), None, None, None, None, IssueType.ISSUE, frozenset({code}))
        for n, code in enumerate((first, second), 1)
    ]
    assert not corroborated_ids(members, bundle)
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path.endswith("/9000/"):
            return httpx.Response(200, json=base)
        covers = [
            {**variant(), "barcode": "75960621641300121"},
            {**variant(9011, 9010), "barcode": second},
        ]
        return httpx.Response(200, json={"count": 2, "next": None, "results": covers})

    api = reader(factory, handle)
    assert not corroborated_ids(
        members, await series_issue_linking.with_catalog_variants(api, bundle)
    )
    assert calls == []
    await api.issue(API, "9000")
    await gcd_variants._catalog(api, "2999")
    assert len(calls) == 2
    assert corroborated_ids(
        members, await series_issue_linking.with_catalog_variants(api, bundle)
    ) == {"9000"}
    profile = await gcd_variants.cached_cover_family(api, "2999", "9000", "1")
    assert [c.external_id for c in profile.alternate_covers] == ["9001"]
    assert len(calls) == 2


@pytest.mark.parametrize("number", ["1", "1 (688)"])
async def test_issue_refresh_caches_only_safe_variant_metadata_for_one_day(
    identity_probe_db, number
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    requests = []
    now = datetime.now(UTC)

    def handle(request):
        if request.url.path.endswith("/9000/"):
            return httpx.Response(200, json={**variant(9000, None), "number": number})
        assert request.url.path.endswith("/issues/")
        requests.append(dict(request.url.params))
        return httpx.Response(
            200, json={"count": 2, "next": None, "results": [variant(), variant(9050, 9049)]}
        )

    async def refresh():
        async with factory() as session:
            await refresh_issue_from_sources(
                session,
                issue_id,
                gcd_api_enabled=True,
                registry=reader(factory, handle, lambda: now),
            )
            await session.commit()

    await refresh()
    assert len(requests) == 1
    assert requests[0]["series"] == "2999" and requests[0]["number"] == number
    assert requests[0]["variant_of"] == "true"
    async with factory() as session:
        row = (await session.scalars(select(IssueCoverListing))).one()
        assert (row.external_id, row.name, row.price, row.barcode, row.image_url) == (
            "9001",
            "Cover B",
            "4.99",
            "123",
            None,
        )
        assert (await session.scalars(select(Issue.id))).all() == [issue_id]
    now += timedelta(hours=23)
    await refresh()
    assert len(requests) == 1
    now += timedelta(hours=1)
    await refresh()
    assert len(requests) == 2


async def test_series_pages_skip_unlinked_issues_and_feed_editor_without_extra_reads(
    identity_probe_db, monkeypatch
):
    from pullbox.models.provider_cache import MetadataProviderCacheEntry
    from pullbox.services import issue_editor_sources
    from pullbox.services.gcd_variants import collect_series_variants

    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    calls = []
    async with factory() as db:
        sid = await db.scalar(select(Issue.series_id).where(Issue.id == iid))
    broken = True

    def handle(request):
        if request.url.path.endswith("/9000/"):
            calls.append("detail")
            return httpx.Response(200, json=variant(9000, None))
        params = request.url.params
        assert "number" not in params and params["series"] == "2999"
        calls.append(params["page"])
        more = params["page"] == "1"
        rows = (
            [variant(9001 + i) for i in range(100)]
            if more
            else [variant(9001 if broken else 9101), variant(9102, 9300)]
        )
        return httpx.Response(
            200,
            json={
                "count": 102,
                "next": str(request.url.copy_set_param("page", "2")) if more else None,
                "results": rows,
            },
        )

    async def collect():
        async with factory() as db:
            result = await collect_series_variants(db, sid, "2999", reader(factory, handle))
            await db.commit()
            return result

    assert not await collect()
    async with factory.begin() as db:
        assert not (await db.scalars(select(IssueCoverListing))).all()
    broken = False
    calls.clear()
    assert await collect()
    assert await collect()
    assert calls == ["1", "2"]
    async with factory() as db:
        assert len((await db.scalars(select(IssueCoverListing))).all()) == 101
        contents = (await db.scalars(select(MetadataProviderCacheEntry.payload))).all()
        assert "verify=" not in str(contents)
    monkeypatch.setattr(
        issue_editor_sources, "MetadataSourceRegistry", lambda *a, **kw: reader(factory, handle)
    )
    for remote in (False, True):
        async with factory() as db:
            await issue_editor_sources.compare_issue_sources(
                db, iid, remote=remote, gcd_api_enabled=True
            )
            await db.commit()
            assert calls == (["1", "2", "detail"] if remote else ["1", "2"])


async def test_on_demand_artwork_is_bound_to_verified_identity_and_cached(
    identity_probe_db, monkeypatch, tmp_path
):
    from io import BytesIO

    from PIL import Image

    from pullbox.models.metadata_identity import IssueExternalIdentity
    from pullbox.services import gcd_variant_artwork as art

    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    calls = []

    def handle(request):
        if request.url.path.endswith("/9000/"):
            return httpx.Response(200, json=variant(9000, None))
        if request.url.path.endswith("/9001/"):
            calls.append("ticket")
            return httpx.Response(200, json=variant())
        if request.url.path.endswith("/9002/"):
            calls.append("wrong_parent")
            return httpx.Response(200, json=variant(9002, 9900))
        assert request.url.path.endswith("/issues/")
        return httpx.Response(
            200, json={"count": 2, "next": None, "results": [variant(), variant(9002)]}
        )

    async def enable(db):
        return reader(factory, handle)

    async def root(db):
        return tmp_path

    async def fetch(ticket, *, full):
        assert full and ticket.get_secret_value() == SIGNED
        calls.append("image")
        image = BytesIO()
        Image.new("RGB", (400, 600)).save(image, "JPEG")
        return image.getvalue()

    monkeypatch.setattr(art, "registry_for_gcd", enable)
    from pullbox.config import get_settings

    settings = get_settings().model_copy(update={"metadata_gcd_api_v2_enabled": True})
    monkeypatch.setattr("pullbox.services.variant_artwork.get_settings", lambda: settings)
    monkeypatch.setattr("pullbox.services.cover_resolver.resolve_covers_dir", root)
    monkeypatch.setattr(art, "fetch_thumbnail", fetch)
    async with factory() as db:
        await refresh_issue_from_sources(
            db, iid, gcd_api_enabled=True, registry=reader(factory, handle)
        )
        await db.commit()
        variants = await art.list_variants(db, iid)
        assert len(variants) == 2 and not calls
        assert await art.artwork(db, iid, 9898) is None
        assert not calls
        assert await art.artwork(db, iid, 9002) is None
        first = await art.artwork(db, iid, 9001)
        assert first and first == await art.artwork(db, iid, 9001)
        assert calls == ["wrong_parent", "ticket", "image"]
        assert all("variants" in p.parts for p in tmp_path.rglob("*.jpg"))
        link = await db.scalar(
            select(IssueExternalIdentity).where(IssueExternalIdentity.external_id == "9000")
        )
        await db.delete(link)
        await db.commit()
        assert not await art.list_variants(db, iid)
        assert await art.artwork(db, iid, 9001) is None
        assert calls == ["wrong_parent", "ticket", "image"]


async def test_series_job_collects_once_before_normal_cover_work(identity_probe_db, monkeypatch):
    from unittest.mock import AsyncMock

    from pullbox.services import gcd_variants
    from pullbox.services import series_provider_sync as sync

    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    calls = []

    def handle(request):
        assert request.url.path.endswith("/issues/") and "number" not in request.url.params
        calls.append(request.url.params["series"])
        return httpx.Response(200, json={"count": 1, "next": None, "results": [variant()]})

    async def details(db, issue_id, **kw):
        assert kw["series_sync"] and issue_id == iid
        assert not calls
        return await refresh_issue_from_sources(
            db,
            issue_id,
            series_sync=True,
            gcd_api_enabled=True,
            registry=reader(factory, lambda request: httpx.Response(200, json=variant(9000, None))),
        )

    async def setup(db):
        return reader(factory, handle)

    settings = sync.get_settings().model_copy(update={"metadata_gcd_api_v2_enabled": True})
    monkeypatch.setattr(sync, "get_settings", lambda: settings)
    monkeypatch.setattr(sync, "refresh_issue_from_sources", details)
    monkeypatch.setattr(gcd_variants, "registry_for_gcd", setup)
    artwork = AsyncMock()
    artwork.queue_added.return_value = 0
    queue = sync.SeriesSyncQueue(factory, AsyncMock(), artwork, None)
    async with factory.begin() as db:
        sid = await db.scalar(select(Issue.series_id).where(Issue.id == iid))
        await sync.enqueue(db, sid, "operator", linked=False, before=None)
    await queue.step(sid)
    assert not calls
    await queue.step(sid)
    assert calls == ["2999"]
    artwork.queue_added.assert_not_awaited()
    await queue.step(sid)
    artwork.queue_added.assert_awaited_once_with(sid)
    async with factory() as db:
        status = await sync.status(db, sid)
        assert status.phase == "finished" and status.done == 1 and not status.notices
        assert (await db.scalars(select(IssueCoverListing.external_id))).all() == ["9001"]
