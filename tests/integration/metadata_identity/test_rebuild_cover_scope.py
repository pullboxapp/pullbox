"""Offline rebuild consent and local artwork identity checks."""

import hashlib
import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest

from pullbox.models import Issue
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot
from pullbox.services import cover_files, cover_sources
from pullbox.services.library_artwork import CoverQueue
from tests.unit.test_library_artwork import jpeg
from tests.unit.test_library_artwork import library as library


@pytest.fixture
def async_engine(identity_probe_db):
    return identity_probe_db[0]


@pytest.fixture
async def comic(library, tmp_path):
    factory, sid, iid, folder = library
    (folder / "series.jpg").write_bytes(jpeg())
    cover_files.grid_file(folder / "series.jpg", folder, "series")
    path = tmp_path / "test.cbz"
    with ZipFile(path, "w") as cbz:
        cbz.writestr("001.jpg", jpeg())
    async with factory.begin() as db:
        root = LibraryRoot(name="Test", path=str(tmp_path))
        db.add(root)
        await db.flush()
        (await db.get(Issue, iid)).status = IssueStatus.OWNED
        file = LibraryFile(
            issue_id=iid,
            library_root_id=root.id,
            file_path=str(path),
            file_name=path.name,
            file_size=path.stat().st_size,
            file_format=FileFormat.CBZ,
            file_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
            file_modified_at=datetime.now(UTC),
        )
        db.add(file)
        await db.flush()
    return CoverQueue(factory, AsyncMock(return_value=jpeg())), sid, iid, folder, path, file.id


async def test_registered_checksum_required_even_for_same_size_and_timestamp(comic):
    worker, sid, iid, folder, path, _ = comic
    await worker.enqueue(await worker.preview(sid))
    before = path.stat()
    changed = bytearray(path.read_bytes())
    # Change a ZIP timestamp, leaving the size, pages and filesystem mtime intact.
    changed[10] ^= 1
    path.write_bytes(changed)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    await worker.drain()
    assert not (folder / "issue_001.jpg").exists()
    assert "checksum" in (await worker.status(sid))["skip_reasons"][str(iid)].lower()
    worker.locg.assert_not_called()


async def test_local_only_survives_restart_and_never_uses_fallback(comic, monkeypatch):
    worker, sid, _, folder, _, _ = comic
    plan = await worker.rebuild_preview(sid)
    assert [c.provider for c in plan.repairs[0].sources] == ["comic"]
    assert plan.online_counts == {}
    online = await worker.rebuild_preview(sid, online=True)
    assert online.online_counts == {"LOCG": 1}
    assert online.fallback_count == 1
    assert plan.token != online.token
    await worker.enqueue(plan)
    monkeypatch.setattr(cover_sources, "_extract", lambda *args: None)
    await CoverQueue(worker.factory, worker.locg).drain()
    worker.locg.assert_not_called()
    assert (await worker.status(sid))["skipped"] == 1
    assert not (folder / "issue_001.jpg").exists()
    await worker.enqueue(online)
    await worker.drain()
    worker.locg.assert_awaited_once()
    assert cover_files.provenance(folder / "issue_001.jpg") == "locg"


async def test_background_fill_cannot_expand_an_active_manual_rebuild(comic):
    worker, sid, _, folder, _, _ = comic
    (folder / "series.jpg").unlink()
    await worker.enqueue(await worker.rebuild_preview(sid))
    assert not await worker.queue_series_cover(sid)
    assert await worker.queue_added(sid) == 0
    await CoverQueue(worker.factory, worker.locg).drain()
    worker.locg.assert_not_called()
    assert (await worker.status(sid))["total"] == 1
    assert not (folder / "series.jpg").exists()
    assert await worker.queue_series_cover(sid)


async def test_changed_comic_does_not_switch_to_an_online_source(comic):
    worker, sid, iid, folder, path, _ = comic
    await worker.enqueue(await worker.rebuild_preview(sid, online=True))
    path.write_bytes(b"replaced")
    await CoverQueue(worker.factory, worker.locg).drain()
    worker.locg.assert_not_called()
    assert not (folder / "issue_001.jpg").exists()
    assert "changed" in (await worker.status(sid))["skip_reasons"][str(iid)]


async def test_recheck_comic_before_publish(comic, monkeypatch):
    worker, sid, _, folder, path, _ = comic
    await worker.enqueue(await worker.rebuild_preview(sid))
    fetch = cover_sources.fetch

    async def swap(*args):
        data = await fetch(*args)
        assert data
        path.write_bytes(b"replaced")
        return data

    monkeypatch.setattr(cover_sources, "fetch", swap)
    await worker.drain()
    worker.locg.assert_not_called()
    assert not (folder / "issue_001.jpg").exists()
    assert (await worker.status(sid))["skipped"] == 1


