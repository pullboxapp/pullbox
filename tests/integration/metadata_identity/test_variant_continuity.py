"""Variant identity follows corroboration, not ambiguous registry ID reuse."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, select, update

from pullbox.models import IssueCoverListing, LibraryFileVariant
from pullbox.models.issue_variant import IssueCoverRecovery
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.services import cover_files
from pullbox.services import file_variants as files
from pullbox.services import variant_artwork as art
from pullbox.services.library_artwork import CoverQueue, Plan
from pullbox.services.variant_registry import synchronize
from pullbox.utilities.export_catalog import export_records
from tests.integration.metadata_identity import test_file_variants
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.unit.test_library_artwork import jpeg

linked = test_file_variants.linked
digital = test_file_variants.digital


@pytest.mark.parametrize("merge", [True, False], ids=["merge", "split"])
async def test_regrouping_invalidates_both_the_choice_and_the_recovery_receipt(digital, merge):
    db, iid, file = digital

    async def gcd(state):
        await db.execute(
            update(IssueExternalIdentity)
            .where(
                IssueExternalIdentity.issue_id == iid,
                IssueExternalIdentity.identity_namespace == "gcd",
            )
            .values(verification_state=state)
        )
        await synchronize(db, [iid])

    if merge:
        await gcd("stale")
    review = await files.review(db, iid, file.id)
    selected = min(o.id for o in review.options if "Momoko" in o.name)
    saved = await files.choose(db, iid, file.id, review.revision, str(selected))
    await files.remember_cover_choices(db, {file.id: "1" * 64})
    assert await db.scalar(select(IssueCoverRecovery.variant_id)) == selected
    old = next(v.key for v in await art.variants(db, iid) if v.variant_id == selected)
    await gcd("verified" if merge else "stale")
    current = await files.review(db, iid, file.id)
    assert current.status == "review" and current.variant_id is None
    assert await db.scalar(select(IssueCoverRecovery.id)) is None
    assert await db.scalar(select(LibraryFileVariant.variant_id)) is None
    assert await files.reading_cover_keys(db, {iid}) == {}
    assert all(v.key != old for v in await art.variants(db, iid))
    with pytest.raises(files.CoverChangedError):
        await files.choose(db, iid, file.id, saved.revision, str(selected))
    (row,) = await export_records(db, ["digital_cover"], "files")
    assert row["digital_cover"] == {"status": "review"}


async def test_selected_primary_is_independent_of_last_alternate(digital):
    db, iid, file = digital
    review = await files.review(db, iid, file.id)
    primary = next(o.id for o in review.options if o.name == "Cover A")
    await files.choose(db, iid, file.id, review.revision, str(primary))
    await db.execute(delete(IssueCoverListing))
    await synchronize(db, [iid])
    view = await files.review(db, iid, file.id)
    assert view.status == "manual" and view.variant_id == primary
    (row,) = await export_records(db, ["digital_cover"], "files")
    assert row["digital_cover"]["name"] == "Cover A"
    await files.remember_cover_choices(db, {file.id: "2" * 64})
    await db.execute(delete(LibraryFileVariant))
    file.storage_mode = LibraryFileStorageMode.MANAGED
    file.file_hash = "2" * 64
    await db.flush()
    await files.recover_cover_choice(db, file)
    restored = await files.review(db, iid, file.id)
    assert restored.status == "manual"
    assert await files.choose(db, iid, file.id, restored.revision, "unidentified") is None


async def test_missing_artwork_keeps_the_choice_but_reading_falls_back(digital):
    db, iid, file = digital
    view = await files.review(db, iid, file.id)
    selected = next(o for o in view.options if "Alternate Artist" in o.name)
    await files.choose(db, iid, file.id, view.revision, str(selected.id))
    await db.execute(
        update(IssueCoverListing)
        .where(IssueCoverListing.external_id == "6632506")
        .values(image_url=None)
    )
    assert await files.reading_cover_keys(db, {iid}) == {}
    assert (await files.review(db, iid, file.id)).variant_id == selected.id


async def test_legacy_filename_cannot_choose_either_side_of_a_split(linked):
    factory, sid, iid, folder, _ = linked
    async with factory.begin() as db:
        await synchronize(db, [iid])
        group = next(g for g in (await art.catalog(db, sid, iid=iid))[iid] if len(g.rows) == 4)
        # A legacy filename identifies a listing, not which provider supplied the bytes.
        paths = {folder / "variants" / (art._stem(iid, row) + ".jpg") for row in group.rows}
        for path in paths:
            cover_files.install(path, jpeg(), "missing")
        assert len([v for v in await art.variants(db, iid) if v.artwork_status == "cached"]) == 1
        await db.execute(
            update(IssueCoverListing)
            .where(IssueCoverListing.source == "metron_api")
            .values(barcode="75960620427400121")
        )
        await synchronize(db, [iid])
        views = await art.variants(db, iid)
        assert len(views) == 3 and all(v.artwork_status != "cached" for v in views)
        assert all(path.is_file() for path in paths)
        assert not await art.repairs(db, sid, True)


async def test_rebuild_uses_the_saved_label_and_repairs_only_requested_stable_artwork(linked):
    factory, sid, iid, folder, _ = linked
    fetch = AsyncMock(return_value=jpeg())
    async with factory.begin() as db:
        await synchronize(db, [iid])
        item = next(v for v in await art.variants(db, iid) if len(v.sources) == 4)
    async with factory() as db:
        original = await art.artwork(db, iid, item.key, fetch)
        assert original
    (path,) = (folder / "variants").glob("*.jpg")
    path.unlink()
    worker = CoverQueue(factory, fetch)
    plan = await worker.preview(sid)
    (repair,) = [r for r in plan.repairs if r.iid < 0]
    assert repair.path == path and repair.label.endswith(item.name)
    assert fetch.await_count == 1
    await worker.enqueue(Plan(sid, plan.title, (repair,)))
    await worker.drain()
    assert path.read_bytes() == original and cover_files.provenance(path) == "locg"
    assert fetch.await_count == 2
    assert not [r for r in (await worker.preview(sid)).repairs if r.iid < 0]


async def test_cache_and_url_survive_loss_of_anchor_but_not_an_ambiguous_split(linked):
    factory, _, iid, folder, _ = linked
    fetch = AsyncMock(return_value=jpeg())
    async with factory.begin() as db:
        await db.execute(
            update(IssueCoverListing)
            .where(IssueCoverListing.external_id == "6632505")
            .values(barcode="75960620427400141")
        )
        await synchronize(db, [iid])
        original = next(v for v in await art.variants(db, iid) if len(v.sources) == 4)
    async with factory() as db:
        data = await art.artwork(db, iid, original.key, fetch)
        assert data and fetch.await_count == 1
    async with factory.begin() as db:
        await db.execute(
            delete(IssueExternalIdentity).where(IssueExternalIdentity.identity_namespace == "gcd")
        )
        await synchronize(db, [iid])
    async with factory() as db:
        current = next(
            v for v in await art.variants(db, iid) if v.variant_id == original.variant_id
        )
        assert len(current.sources) == 2
        assert current.key == original.key and current.cover_url == original.cover_url
        assert current.artwork_status == "cached" and current.artwork_source == "locg"
        assert await art.artwork(db, iid, current.key, fetch) == data
        assert await art.artwork(db, iid, original.key, fetch, thumbnail=True)
        assert fetch.await_count == 1
    async with factory.begin() as db:
        await db.execute(
            update(IssueCoverListing)
            .where(IssueCoverListing.external_id == "6632505")
            .values(barcode="75960620427400121")
        )
        await synchronize(db, [iid])
    async with factory() as db:
        assert await art.artwork(db, iid, original.key, fetch) is None
        assert all(v.artwork_status != "cached" for v in await art.variants(db, iid))
        assert fetch.await_count == 1
        assert len(list((folder / "variants").glob("*.jpg"))) == 1


async def test_missing_image_stays_listed_without_a_download_and_legacy_cache_is_unattributed(
    linked,
):
    factory, sid, iid, folder, _ = linked
    async with factory.begin() as db:
        await db.execute(
            update(IssueCoverListing)
            .where(IssueCoverListing.external_id == "6632506")
            .values(image_url=None)
        )
        await synchronize(db, [iid])
    fetch = AsyncMock()
    async with factory() as db:
        item = next(v for v in await art.variants(db, iid) if len(v.sources) == 1)
        assert item.artwork_status == "unavailable" and item.cover_url is None
        assert await art.artwork(db, iid, item.key, fetch) is None
        fetch.assert_not_awaited()
        assert not folder.exists()
        group = next(g for g in (await art.catalog(db, sid, iid=iid))[iid] if len(g.rows) == 1)
        path = folder / "variants" / (art._stem(iid, group.anchor) + ".jpg")
        data = jpeg()
        cover_files.install(path, data, "missing")
        cached = next(v for v in await art.variants(db, iid) if v.key == item.key)
        assert (
            cached.artwork_status == "cached" and cached.artwork_source is None and cached.cover_url
        )
        assert await art.artwork(db, iid, item.key, fetch) == data
        assert await art.artwork(db, iid, group.anchor.key, fetch) == data
        assert cover_files.provenance(path) is None
        assert not list(path.parent.glob("*.source"))
        fetch.assert_not_awaited()
