"""Managed arc destinations follow verified changes, including a return to an old generation."""

import hashlib
import os
import shutil
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.models import LibraryFile, LibraryRoot
from pullbox.models.config import SystemConfig
from pullbox.models.library import FileFormat
from pullbox.models.story_arc import StoryArc, StoryArcPlacement, StoryArcPlacementState
from pullbox.models.story_arc_sync import StoryArcSyncWork
from pullbox.services.library_rename_service import _sync_file_record, _sync_folder_records
from pullbox.services.story_arc_placement_integration import (
    StoryArcPlacementPolicyInput,
    StoryArcPlacementSyncService,
)
from pullbox.services.story_arc_service import StoryArcService
from pullbox.services.story_arc_sync_queue import (
    enqueue_story_arc_sync_work,
    process_story_arc_sync_work,
)
from pullbox.services.story_arc_sync_recovery import current_story_arc_sync_work_ids
from pullbox.utilities.base_executor import ItemResult, JobRunSummary
from tests.file_preservation import file_preservation_snapshot
from tests.integration.metadata_identity.test_archive_metadata_publication import seed_archive
from tests.integration.metadata_identity.test_library_paired_conversion import (
    paired_conversion_setting,  # noqa: F401
)
from tests.integration.metadata_identity.test_mass_paired_conversion import execute, prepare_mass


async def setup_arc(factory, tmp_path, source, fid, mode, *, original_name=True):
    trash = tmp_path / "trash"
    trash.mkdir(exist_ok=True)
    async with factory() as db:
        file = await db.get(LibraryFile, fid)
        file.file_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        db.add(SystemConfig(key="utility_trash_folder", value=str(trash)))
        arcs = StoryArcService()
        arc = await arcs.create(db, name="Continuity")
        await arcs.add_membership(db, arc.id, issue_id=file.issue_id, sequence_number=1)
        root = await db.get(LibraryRoot, file.library_root_id)
        dest = Path(root.path) / "arcs"
        dest.mkdir()
        await StoryArcPlacementSyncService().update_policy(
            db,
            arc.id,
            expected_revision=arc.revision,
            proposal=StoryArcPlacementPolicyInput(
                mode="symlink" if mode in {"relative", "absolute"} else mode,
                symlink_style=mode if mode in {"relative", "absolute"} else None,
                target_library_root_id=file.library_root_id,
                destination_root=str(dest),
                file_template="{ReadingOrder:03d} - {OriginalFilename}"
                if original_name
                else "{ReadingOrder:03d} - {Series} {IssueNumber}",
                synchronize=True,
            ),
        )
    return await drain(factory, source, mode)


async def drain(factory, source, mode):
    before = source.read_bytes()
    result = await process_story_arc_sync_work(session_factory=factory)
    async with factory() as db:
        placement = (await db.scalars(select(StoryArcPlacement))).one()
        errors = list(await db.scalars(select(StoryArcSyncWork.last_error_code)))
        assert result.completed == 1, (result, errors)
        assert placement.state == StoryArcPlacementState.CURRENT
        assert placement.mode.value == ("symlink" if mode in {"absolute", "relative"} else mode)
        assert placement.source_fingerprint["sha256"] == hashlib.sha256(before).hexdigest()
        path = Path(placement.placement_path)
    assert path.read_bytes() == before == source.read_bytes()
    if mode in {"relative", "absolute"}:
        assert path.is_symlink() and path.resolve(strict=True) == source
        assert Path(os.readlink(path)).is_absolute() == (mode == "absolute")
    else:
        assert not path.is_symlink() and path.samefile(source) == (mode == "hardlink")
    assert (await process_story_arc_sync_work(session_factory=factory)).claimed == 0
    return path


