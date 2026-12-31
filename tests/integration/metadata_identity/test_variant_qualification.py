"""Cross-workflow qualification for a verified cover, using only disposable files."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select

from pullbox.models import IssueCoverRecovery
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.services import cover_files
from pullbox.services import file_variants as files
from pullbox.services import variant_artwork as art
from pullbox.services.library_artwork import CoverQueue
from pullbox.services.variant_registry import backfill, synchronize
from pullbox.utilities.export_catalog import export_records
from tests.integration.metadata_identity import test_file_variants
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.unit.test_library_artwork import jpeg

linked = test_file_variants.linked
digital = test_file_variants.digital


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    unexpected = AsyncMock(side_effect=AssertionError("Unexpected artwork lookup"))
    monkeypatch.setattr(art.gcd, "download", unexpected)
    monkeypatch.setattr(art.ProviderArtworkClient, "fetch_cover", unexpected)
    yield
    unexpected.assert_not_called()


async def _unlink(db, iid, provider):
    await db.execute(
        delete(IssueExternalIdentity).where(
            IssueExternalIdentity.issue_id == iid,
            IssueExternalIdentity.identity_namespace == provider,
        )
    )
    await synchronize(db, [iid])


@pytest.mark.parametrize("provider", ["gcd", "locg"])
async def test_rollback_restores_the_exact_selection_and_its_recovery_evidence(digital, provider):
    db, iid, file = digital
    fid = file.id
    review = await files.review(db, iid, fid)
    # GCD bridges two other observations. The second LOCG variant has no other source.
    name = "Momoko" if provider == "gcd" else "Alternate Artist"
    selected = next(o.id for o in review.options if name in o.name)
    saved = await files.choose(db, iid, fid, review.revision, str(selected))
    await files.remember_cover_choices(db, {fid: "a" * 64})
    proof = select(IssueCoverRecovery.variant_id, IssueCoverRecovery.evidence).where(
        IssueCoverRecovery.issue_id == iid
    )
    receipt = (await db.execute(proof)).one()
    assert receipt.variant_id == selected
    keys = await files.reading_cover_keys(db, {iid})
    assert iid in keys
    before = await export_records(db, ["variants", "digital_cover"], "files")
    async with db.begin_nested() as transaction:
        await _unlink(db, iid, provider)
        await synchronize(db, [iid])
        assert await db.scalar(proof) is None
        assert (await files.review(db, iid, fid)).status == "review"
        assert not await files.reading_cover_keys(db, {iid})
        (row,) = await export_records(db, ["digital_cover"], "files")
        assert row["digital_cover"] == {"status": "review"}
        await transaction.rollback()

    assert (await db.execute(proof)).one() == receipt
    assert await files.review(db, iid, fid) == saved
    assert await files.reading_cover_keys(db, {iid}) == keys
    assert await export_records(db, ["variants", "digital_cover"], "files") == before


async def test_registry_and_provider_alias_share_a_single_cache_through_restart(linked):
    factory, _, iid, folder, _ = linked
    async with factory.begin() as db:
        await synchronize(db, [iid])
        entry = next(v for v in await art.variants(db, iid) if len(v.sources) == 4)
    fetch = AsyncMock(return_value=jpeg())

    async def request(key, *, thumbnail=False):
        async with factory() as db:
            return await art.artwork(db, iid, key, fetch, thumbnail=thumbnail)

    full, alias, thumb = await asyncio.gather(
        request(entry.key), request(9001), request(entry.key, thumbnail=True)
    )
    assert full and full == alias and thumb and thumb != full
    (path,) = (folder / "variants").glob("*.jpg")
    assert path.read_bytes() == full and cover_files.provenance(path) == "locg"
    await backfill(factory)
    assert await request(9001, thumbnail=True) == thumb
    assert await request(entry.key) == full
    fetch.assert_awaited_once_with(6632505)


@pytest.mark.parametrize("workflow", ["on_demand", "rebuild"])
async def test_thumbnail_response_falls_back_to_verified_full_cover(linked, monkeypatch, workflow):
    factory, sid, iid, folder, _ = linked
    async with factory.begin() as db:
        await synchronize(db, [iid])
        entry = next(v for v in await art.variants(db, iid) if len(v.sources) == 4)
    fetch = AsyncMock(return_value=jpeg((156, 240)))
    metron = AsyncMock(return_value=jpeg())
    monkeypatch.setattr(art.ProviderArtworkClient, "fetch_cover", metron)
    if workflow == "rebuild":
        path = folder / "variants" / f"variant-{iid}-{entry.key}.jpg"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"damaged")
        worker = CoverQueue(factory, fetch)
        plan = await worker.rebuild_preview(sid, online=True, include_skipped=True)
        (repair,) = [r for r in plan.repairs if r.iid < 0]
        assert await worker.enqueue(replace(plan, items=(repair,)))
        await worker.drain()
        result = await worker.status(sid)
        assert result["saved"] == 1 and result["skipped"] == 0

    async with factory() as db:
        full = await art.artwork(db, iid, entry.key, fetch)
        assert full and full == cover_files.clean_jpeg(metron.return_value)
        thumb = await art.artwork(db, iid, 9001, fetch, thumbnail=True)
        assert thumb and thumb != full
    (path,) = (folder / "variants").glob("*.jpg")
    assert path.read_bytes() == full and cover_files.provenance(path) == "metron_api"
    fetch.assert_awaited_once_with(6632505)
    metron.assert_awaited_once_with("https://static.metron.cloud/media/variants/a.jpg")


async def test_thumbnail_response_does_not_mask_deferred_provider(linked, monkeypatch):
    factory, *_ = linked
    fetch = AsyncMock(side_effect=art.ArtworkDeferredError("cooldown"))
    metron = AsyncMock(return_value=jpeg((160, 240)))
    monkeypatch.setattr(art.ProviderArtworkClient, "fetch_cover", metron)
    choices = (
        art.Choice("locg", "6632505"),
        art.Choice("metron_api", "https://static.metron.cloud/media/variants/a.jpg"),
    )
    async with factory() as db:
        with pytest.raises(art.ArtworkDeferredError, match="cooldown"):
            await art.download(db, fetch, choices)


@pytest.mark.parametrize("action", ["resume", "cancel", "unlink"])
async def test_restarted_thumbnail_repair_respects_scope_and_current_links(linked, action):
    factory, sid, iid, folder, _ = linked
    fetch = AsyncMock(return_value=jpeg())
    async with factory.begin() as db:
        await synchronize(db, [iid])
        entry = next(v for v in await art.variants(db, iid) if len(v.sources) == 1)
    async with factory() as db:
        data = await art.artwork(db, iid, entry.key, fetch)
    (original,) = (folder / "variants").glob("*.jpg")
    thumb = original.parent / "thumbnails" / original.name
    expected = thumb.read_bytes()
    thumb.unlink()
    stamp = cover_files.fingerprint(original)

    worker = CoverQueue(factory, fetch)
    plan = await worker.rebuild_preview(sid, online=False, include_skipped=True)
    (repair,) = [r for r in plan.repairs if r.iid < 0]
    assert repair.reason == "Rebuild thumbnail" and not repair.sources
    assert await worker.enqueue(replace(plan, items=(repair,)))
    key = (await worker.status(sid))["job_id"]
    await worker.control(sid, key, "pause")
    if action == "unlink":
        async with factory.begin() as db:
            await _unlink(db, iid, "locg")

    restarted = CoverQueue(factory, fetch)
    await restarted.restore_jobs()
    await restarted.drain()
    assert not thumb.exists() and (await restarted.status(sid))["pending"] == 1
    await restarted.control(sid, key, "cancel" if action == "cancel" else "resume")
    await restarted.drain()
    await restarted.restore_jobs()
    await restarted.drain()
    if action == "resume":
        assert thumb.read_bytes() == expected
    else:
        assert not thumb.exists()
    assert cover_files.fingerprint(original) == stamp
    assert original.read_bytes() == data and cover_files.provenance(original) == "locg"
    fetch.assert_awaited_once_with(6632506)