async def test_missing_evidence_never_establishes_new_checksum(comic):
    worker, sid, _, _, _, fid = comic
    async with worker.factory.begin() as db:
        (await db.get(LibraryFile, fid)).file_hash = None
    preview = await worker.rebuild_preview(sid)
    assert not preview.repairs
    assert preview.items[1].reason == "Checksum needed"
    async with worker.factory() as db:
        assert (await db.get(LibraryFile, fid)).file_hash is None


async def test_placement_digest_works_without_a_separate_hash(comic):
    from pullbox.core.library_file_ownership import build_managed_placement_signature

    worker, sid, _, folder, path, fid = comic
    async with worker.factory.begin() as db:
        file = await db.get(LibraryFile, fid)
        file.source_signature = build_managed_placement_signature(path)
        file.file_hash = None
    await worker.enqueue(await worker.rebuild_preview(sid))
    await worker.drain()
    assert cover_files.provenance(folder / "issue_001.jpg") == "comic"
    worker.locg.assert_not_called()


@pytest.mark.parametrize("location", ["cache", "manual", "legacy", "both"])
async def test_bad_unregistered_artwork_never_reconnects(library, tmp_path, monkeypatch, location):
    from pullbox.models import Series
    from pullbox.services import library_artwork

    factory, sid, iid, folder = library
    (folder / "series.jpg").write_bytes(jpeg())
    target = folder / "issue_001.jpg"
    if location == "manual":
        target = tmp_path / "issue_001.jpg"
        async with factory.begin() as db:
            (await db.get(Series, sid)).path = str(tmp_path)
    elif location in {"legacy", "both"}:
        target = tmp_path / "legacy" / str(sid) / f"issue_{iid}.jpg"
        target.parent.mkdir(parents=True)
        settings = library_artwork.get_settings().model_copy(
            update={"covers_dir": tmp_path / "legacy"}
        )
        monkeypatch.setattr(library_artwork, "get_settings", lambda: settings)
    if location == "both":
        target.write_bytes(jpeg())
        target = folder / "issue_001.jpg"
    target.write_bytes(b"not an image")
    worker = CoverQueue(factory, AsyncMock())
    assert not (await worker.preview(sid)).repairs
    assert target.read_bytes() == b"not an image"


async def test_reconnect_verifies_image_again_after_preview(comic):
    worker, sid, iid, folder, _, _ = comic
    target = folder / "issue_001.jpg"
    target.write_bytes(jpeg())
    plan = await worker.rebuild_preview(sid)
    assert plan.repairs[0].reason == "Reconnect"
    assert not plan.repairs[0].sources
    await worker.enqueue(plan)
    target.write_bytes(jpeg((800, 1100)))
    await worker.drain()
    async with worker.factory() as db:
        assert not (await db.get(Issue, iid)).cover_path
    assert target.read_bytes() == jpeg((800, 1100))
    await worker.enqueue(await worker.rebuild_preview(sid))
    await worker.drain()
    assert (await worker.status(sid))["saved"] == 1
    worker.locg.assert_not_called()


async def test_skipped_and_online_are_independent_and_rechecked(library):
    factory, sid, iid, folder = library
    (folder / "series.jpg").write_bytes(jpeg())
    cover_files.grid_file(folder / "series.jpg", folder, "series")
    worker = CoverQueue(factory, AsyncMock(return_value=jpeg()))
    assert not (await worker.rebuild_preview(sid, include_skipped=True)).repairs
    assert not (await worker.rebuild_preview(sid, online=True)).repairs
    full = await worker.rebuild_preview(sid, online=True, include_skipped=True)
    assert [i.iid for i in full.repairs] == [iid]
    async with factory.begin() as db:
        (await db.get(Issue, iid)).status = IssueStatus.WANTED
    wanted = await worker.rebuild_preview(sid, online=True)
    assert full.token != wanted.token
    await worker.enqueue(wanted)
    async with factory.begin() as db:
        (await db.get(Issue, iid)).status = IssueStatus.SKIPPED
    await CoverQueue(factory, worker.locg).drain()
    worker.locg.assert_not_called()
    assert (await worker.status(sid))["skipped"] == 1


async def test_skipped_representative_needs_explicit_permission(library):
    factory, sid, iid, _ = library
    worker = CoverQueue(factory, AsyncMock(return_value=jpeg()))
    assert not (await worker.rebuild_preview(sid, online=True)).repairs
    full = await worker.rebuild_preview(sid, online=True, include_skipped=True)
    assert [i.iid for i in full.repairs] == [0, iid]
    async with factory.begin() as db:
        (await db.get(Issue, iid)).status = IssueStatus.WANTED
    await worker.enqueue(await worker.rebuild_preview(sid, online=True))
    async with factory.begin() as db:
        (await db.get(Issue, iid)).status = IssueStatus.SKIPPED
    await worker.drain()
    worker.locg.assert_not_called()