async def test_queue_preserves_full_width_source_evidence(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    source, fid = await seed_archive(factory, tmp_path)
    await setup_arc(factory, tmp_path, source, fid, "copy")
    # Exercise the DB comparison without allocating a multi-gigabyte archive.
    signature = {"size": 2**32 + 1, "device": 2**35, "inode": 2**54, "mtime_ns": 2**60}
    async with factory.begin() as db:
        file = await db.get(LibraryFile, fid)
        file.file_size = signature["size"]
        file.source_signature = signature
        await db.flush()
        await enqueue_story_arc_sync_work(db, file)
    async with factory.begin() as db:
        file = await db.get(LibraryFile, fid)
        current = current_story_arc_sync_work_ids()
        assert await db.scalar(current) is not None
        for key, value in signature.items():
            file.source_signature = {**signature, key: value + 1}
            await db.flush()
            assert await db.scalar(current) is None, key


@pytest.mark.parametrize("mode", ["copy", "hardlink", "relative", "absolute"])
@pytest.mark.parametrize("folder", [False, True])
async def test_rename_and_rollback(identity_probe_db, tmp_path, mode, folder):
    _, factory, _ = identity_probe_db
    source, fid = await seed_archive(factory, tmp_path)
    library = source.parent / "series"
    library.mkdir()
    original = source.rename(library / source.name)
    async with factory.begin() as db:
        (await db.get(LibraryFile, fid)).file_path = str(original)
    target = await setup_arc(factory, tmp_path, original, fid, mode)
    renamed = (
        original.with_name("Edited.cbz")
        if not folder
        else library.with_name("Moved") / original.name
    )
    for first, last in ((original, renamed), (renamed, original)):
        a, b = (first.parent, last.parent) if folder else (first, last)
        a.rename(b)
        async with factory.begin() as db:
            sync = _sync_folder_records if folder else _sync_file_record
            await sync(db, before_path=str(a), after_path=str(b))
        current = await drain(factory, last, mode)
        assert current.name == "001 - " + last.name
        assert current == target or not os.path.lexists(target)
        target = current


@pytest.mark.usefixtures("paired_conversion_setting")
@pytest.mark.parametrize("mode", ["copy", "hardlink", "relative", "absolute"])
@pytest.mark.parametrize("fmt", [FileFormat.CBZ, FileFormat.CBR])
async def test_mass_convert_and_rollback(identity_probe_db, tmp_path, mode, fmt):
    if fmt is FileFormat.CBR and not shutil.which("unrar"):
        pytest.skip("Native UnRAR required in Docker")
    _, factory, _ = identity_probe_db
    executor, config, context, item, source, fid, _, _ = await prepare_mass(factory, tmp_path, fmt)
    original = source.read_bytes()
    first = await setup_arc(factory, tmp_path, source, fid, mode)
    async with factory() as db:
        context = await executor.build_job_context(db, config)
    result = await execute(executor, config, context, item)
    assert result.result is ItemResult.COMPLETED, result.error_message
    output = Path(result.after_state["path"])
    async with factory.begin() as db:
        await executor.apply_item_result(db, None, item, result, config, context, JobRunSummary())
    second = await drain(factory, output, mode)
    assert second == first.with_suffix(".cbz")
    if first != second:
        assert not os.path.lexists(first)
    rollback = {
        "id": item["id"],
        "file_path": str(output),
        "before_state": result.before_state,
        "after_state": result.after_state,
    }
    restored = executor.rollback_item(rollback, config)
    assert restored.result is ItemResult.COMPLETED, restored.error_message
    async with factory.begin() as db:
        await executor.apply_rollback_result(db, rollback, restored)
    assert source.read_bytes() == original
    assert await drain(factory, source, mode) == first
    if first != second:
        assert not os.path.lexists(second)


@pytest.mark.parametrize("mode", ["copy", "hardlink", "relative"])
async def test_two_renames_before_discovery(identity_probe_db, tmp_path, mode):
    _, factory, _ = identity_probe_db
    source, fid = await seed_archive(factory, tmp_path)
    first = await setup_arc(factory, tmp_path, source, fid, mode)
    for name in ("middle.cbz", "last.cbz"):
        moved = source.rename(source.with_name(name))
        async with factory.begin() as db:
            await _sync_file_record(db, before_path=str(source), after_path=str(moved))
        source = moved
    assert await drain(factory, source, mode) == first.with_name("001 - last.cbz")
    assert not os.path.lexists(first)
    assert not os.path.lexists(first.with_name("001 - middle.cbz"))


@pytest.mark.parametrize("hazard", ["edited", "collision", "retargeted", "source", "kept", "trash"])
async def test_rename_never_adopts_unverified_entries(identity_probe_db, tmp_path, hazard):
    _, factory, _ = identity_probe_db
    source, fid = await seed_archive(factory, tmp_path)
    mode = "absolute" if hazard == "retargeted" else "copy"
    old = await setup_arc(factory, tmp_path, source, fid, mode)
    moved = source.rename(source.with_name("Moved.cbz"))
    new = old.with_name("001 - Moved.cbz")
    if hazard == "edited":
        old.write_bytes(b"manual edit")
    elif hazard == "collision":
        new.write_bytes(b"other file")
    elif hazard == "retargeted":
        old.unlink()
        old.symlink_to(moved)
    elif hazard == "source":
        moved.write_bytes(b"x" * moved.stat().st_size)
    async with factory.begin() as db:
        if hazard == "kept":
            row = await db.scalar(select(StoryArcPlacement))
            row.last_result = {**row.last_result, "outcome": "kept_after_review"}
        elif hazard == "trash":
            await db.delete(
                await db.scalar(
                    select(SystemConfig).where(SystemConfig.key == "utility_trash_folder")
                )
            )
        await _sync_file_record(db, before_path=str(source), after_path=str(moved))

    def snapshot():
        # Read access may advance atime. For a symlink, check the entry as well as its target.
        link = None
        if old.is_symlink():
            entry = old.lstat()
            link = (
                os.readlink(old),
                entry.st_dev,
                entry.st_ino,
                entry.st_mtime_ns,
                entry.st_ctime_ns,
            )
        return link, file_preservation_snapshot(old), file_preservation_snapshot(moved)

    before = snapshot()
    result = await process_story_arc_sync_work(session_factory=factory)
    assert result.completed == 0 and result.claimed == 1
    assert before == snapshot()
    if hazard == "collision":
        assert new.read_bytes() == b"other file"
        new.rename(new.with_name("reserved.cbz"))
        async with factory() as db:
            retry = await StoryArcPlacementSyncService().retry_placement(
                db,
                await db.scalar(select(StoryArc.id)),
                await db.scalar(select(StoryArcPlacement.id)),
            )
            assert retry.outcome == "source_updated"
        assert new.read_bytes() == moved.read_bytes() and not old.exists()
    else:
        assert not os.path.lexists(new)


@pytest.mark.parametrize("mode", ["copy", "hardlink"])
async def test_no_replacement_or_trash_needed_for_stable_name(identity_probe_db, tmp_path, mode):
    _, factory, _ = identity_probe_db
    source, fid = await seed_archive(factory, tmp_path)
    old = await setup_arc(factory, tmp_path, source, fid, mode, original_name=False)
    stamp = old.stat()
    moved = source.rename(source.with_name("New.cbz"))
    async with factory.begin() as db:
        await db.delete(
            await db.scalar(select(SystemConfig).where(SystemConfig.key == "utility_trash_folder"))
        )
        await _sync_file_record(db, before_path=str(source), after_path=str(moved))
    assert await drain(factory, moved, mode) == old
    assert old.stat().st_ino == stamp.st_ino and old.stat().st_mtime_ns == stamp.st_mtime_ns


async def test_failed_same_name_publish_restores_old_entry(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    source, fid = await seed_archive(factory, tmp_path)
    old = await setup_arc(factory, tmp_path, source, fid, "relative", original_name=False)
    prior = os.readlink(old), old.lstat().st_ino
    moved = source.rename(source.with_name("Changed.cbz"))
    async with factory.begin() as db:
        await _sync_file_record(db, before_path=str(source), after_path=str(moved))
    link = os.link
    failed = False

    def refuse_once(src, dst, **kwargs):
        nonlocal failed
        if not failed and dst == old.name:
            failed = True
            raise OSError("interrupted publication")
        return link(src, dst, **kwargs)

    monkeypatch.setattr(os, "link", refuse_once)
    result = await process_story_arc_sync_work(session_factory=factory)
    assert failed and result.completed == 0
    assert (os.readlink(old), old.lstat().st_ino) == prior
    assert list(old.parent.iterdir()) == [old]
    assert moved.is_file()
    async with factory() as db:
        retry = await StoryArcPlacementSyncService().retry_placement(
            db, await db.scalar(select(StoryArc.id)), await db.scalar(select(StoryArcPlacement.id))
        )
        assert retry.outcome == "source_updated"
    assert old.resolve(strict=True) == moved
