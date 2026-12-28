"""Qualify deletion, restart, Trash and reacquisition as a single file lifecycle."""

import hashlib
from base64 import b64decode
from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.core.file_ops import register_library_file
from pullbox.models import Issue, IssueCoverRecovery, LibraryFile, Series, SystemConfig
from pullbox.models.issue import IssueStatus
from pullbox.models.library import MatchConfidence
from pullbox.models.library_removal import LibraryRemoval
from pullbox.models.story_arc import IssueStoryArc, StoryArcPlacement, StoryArcPlacementState
from pullbox.services import deletion_recovery, file_variants
from pullbox.services.library_removal import recover_library_removals
from pullbox.services.library_trash_cleanup import cleanup_trash
from pullbox.services.story_arc_placement_integration import StoryArcPlacementSyncService
from pullbox.services.story_arc_sync_queue import process_story_arc_sync_work
from pullbox.services.story_arc_sync_recovery import (
    finish_changed_copy_work,
    load_story_arc_file_sync_status,
)
from tests.integration.metadata_identity.test_clean_library_qualification import _choose_cover
from tests.integration.metadata_identity.test_file_reacquisition import _arc
from tests.integration.metadata_identity.test_library_disposal import _delete
from tests.unit.test_library_artwork import jpeg
from tests.unit.test_library_delete_service import _seed_root
from tests.unit.test_nonzip_metadata_writing import nonzip_archive


def _book(path, title):
    # Keep the same page and file sizes even when an edition's metadata differs.
    documents = {
        "ComicInfo.xml": f"<ComicInfo><Title>{title}</Title></ComicInfo>".encode(),
        "MetronInfo.xml": f"<MetronInfo><Title>{title}</Title></MetronInfo>".encode(),
    }
    entries = [("001.jpg", jpeg()), ("002.jpg", jpeg()), *documents.items()]
    if path.suffix == ".cbr":
        nonzip_archive(path, entries)
    else:
        with ZipFile(path, "w") as archive:
            for name, data in entries:
                archive.writestr(name, data)
    return documents


async def _register(factory, root, issue, source, documents):
    async with factory.begin() as db:
        file = await register_library_file(
            db,
            source,
            await db.get(Issue, issue.id),
            MatchConfidence.HIGH,
            library_root_id=root.id,
            transfer_method="copy",
            rename=False,
            normalize_to_cbz=False,
            update_embedded_comicinfo_from_match=False,
        )
        assert file.page_count == 2
        assert file.file_hash == hashlib.sha256(source.read_bytes()).hexdigest()
        assert {name: b64decode(raw) for name, raw in file.original_metadata.items()} == documents
        assert Path(file.file_path).read_bytes() == source.read_bytes()
        return file


async def _delete_then_restart(library, via, monkeypatch, *, rollback):
    factory, _, _, _, _, path, _ = library
    # Skip transaction-end cleanup to exercise startup with only the durable journal.
    with monkeypatch.context() as patch:
        patch.setattr(deletion_recovery, "_finish", lambda pending: None)
        async with factory() as db:
            await _delete(db, library, via)
            if rollback:
                await db.rollback()
            else:
                await db.commit()
    assert not path.exists()
    async with factory() as db:
        assert await recover_library_removals(db) == int(rollback)
        assert await recover_library_removals(db) == 0
        receipt = (await db.scalars(select(LibraryRemoval))).one()
        assert not receipt.active and receipt.workspace_cleaned


