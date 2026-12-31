"""Exercise local cache rebuilds as durable jobs without contacting providers."""

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import undefer

from pullbox.api.v1.covers import get_issue_cover
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.story_arc import StoryArcPlacement
from pullbox.services import cover_files, cover_sources, file_variants
from pullbox.services.library_artwork import CoverQueue
from pullbox.utilities.models import JobState, UtilityJob
from tests.integration.metadata_identity.test_clean_library_qualification import (
    _choose_cover,
    _reference,
)
from tests.integration.metadata_identity.test_deletion_qualification import _book, _register
from tests.integration.metadata_identity.test_file_reacquisition import _arc
from tests.unit.test_library_artwork import jpeg
from tests.unit.test_library_delete_service import _seed_root


@pytest.fixture
def offline(monkeypatch):
    fetch = cover_sources.fetch
    calls = []

    async def local_only(factory, locg, choice, iid):
        calls.append(choice.provider)
        assert choice.provider == "comic"
        return await fetch(factory, locg, choice, iid)

    monkeypatch.setattr(cover_sources, "fetch", local_only)
    remote = AsyncMock(side_effect=AssertionError("A local rebuild must not download artwork"))
    yield calls, remote
    remote.assert_not_called()
    assert set(calls) <= {"comic"}


def _snapshot(paths):
    return {p: (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes()) for p in paths}


@pytest.mark.parametrize("suffix", [".cbz", ".cbr"])
async def test_local_rebuild_preserves_ownership_metadata_and_arc_copy(
    identity_probe_db, tmp_path, monkeypatch, offline, suffix
):
    _, factory, _ = identity_probe_db
    calls, remote = offline
    if suffix == ".cbr":
        # The stored RAR4 fixture needs no external decompressor for metadata or pages.
        monkeypatch.setattr("pullbox.core.rar_backend.configure_rarfile_backend", lambda: None)
        monkeypatch.setattr("pullbox.core.archive.configure_rarfile_backend", lambda: None)
    home = tmp_path.resolve() / "library"
    folder = home / "Test"
    folder.mkdir(parents=True)
    source = home.parent / f"Test 1{suffix}"
    docs = _book(source, "First")
    async with factory.begin() as db:
        root = await _seed_root(db, home)
        series = Series(title="Test", sort_title="test", path=str(folder), library_root=root)
        issue = Issue(series=series, issue_number=1, status=IssueStatus.WANTED)
        db.add(issue)
    file = await _register(factory, root, issue, source, docs)
    comic = Path(file.file_path)
    async with factory.begin() as db:
        selected = await _choose_cover(db, await db.get(LibraryFile, file.id))
    _, _, pid, arc_copy = await _arc((factory, root, series, issue, file, comic, None), "copy")
    async with factory.begin() as db:
        placement = await db.get(StoryArcPlacement, pid)
        (await db.get(Series, series.id)).cover_path = f"/api/v1/series/{series.id}/cover"
        (await db.get(Issue, issue.id)).cover_path = None

    cache = home / ".covers" / str(series.id)
    original = cache / "series.jpg"
    original.parent.mkdir(parents=True, exist_ok=True)
    original.write_bytes(jpeg((800, 1200)))
    sidecar = folder / "series.json"
    sidecar.write_bytes(b'{"name":"Test"}')
    variant = cache / "variants" / f"gcd-{issue.id}-2000-2001-2002.jpg"
    variant.parent.mkdir()
    variant.write_bytes(jpeg((960, 1440)))
    before = _snapshot([source, comic, sidecar, arc_copy, original, variant])
    worker = CoverQueue(factory, remote)
    plan = await worker.rebuild_preview(series.id)
    image = cache / "issue_001.jpg"
    assert {i.path: i.reason for i in plan.repairs} == {
        original: "Rebuild thumbnail",
        image: "Missing",
        variant: "Rebuild thumbnail",
    }
    assert not plan.online_counts and not calls
    assert _snapshot(before) == before
    assert not (cache / "thumbnails").exists()
    assert await worker.enqueue(plan)
    run = (await worker.status(series.id))["job_id"]
    await worker.control(series.id, run, "pause")
    resumed = CoverQueue(factory, remote)
    await resumed.restore_jobs()
    await resumed.drain()
    assert (await resumed.status(series.id))["pending"] == 3 and not calls
    assert not (cache / "thumbnails").exists()
    await resumed.control(series.id, run, "resume")
    await resumed.drain()
    assert (await resumed.status(series.id))["saved"] == 3
    assert not (await resumed.rebuild_preview(series.id)).repairs
    thumb = cache / "thumbnails" / image.name
    assert cover_files.provenance(image) == "comic"
    for path, size in [
        (image, (640, 960)),
        (thumb, (320, 480)),
        (thumb.parent / original.name, (320, 480)),
        (variant.parent / "thumbnails" / variant.name, (320, 480)),
    ]:
        with Image.open(path) as opened:
            assert opened.size == size
            opened.verify()
    after = _snapshot([image, thumb])
    async with factory() as db:
        assert Path((await get_issue_cover(issue.id, None, db, full=True)).path) == image
        assert Path((await get_issue_cover(issue.id, None, db, thumbnail=True)).path) == thumb
        saved = (
            await db.scalars(select(LibraryFile).options(undefer(LibraryFile.original_metadata)))
        ).one()
        assert _reference(saved) == _reference(file)
        assert (await file_variants.review(db, issue.id, file.id)).variant_id == selected
        current = await db.get(Issue, issue.id)
        assert current.status == IssueStatus.OWNED
        assert current.cover_path == f"/api/v1/issues/{issue.id}/cover"
        arc = await db.get(StoryArcPlacement, pid)
        assert (arc.library_file_id, arc.state, arc.source_fingerprint) == (
            file.id,
            placement.state,
            placement.source_fingerprint,
        )
        job = await db.get(UtilityJob, run)
        assert job.state == JobState.COMPLETED and job.completed_items == job.total_items == 3
    assert _snapshot(before) == before and _snapshot(after) == after
    assert calls == ["comic"]