@pytest.mark.parametrize("change", ["none", "replaced", "custom", "source", "link"])
async def test_interrupted_publish_recovers_only_the_exact_approved_install(
    comic, monkeypatch, change
):
    from sqlalchemy import select

    from pullbox.models.metadata_identity import IssueExternalIdentity

    worker, sid, iid, folder, path, _ = comic
    target = folder / "issue_001.jpg"
    plan = await worker.rebuild_preview(sid)
    assert await worker.enqueue(plan)
    install = cover_files.install

    class Interrupted(BaseException):
        pass

    def interrupt(*args, **kwargs):
        install(*args, **kwargs)
        raise Interrupted

    monkeypatch.setattr(cover_files, "install", interrupt)
    with pytest.raises(Interrupted):
        await worker.drain()
    assert target.is_file() and (await worker.status(sid))["pending"] == 1
    async with worker.factory.begin() as db:
        assert not (await db.get(Issue, iid)).cover_path
        if change == "link":
            (await db.scalar(select(IssueExternalIdentity))).external_id = "73"
    if change == "replaced":
        target.write_bytes(jpeg((740, 910)))
    elif change == "custom":
        (path.parent / "manual").mkdir()
        from pullbox.models import Series

        async with worker.factory.begin() as db:
            (await db.get(Series, sid)).path = str(path.parent / "manual")
        (path.parent / "manual" / target.name).write_bytes(target.read_bytes())
    elif change == "source":
        path.write_bytes(b"changed")
    untouched = target.read_bytes()
    resumed = CoverQueue(worker.factory, worker.locg)
    await resumed.restore_jobs()
    await resumed.drain()
    await resumed.drain()
    status = await resumed.status(sid)
    assert status["pending"] == 0
    assert status["skipped"] == int(change != "none")
    assert status["saved"] == int(change == "none")
    async with worker.factory() as db:
        assert bool((await db.get(Issue, iid)).cover_path) == (change == "none")
    assert target.read_bytes() == untouched
    worker.locg.assert_not_called()


@pytest.mark.parametrize("bad", ["missing", "damaged", "stale", "link", "changed"])
async def test_local_grid_rebuild_preserves_the_original(comic, bad):
    worker, sid, _, folder, _, _ = comic
    await worker.enqueue(await worker.rebuild_preview(sid))
    await worker.drain()
    original = folder / "issue_001.jpg"
    before = original.read_bytes()
    thumb = folder / "thumbnails" / original.name
    small = thumb.read_bytes()
    thumb.unlink()
    if bad == "link":
        thumb.symlink_to(original)
    elif bad == "stale":
        thumb.write_bytes(jpeg((60, 90)))
        os.utime(thumb, (1, 1))
    elif bad != "missing":
        thumb.write_bytes(b"bad")
    plan = await worker.rebuild_preview(sid, online=True)
    if bad == "link":
        assert not plan.repairs and thumb.is_symlink()
        return
    assert [i.reason for i in plan.repairs] == ["Rebuild thumbnail"]
    assert not plan.online_counts
    await worker.enqueue(plan)
    if bad == "changed":
        thumb.write_bytes(b"newer")
    await CoverQueue(worker.factory, worker.locg).drain()
    assert thumb.read_bytes() == (b"newer" if bad == "changed" else small)
    assert original.read_bytes() == before
    assert cover_files.provenance(original) == "comic"
    assert (await worker.status(sid))["skipped"] == int(bad == "changed")
    worker.locg.assert_not_called()


def test_grid_view_replaces_newer_damaged_thumbnail_without_download(tmp_path):
    source = tmp_path / "series.jpg"
    source.write_bytes(jpeg())
    target = cover_files.grid_file(source, tmp_path, "series")
    small = target.read_bytes()
    target.write_bytes(b"damaged")
    assert cover_files.grid_file(source, tmp_path, "series").read_bytes() == small
    assert source.read_bytes() == jpeg()


async def test_duplicate_extensions_are_informational_only_for_verified_copies(library):
    factory, sid, _, folder = library
    worker = CoverQueue(factory)
    source = folder / "series.jpg"
    second = folder / "series.jpeg"
    source.write_bytes(jpeg())
    second.write_bytes(source.read_bytes())
    plan = await worker.rebuild_preview(sid)
    assert plan.items[0].reason == "Identical copies"
    assert not plan.repairs and not plan.unavailable
    second.write_bytes(jpeg((900, 1500)))
    assert (await worker.rebuild_preview(sid)).items[0].reason == "Protected"
    assert source.read_bytes() == jpeg()
    second.unlink()
    second.symlink_to(source)
    assert (await worker.rebuild_preview(sid)).items[0].reason == "Protected"
    second.unlink()
    source.write_bytes(b"bad")
    second.write_bytes(b"bad")
    assert (await worker.rebuild_preview(sid)).items[0].reason == "Protected"