@pytest.mark.parametrize("suffix", [".cbz", ".cbr"])
@pytest.mark.parametrize("via,monitored", [("issue", True), ("browser", False)])
@pytest.mark.parametrize("outcome", ["rollback", "identical", "keep", "replace"])
async def test_managed_archive_lifecycle(
    identity_probe_db, tmp_path, monkeypatch, suffix, via, monitored, outcome
):
    _, factory, _ = identity_probe_db
    home = tmp_path.resolve() / "library"
    folder = home / "Test"
    folder.mkdir(parents=True)
    trash = home / ".trash"
    source = tmp_path / f"Test 1{suffix}"
    if suffix == ".cbr":
        # The fixture is a stored RAR4. It does not require an external decompressor.
        monkeypatch.setattr("pullbox.core.rar_backend.configure_rarfile_backend", lambda: None)
        monkeypatch.setattr("pullbox.core.archive.configure_rarfile_backend", lambda: None)
    documents = _book(source, "First")
    original = source.read_bytes()
    async with factory.begin() as db:
        root = await _seed_root(db, home)
        series = Series(
            title="Test",
            sort_title="test",
            path=str(folder),
            library_root=root,
            monitored=monitored,
        )
        issue = Issue(series=series, issue_number=1, status=IssueStatus.WANTED)
        db.add_all([issue, SystemConfig(key="utility_trash_folder", value=str(trash))])
    file = await _register(factory, root, issue, source, documents)
    path = Path(file.file_path)
    library = factory, root, series, issue, file, path, trash
    aid, mid, pid, artifact = await _arc(library, "copy")
    old_inode = artifact.stat().st_ino
    async with factory.begin() as db:
        selected = await _choose_cover(db, await db.get(LibraryFile, file.id))

    rollback = outcome == "rollback"
    await _delete_then_restart(library, via, monkeypatch, rollback=rollback)
    assert artifact.read_bytes() == original
    async with factory() as db:
        placement = await db.get(StoryArcPlacement, pid)
        if rollback:
            assert path.read_bytes() == original and not list(trash.rglob(path.name))
            assert placement.state == StoryArcPlacementState.CURRENT
            assert (await file_variants.review(db, issue.id, file.id)).variant_id == selected
            assert await db.scalar(select(IssueCoverRecovery)) is None
            return
        assert placement.state == StoryArcPlacementState.MISSING
        expected = IssueStatus.WANTED if monitored else IssueStatus.SKIPPED
        assert (await db.get(Issue, issue.id)).status == expected
        assert await db.get(LibraryFile, file.id) is None
        assert await db.scalar(select(IssueCoverRecovery.variant_id)) == selected

    async with factory() as db:
        await cleanup_trash(db, trash, retention_days=30)
        assert [p.read_bytes() for p in trash.rglob(path.name)] == [original]
        await cleanup_trash(db, trash)
        assert not list(trash.rglob(path.name))
    changed = outcome != "identical"
    if changed:
        documents = _book(source, "Other")
        assert source.stat().st_size == len(original) and source.read_bytes() != original
    else:
        source = source.rename(tmp_path / f"Returned{suffix}")
    new = await _register(factory, root, issue, source, documents)
    result = await process_story_arc_sync_work(session_factory=factory)
    assert (result.completed, result.failed) == (int(not changed), int(changed))
    assert artifact.stat().st_ino == old_inode and artifact.read_bytes() == original

    async with factory() as db:
        assert await db.scalar(select(IssueCoverRecovery)) is None
        choice = await file_variants.review(db, issue.id, new.id)
        assert choice.status == ("unidentified" if changed else "manual")
        assert choice.variant_id == (None if changed else selected)
        status = await load_story_arc_file_sync_status(db, aid)
        assert status.review_count == status.changed_count == int(changed)
        if changed:
            sync = StoryArcPlacementSyncService()
            preview = await sync.preview_changed_copy(db, aid, mid)
            assert artifact.read_bytes() == original
            keep = outcome == "keep"
            await sync.resolve_changed_copy(db, aid, mid, preview.token, keep=keep)
            await finish_changed_copy_work(db, aid, status.changed_copies[0].work_id, kept=keep)
    async with factory() as db:
        member = await db.get(IssueStoryArc, mid)
        assert member.issue_id == issue.id and member.sequence_number == 5
        assert (await db.get(Issue, issue.id)).status == IssueStatus.OWNED
        assert (await db.get(StoryArcPlacement, pid)).library_file_id == new.id
        status = await load_story_arc_file_sync_status(db, aid)
        assert status.completed == 1 and status.failed == status.review_count == 0
    assert (await process_story_arc_sync_work(session_factory=factory)).claimed == 0
    assert Path(new.file_path).read_bytes() == source.read_bytes()
    assert artifact.read_bytes() == (source.read_bytes() if outcome == "replace" else original)
    assert [p.read_bytes() for p in trash.rglob(artifact.name)] == (
        [original] if outcome == "replace" else []
    )