@pytest.mark.parametrize("action", ["cancel", "resume"])
async def test_interrupted_multi_image_job_keeps_completed_work(
    identity_probe_db, tmp_path, monkeypatch, offline, action
):
    _, factory, _ = identity_probe_db
    calls, remote = offline
    monkeypatch.setattr(
        "pullbox.services.cover_resolver.resolve_covers_dir", AsyncMock(return_value=tmp_path)
    )
    async with factory.begin() as db:
        series = Series(title="Two covers", sort_title="two covers")
        db.add(series)
        await db.flush()
        for number in (1, 2, 3):
            issue = Issue(
                series=series,
                issue_number=number,
                status=IssueStatus.SKIPPED if number == 3 else IssueStatus.WANTED,
            )
            db.add(issue)
            await db.flush()
            issue.cover_path = f"/api/v1/issues/{issue.id}/cover"
    sid = series.id
    folder = tmp_path / str(sid)
    folder.mkdir()
    originals = [folder / f"issue_{number:03}.jpg" for number in (1, 2, 3)]
    for i, path in enumerate(originals):
        path.write_bytes(jpeg((600 + i, 960)))
    before = _snapshot(originals)
    thumbs = [folder / "thumbnails" / p.name for p in originals]
    worker = CoverQueue(factory, remote)
    plan = await worker.rebuild_preview(sid)
    assert [i.path for i in plan.repairs] == originals[:2]
    assert plan.excluded_skipped == 1
    assert await worker.enqueue(plan)
    key = (await worker.status(sid))["job_id"]

    class Interrupted(BaseException):
        pass

    # Lose the worker between the first durable checkpoint and the next repair.
    next_item = worker._next

    async def interrupt(*, paused):
        if (await worker.status(sid))["saved"]:
            raise Interrupted
        return await next_item(paused=paused)

    monkeypatch.setattr(worker, "_next", interrupt)
    with pytest.raises(Interrupted):
        await worker.drain()
    assert [p.exists() for p in thumbs] == [True, False, False]
    complete = _snapshot(thumbs[:1])
    restarted = CoverQueue(factory, remote)
    await restarted.restore_jobs()
    await restarted.control(sid, key, "pause")
    await restarted.drain()
    assert (await restarted.status(sid))["pending"] == 1
    await restarted.control(sid, key, action)
    await restarted.drain()
    await restarted.restore_jobs()
    await restarted.drain()
    assert [p.exists() for p in thumbs] == [True, action == "resume", False]
    async with factory() as db:
        job = (await db.scalars(select(UtilityJob))).one()
        assert job.id == key and job.total_items == 2
        assert job.completed_items == (2 if action == "resume" else 1)
        assert job.state == (JobState.COMPLETED if action == "resume" else JobState.CANCELLED)
    assert _snapshot(complete) == complete
    assert _snapshot(before) == before
    assert not calls
    opt_in = await restarted.rebuild_preview(sid, include_skipped=True)
    assert [i.path for i in opt_in.repairs] == originals[2 if action == "resume" else 1 :]
    assert await restarted.enqueue(opt_in)
    await restarted.drain()
    assert not (await restarted.rebuild_preview(sid, include_skipped=True)).repairs
    assert _snapshot(complete) == complete and _snapshot(before) == before
    assert not calls
