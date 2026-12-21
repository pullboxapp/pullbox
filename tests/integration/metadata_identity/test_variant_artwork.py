"""Shared library artwork for verified alternate covers, not the main cover."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue, IssueCoverListing
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_sources import LocgPriority
from pullbox.services import cover_resolver
from pullbox.services import library_artwork as library
from pullbox.services import variant_artwork as art
from pullbox.services.metadata_sources import default_policy
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.unit.test_library_artwork import jpeg


@pytest.fixture
async def linked(identity_probe_db, monkeypatch, tmp_path):
    _, factory, _ = identity_probe_db
    iid, _ = await seed_gcd_link(factory)
    async with factory.begin() as db:
        sid = await db.scalar(select(Issue.series_id).where(Issue.id == iid))
        attrs = dict(
            identity_namespace="locg", verification_state="verified", evidence_kind="user_selection"
        )
        db.add_all(
            [
                IssueExternalIdentity(issue_id=iid, external_id="4149670", **attrs),
                SeriesExternalIdentity(series_id=sid, external_id="155686", **attrs),
            ]
        )
        await db.flush()
        links = {
            link.identity_namespace: link.id
            for link in await db.scalars(select(IssueExternalIdentity))
        }
        for source, namespace, ext, name, url, code in [
            ("gcd_local", "gcd", "9001", "Peach Momoko Cover", None, "75960620427400141"),
            ("gcd_api_v2", "gcd", "9001", "Peach Momoko Cover", None, "75960620427400141"),
            (
                "metron_api",
                "metron",
                None,
                "Momoko Variant",
                "https://static.metron.cloud/media/variants/a.jpg",
                "75960620427400141",
            ),
            (
                "locg",
                "locg",
                "6632505",
                "Omega #1 Peach Momoko Variant",
                "https://s3.amazonaws.com/comicgeeks/comics/covers/medium-6632505.jpg",
                None,
            ),
            (
                "locg",
                "locg",
                "6632506",
                "Omega #1 Alternate Artist Variant",
                "https://s3.amazonaws.com/comicgeeks/comics/covers/medium-6632506.jpg",
                None,
            ),
        ]:
            db.add(
                IssueCoverListing(
                    identity_id=links[namespace],
                    source=source,
                    listing_key=str(ext or "image"),
                    external_id=ext,
                    name=name,
                    category="other",
                    image_url=url,
                    barcode=code,
                )
            )
    monkeypatch.setattr(cover_resolver, "resolve_covers_dir", AsyncMock(return_value=tmp_path))
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", True)
    policies = [
        default_policy(MetadataSource.METRON_API).model_copy(
            update={
                "enabled": True,
                "locg_priority": LocgPriority(priority=1, domain_priorities={}),
            }
        )
    ]
    monkeypatch.setattr(art, "read_source_policies", AsyncMock(return_value=policies))
    return factory, sid, iid, tmp_path / str(sid), policies


async def test_one_file_priority_fallback_and_rebuild_only_requested(linked, monkeypatch):
    from pullbox.services import gcd_variant_artwork as gcd

    factory, sid, iid, folder, policies = linked
    locg = AsyncMock(return_value=None)
    remote = AsyncMock(return_value=jpeg())
    monkeypatch.setattr(art.ProviderArtworkClient, "fetch_cover", remote)
    worker = library.CoverQueue(factory, AsyncMock(return_value=jpeg()))
    async with factory() as db:
        listed = await art.variants(db, iid)
        assert len(listed) == 2 and len(listed[0].sources) == 4
        assert not locg.called and not remote.called
        key = listed[0].key
        assert await art.artwork(db, iid, "bogus", locg) is None
        first = await art.artwork(db, iid, key, locg)
        assert first
        locg.assert_awaited_once_with(6632505)
        remote.assert_awaited_once_with("https://static.metron.cloud/media/variants/a.jpg")
        policies[0].locg_priority = LocgPriority(priority=100, domain_priorities={})
        assert first == await gcd.artwork(db, iid, 9001)
        assert await art.artwork(db, iid, key, locg, thumbnail=True) != first
        assert remote.await_count == locg.await_count == 1
    files = list((folder / "variants").glob("*.jpg"))
    assert len(files) == 1
    assert art.cover_files.provenance(files[0]) == "metron_api"
    files[0].unlink()
    plan = await worker.preview(sid)
    repairs = [item for item in plan.repairs if item.iid < 0]
    assert len(repairs) == 1 and remote.await_count == 1
    await worker.queue_added(sid)
    assert (await worker.status(sid))["pending"] == len(plan.repairs) - 1
    await worker.cancel(sid)
    await worker.enqueue(library.Plan(sid, plan.title, tuple(repairs)))
    await worker.drain()
    assert files[0].is_file() and remote.await_count == 2
    assert art.cover_files.provenance(files[0]) == "metron_api"
    assert not list(folder.glob("*.jpg"))
    async with factory() as db:
        assert (await db.get(Issue, iid)).cover_path is None


async def test_concurrent_requests_share_one_download_and_recheck_links(linked):
    import asyncio

    factory, _, iid, folder, _ = linked
    async with factory() as db:
        variants = await art.variants(db, iid)

    async def get(key, callback):
        async with factory() as db:
            return await art.artwork(db, iid, key, callback)

    fetch = AsyncMock(return_value=jpeg())
    a, b = await asyncio.gather(*(get(variants[1].key, fetch) for _ in range(2)))
    assert a and a == b
    fetch.assert_awaited_once_with(6632506)

    async def unlink(key):
        async with factory.begin() as db:
            await db.execute(
                delete(IssueExternalIdentity).where(
                    IssueExternalIdentity.identity_namespace == "locg"
                )
            )
        return jpeg()

    assert await get(variants[0].key, unlink) is None
    assert await get(variants[1].key, fetch) is None
    assert len(list((folder / "variants").glob("*.jpg"))) == 1
