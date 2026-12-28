"""On-demand creator artwork is shared only by live, explicit identity links."""

import asyncio
from datetime import UTC, datetime
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image
from sqlalchemy import delete, select

from pullbox.api.deps import get_db_dep, require_auth
from pullbox.api.v1 import covers
from pullbox.models import CreatorProfile
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.services import character_lifecycle, cover_resolver, library_artwork
from pullbox.services.locg_budget import ArtworkDeferredError
from pullbox.services.provider_artwork import ProviderArtworkClient
from tests.integration.metadata_identity.test_creator_profiles import setup
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.unit.test_library_artwork import jpeg

METRON = "https://static.metron.cloud/media/creator/2018/11/12/writer.jpg"
LOCG = "https://s3.amazonaws.com/comicgeeks/people/avatars/medium-71.jpg"


@pytest.fixture
async def portraits(identity_probe_db, tmp_path, monkeypatch):
    _, factory, _ = identity_probe_db
    ids = await setup(factory)
    async with factory.begin() as db:
        person = await db.get(CreatorProfile, ids["metron", "45"])
        person.checked_at = datetime.now(UTC)
        person.metron_cv_id = "71"
        person.image_url = METRON
        locg = await db.get(CreatorProfile, ids["locg", "71"])
        locg.image_url = LOCG

    app = FastAPI()
    app.include_router(covers.router, prefix="/api/v1")

    async def session():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_db_dep] = session
    app.dependency_overrides[require_auth] = lambda: object()
    fetch = AsyncMock(return_value=jpeg((256, 256)))
    cdn = AsyncMock(return_value=jpeg((400, 500)))
    monkeypatch.setattr(cover_resolver, "resolve_covers_dir", AsyncMock(return_value=tmp_path))
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", True)
    monkeypatch.setattr(ProviderArtworkClient, "fetch_cover", fetch)
    queue = library_artwork.CoverQueue(factory, creator_portrait_fetch=cdn)
    monkeypatch.setattr(covers, "active_queue", lambda _: queue)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield factory, client, ids, fetch, cdn, tmp_path / "creators"


async def test_review_only_reads_the_individual_cached_portrait(portraits):
    _, client, ids, fetch, cdn, _ = portraits
    url = f"/api/v1/creators/{ids['locg', '71']}/portrait"
    review = url + "?cached_only=true&thumbnail=true"
    assert (await client.get(review)).status_code == 404
    fetch.assert_not_awaited()
    cdn.assert_not_awaited()
    assert (await client.get(url)).status_code == 200
    assert (await client.get(review)).status_code == 200
    assert cdn.await_count == 1


async def test_portrait_is_on_demand_and_shared_only_with_verified_aliases(portraits):
    factory, client, ids, fetch, cdn, root = portraits
    mid, cv, locg = ids["metron", "45"], ids["comicvine", "71"], ids["locg", "71"]
    urls = {}
    for key in (mid, cv, locg):
        row = (await client.get(f"/api/v1/creators/{key}")).json()
        assert row["has_portrait"]
        assert row["portrait_url"] == f"/api/v1/creators/{key}/portrait"
        urls[key] = row["portrait_url"]
    assert not root.exists()
    fetch.assert_not_awaited()
    cdn.assert_not_awaited()
    first, thumb = await asyncio.gather(
        client.get(urls[mid]), client.get(urls[cv] + "?thumbnail=true")
    )
    assert first.status_code == thumb.status_code == 200
    assert first.headers["content-type"] == "image/jpeg"
    assert "private" in first.headers["cache-control"]
    assert Image.open(BytesIO(first.content)).size == (256, 256)
    assert Image.open(BytesIO(thumb.content)).size == (96, 96)
    (path,) = root.glob("*.jpg")
    assert path.read_bytes() == first.content
    assert (root / "thumbnails" / path.name).read_bytes() == thumb.content
    assert (await client.get(urls[cv])).content == first.content
    fetch.assert_awaited_once_with(METRON)
    separate = await client.get(urls[locg])
    assert Image.open(BytesIO(separate.content)).size == (400, 500)
    assert len(list(root.glob("*.jpg"))) == 2
    small = await client.get(urls[locg] + "?thumbnail=true")
    assert Image.open(BytesIO(small.content)).size == (77, 96)
    cdn.assert_awaited_once_with(71)

    async with factory.begin() as db:
        rival = await db.get(CreatorProfile, ids["metron", "46"])
        rival.checked_at = datetime.now(UTC)
        rival.metron_cv_id = "71"
    assert (await client.get(urls[cv])).status_code == 404
    assert (await client.get(urls[mid])).content == first.content


async def test_repair_thumbnail_from_disk_without_a_second_download(portraits):
    _, client, ids, _, cdn, root = portraits
    url = f"/api/v1/creators/{ids['locg', '71']}/portrait?thumbnail=true"
    preview = await client.get(url)
    assert preview.status_code == 200
    (path,) = (root / "thumbnails").glob("*.jpg")
    path.write_bytes(b"broken derivative")
    assert (await client.get(url)).content == preview.content
    assert path.read_bytes() == preview.content
    cdn.assert_awaited_once_with(71)


async def test_invalid_and_unlinked_portraits_are_not_installed(portraits, monkeypatch):
    factory, client, ids, fetch, cdn, root = portraits
    url = f"/api/v1/creators/{ids['locg', '71']}/portrait"
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", False)
    assert (await client.get(url)).status_code == 404
    cdn.assert_not_awaited()
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", True)
    async with factory.begin() as db:
        person = await db.get(CreatorProfile, ids["metron", "45"])
        person.image_url = "https://metron.cloud/media/character/other.jpg"
        locg = await db.get(CreatorProfile, ids["locg", "71"])
        locg.image_url = LOCG.replace("71.jpg", "72.jpg")
    assert (await client.get(url)).status_code == 404
    assert (await client.get(f"/api/v1/creators/{ids['metron', '45']}/portrait")).status_code == 404
    cdn.assert_not_awaited()
    fetch.assert_not_awaited()
    async with factory.begin() as db:
        locg = await db.get(CreatorProfile, ids["locg", "71"])
        locg.image_url = LOCG
    cdn.side_effect = ArtworkDeferredError("access")
    error = await client.get(url)
    assert error.status_code == 503 and error.headers["cache-control"] == "no-store"

    async def unlink(key):
        async with factory.begin() as other:
            await other.execute(delete(Link).where(Link.identity_namespace == "locg"))
        return jpeg()

    cdn.side_effect = unlink
    assert (await client.get(url)).status_code == 404
    assert cdn.await_count == 2
    assert not root.exists()


async def test_last_credit_cleanup_waits_for_commit(portraits):
    factory, client, ids, _, cdn, root = portraits
    url = f"/api/v1/creators/{ids['locg', '71']}/portrait"
    assert (await client.get(url)).status_code == 200
    (path,) = root.glob("*.jpg")
    thumb = root / "thumbnails" / path.name

    async def remove(db):
        condition = Link.identity_namespace == "locg"
        async with character_lifecycle.removing_links(db, select(Link.id).where(condition)):
            await db.execute(delete(Link).where(condition))
        assert path.is_file() and thumb.is_file()

    async with factory() as db:
        await remove(db)
        await db.rollback()
    assert (await client.get(url)).status_code == 200
    cdn.assert_awaited_once_with(71)
    async with factory.begin() as db:
        await remove(db)
    assert not path.exists() and not thumb.exists()
    assert (await client.get(url)).status_code == 404


async def test_creator_rebuild_is_requested_only_and_uses_local_thumbnails_first(portraits):
    from pullbox.models import Series

    factory, _, _, fetch, cdn, folder = portraits
    async with factory() as db:
        sid = await db.scalar(select(Series.id))
    worker = library_artwork.CoverQueue(factory, creator_portrait_fetch=cdn)
    assert not [i for i in (await worker.preview(sid)).items if i.label.startswith("Creator:")]
    folder.mkdir()
    stem = character_lifecycle.creator_stem("locg", "71")
    original = folder / f"{stem}.jpg"
    original.write_bytes(jpeg((350, 400)))
    preview = await worker.rebuild_preview(sid, include_skipped=True)
    (item,) = [i for i in preview.repairs if i.label.startswith("Creator:")]
    assert item.reason == "Rebuild thumbnail" and not item.sources
    assert item.iid < library_artwork.PORTRAIT_BASE - 2**63
    await worker.enqueue(preview)
    await worker.drain()
    thumb = folder / "thumbnails" / original.name
    assert Image.open(thumb).size == (84, 96)
    assert original.read_bytes() == jpeg((350, 400))
    original.unlink()
    preview = await worker.rebuild_preview(sid, include_skipped=True)
    assert item.iid not in {i.iid for i in preview.repairs}
    online = await worker.rebuild_preview(sid, online=True, include_skipped=True)
    (repair,) = [i for i in online.repairs if i.iid == item.iid]
    assert repair.sources[0].provider == "locg" and repair.sources[0].key == "71"
    await worker.enqueue(library_artwork.Plan(sid, "Test", (repair,)))
    await worker.drain()
    cdn.assert_awaited_once_with(71)
    fetch.assert_not_called()
    assert original.is_file()
    assert not (folder / f"{character_lifecycle.creator_stem('metron', '45')}.jpg").exists()


async def test_unlinked_creator_portrait_is_never_rebuilt(portraits):
    from pullbox.models import Series

    factory, _, _, fetch, cdn, folder = portraits
    async with factory() as db:
        sid = await db.scalar(select(Series.id))
    folder.mkdir()
    original = folder / f"{character_lifecycle.creator_stem('metron', '45')}.jpg"
    original.write_bytes(b"broken")
    worker = library_artwork.CoverQueue(factory, creator_portrait_fetch=cdn)
    plan = await worker.rebuild_preview(sid, online=True, include_skipped=True)
    (item,) = [i for i in plan.repairs if i.label.startswith("Creator:")]
    assert item.sources[0].key == METRON
    await worker.enqueue(library_artwork.Plan(sid, "Test", (item,)))
    async with factory.begin() as db:
        await db.execute(delete(Link).where(Link.identity_namespace == "metron"))
    await worker.drain()
    assert (await worker.status(sid))["skipped"] == 1
    assert original.read_bytes() == b"broken"
    fetch.assert_not_called()
    cdn.assert_not_called()
