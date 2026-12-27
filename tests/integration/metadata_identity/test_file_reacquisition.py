"""Deletion releases ownership, not chapter membership or the user's verified cover choice."""

from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.core.file_ops import register_library_file
from pullbox.models import Issue, LibraryFile, SystemConfig
from pullbox.models.issue import IssueStatus
from pullbox.models.library import MatchConfidence
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcPlacement,
    StoryArcPlacementState,
    StoryArcResolutionState,
    StoryArcSourceKind,
)
from pullbox.services import file_variants
from pullbox.services.story_arc_placement_integration import (
    StoryArcPlacementPolicyInput,
    StoryArcPlacementSyncService,
)
from pullbox.services.story_arc_sync_queue import (
    enqueue_story_arc_sync_work,
    process_story_arc_sync_work,
)
from pullbox.services.story_arc_sync_recovery import load_story_arc_file_sync_status
from tests.integration.metadata_identity.test_clean_library_qualification import _choose_cover
from tests.integration.metadata_identity.test_library_disposal import _delete
from tests.integration.metadata_identity.test_library_disposal import library as library


async def _arc(library, mode):
    factory, root, _, issue, file, path, _ = library
    dest = Path(root.path) / "arcs"
    dest.mkdir()
    async with factory.begin() as db:
        db.add(SystemConfig(key="comics_directory", value=root.path))
        arc = StoryArc(name="Arc", source_kind=StoryArcSourceKind.PULLBOX)
        member = IssueStoryArc(
            story_arc=arc,
            issue_id=issue.id,
            sequence_number=5,
            source_ordinal=1,
            resolution_state=StoryArcResolutionState.RESOLVED,
            source_kind=StoryArcSourceKind.PULLBOX,
        )
        db.add(member)
    style = mode if mode in ("relative", "absolute") else None
    async with factory() as db:
        await StoryArcPlacementSyncService().update_policy(
            db,
            arc.id,
            expected_revision=1,
            proposal=StoryArcPlacementPolicyInput(
                mode="symlink" if style else mode,
                symlink_style=style,
                target_library_root_id=root.id,
                destination_root=str(dest),
                folder_template="{StoryArc}",
                file_template="{ReadingOrder:03d} - {Series} {IssueNumber}",
                synchronize=True,
            ),
        )
    async with factory.begin() as db:
        await enqueue_story_arc_sync_work(db, await db.get(LibraryFile, file.id))
    assert (await process_story_arc_sync_work(session_factory=factory)).completed == 1
    async with factory() as db:
        placement = await db.scalar(select(StoryArcPlacement))
        artifact = Path(placement.placement_path)
        assert artifact.read_bytes() == path.read_bytes()
        return arc.id, member.id, placement.id, artifact


async def _acquire(library, *, data=b"saved", name="Issue.cbz"):
    factory, root, _, issue, _, path, _ = library
    source = path.parents[2] / name
    source.write_bytes(data)
    async with factory.begin() as db:
        registered = await register_library_file(
            db,
            source,
            await db.get(Issue, issue.id),
            MatchConfidence.HIGH,
            rename=False,
            library_root_id=root.id,
            transfer_method="copy",
            normalize_to_cbz=False,
            update_embedded_comicinfo_from_match=False,
        )
        # Registration must not expire the deferred original XML evidence.
        assert registered.original_metadata is None
        return registered


@pytest.mark.parametrize("mode", ["copy", "hardlink", "relative", "absolute"])
@pytest.mark.parametrize("via,new_name", [("issue", "Issue.cbz"), ("browser", "New.cbz")])
async def test_reacquire_verified_source(library, mode, via, new_name):
    factory, _, _, issue, _, path, _ = library
    aid, mid, pid, artifact = await _arc(library, mode)
    stamp = artifact.lstat()
    async with factory.begin() as db:
        await _delete(db, library, via)
    async with factory() as db:
        placement = await db.get(StoryArcPlacement, pid)
        assert placement.state is StoryArcPlacementState.MISSING
        assert placement.library_file_id is None
        assert not path.exists() and artifact.lstat().st_ino == stamp.st_ino
        member = await db.get(IssueStoryArc, mid)
        assert member.issue_id == issue.id and member.sequence_number == 5
        assert member.sync_eligible and member.resolution_state is StoryArcResolutionState.RESOLVED
    new = await _acquire(library, name=new_name)
    outcome = await process_story_arc_sync_work(session_factory=factory)
    assert (outcome.completed, outcome.failed) == (1, 0)
    assert artifact.read_bytes() == b"saved"
    if mode == "copy":
        assert (
            artifact.stat().st_ino == stamp.st_ino
            and artifact.stat().st_mtime_ns == stamp.st_mtime_ns
        )
    else:
        assert artifact.samefile(new.file_path)
    async with factory() as db:
        placement = await db.get(StoryArcPlacement, pid)
        assert placement.state is StoryArcPlacementState.CURRENT
        assert placement.library_file_id == new.id
        assert (await db.get(Issue, issue.id)).status is IssueStatus.OWNED
        status = await load_story_arc_file_sync_status(db, aid)
        assert (status.completed, status.review_count) == (1, 0)
    assert (await process_story_arc_sync_work(session_factory=factory)).claimed == 0


@pytest.mark.parametrize("change", ["archive", "artifact", "redirect", "policy"])
async def test_changed_placement_is_not_overwritten(library, change):
    factory = library[0]
    aid, _, _, artifact = await _arc(library, "relative" if change == "redirect" else "copy")
    async with factory.begin() as db:
        await _delete(db, library, "issue")
    if change == "artifact":
        artifact.write_bytes(b"personal edits")
    if change == "redirect":
        artifact.unlink()
        artifact.symlink_to("different.cbz")
    if change == "policy":
        async with factory.begin() as db:
            (await db.get(StoryArc, aid)).revision += 1
    new = await _acquire(library, data=b"different" if change == "archive" else b"saved")
    assert (await process_story_arc_sync_work(session_factory=factory)).failed == 1
    assert Path(new.file_path).read_bytes() == (b"different" if change == "archive" else b"saved")
    if change == "redirect":
        assert str(artifact.readlink()) == "different.cbz"
    else:
        assert artifact.read_bytes() == (b"personal edits" if change == "artifact" else b"saved")
    async with factory() as db:
        status = await load_story_arc_file_sync_status(db, aid)
        assert status.review_count == 1
        if change == "archive":
            assert status.changed_count == 1


@pytest.mark.parametrize("change", ["same", "different", "removed"])
async def test_manual_cover_requires_same_bytes_and_live_variant(library, change):
    from pullbox.models import IssueVariant

    factory, root, _, issue, file, _, _ = library
    async with factory.begin() as db:
        db.add(SystemConfig(key="comics_directory", value=root.path))
        vid = await _choose_cover(db, await db.get(LibraryFile, file.id))
    async with factory.begin() as db:
        await _delete(db, library, "browser")
    if change == "removed":
        async with factory.begin() as db:
            await db.delete(await db.get(IssueVariant, vid))
    new = await _acquire(
        library, data=b"other" if change == "different" else b"saved", name="new.cbz"
    )
    async with factory() as db:
        view = await file_variants.review(db, issue.id, new.id)
        if change == "same":
            assert view.status == "manual" and view.variant_id == vid
        else:
            assert not view or view.status == "unidentified"


async def test_rollback_retains_original_placement_and_choice(library):
    from pullbox.models import IssueCoverRecovery

    factory, _, _, issue, file, path, _ = library
    _, _, pid, artifact = await _arc(library, "copy")
    async with factory.begin() as db:
        vid = await _choose_cover(db, await db.get(LibraryFile, file.id))
    async with factory() as db:
        await _delete(db, library, "issue")
        await db.rollback()
    async with factory() as db:
        placement = await db.get(StoryArcPlacement, pid)
        assert placement.state == StoryArcPlacementState.CURRENT
        assert placement.library_file_id == file.id
        assert "detached_source" not in placement.last_result
        assert await db.scalar(select(IssueCoverRecovery)) is None
        assert (await file_variants.review(db, issue.id, file.id)).variant_id == vid
        assert artifact.read_bytes() == path.read_bytes() == b"saved"


async def test_receipt_expires_after_first_different_file(library):
    factory, root, _, issue, file, _, _ = library
    async with factory.begin() as db:
        db.add(SystemConfig(key="comics_directory", value=root.path))
        await _choose_cover(db, await db.get(LibraryFile, file.id))
    async with factory.begin() as db:
        await _delete(db, library, "issue")
    await _acquire(library, data=b"other")
    async with factory.begin() as db:
        await _delete(db, library, "issue")
    new = await _acquire(library, name="back.cbz")
    async with factory() as db:
        assert (await file_variants.review(db, issue.id, new.id)).status == "unidentified"


async def test_lost_enqueue_can_rediscover_reacquisition(library, monkeypatch):
    from pullbox.services import story_arc_sync_queue

    factory = library[0]
    _, _, pid, artifact = await _arc(library, "hardlink")
    async with factory.begin() as db:
        await _delete(db, library, "issue")

    async def fail(*args):
        raise RuntimeError("simulate unavailable outbox")

    with monkeypatch.context() as patch:
        patch.setattr(story_arc_sync_queue, "enqueue_story_arc_sync_work", fail)
        new = await _acquire(library)
    assert (await process_story_arc_sync_work(session_factory=factory)).completed == 1
    async with factory() as db:
        assert (await db.get(StoryArcPlacement, pid)).library_file_id == new.id
    assert artifact.samefile(new.file_path)


@pytest.mark.parametrize("mode", ["copy", "hardlink", "relative", "absolute"])
async def test_second_reacquisition_before_worker_uses_original_path(library, mode):
    factory, _, _, issue, file, _, _ = library
    _, _, pid, artifact = await _arc(library, mode)
    async with factory.begin() as db:
        vid = await _choose_cover(db, await db.get(LibraryFile, file.id))
    for filename in ("intermediate.cbz", "final.cbz"):
        async with factory.begin() as db:
            await _delete(db, library, "issue")
        new = await _acquire(library, name=filename)
        async with factory() as db:
            assert (await file_variants.review(db, issue.id, new.id)).variant_id == vid
    assert (await process_story_arc_sync_work(session_factory=factory)).completed == 1
    assert artifact.read_bytes() == b"saved"
    if mode != "copy":
        assert artifact.samefile(new.file_path)
    async with factory() as db:
        assert (await db.get(StoryArcPlacement, pid)).library_file_id == new.id


@pytest.mark.parametrize("blocker", ["running", "import", "trash"])
async def test_reacquisition_does_not_erase_active_or_recovery_work(library, blocker):
    from pullbox.core.exceptions import ValidationError
    from pullbox.models.story_arc_sync import StoryArcSyncWork, StoryArcSyncWorkState

    factory, _, _, _, file, path, _ = library
    _, _, pid, artifact = await _arc(library, "copy")
    async with factory.begin() as db:
        work = await db.scalar(select(StoryArcSyncWork))
        if blocker == "running":
            work.state = StoryArcSyncWorkState.RUNNING
            work.claim_token = "active"
        elif blocker == "import":
            from pullbox.models.import_job import ImportJob, ImportSourceType

            job = ImportJob(source_path="/fixture", source_type=ImportSourceType.MYLAR3)
            db.add(job)
            await db.flush()
            work.origin_import_job_id = job.id
        else:
            row = await db.get(StoryArcPlacement, pid)
            row.last_result = {**row.last_result, "trash_receipt": "pending"}
    async with factory() as db:
        with pytest.raises(ValidationError, match="Story Arc"):
            await _delete(db, library, "issue")
        await db.rollback()
    async with factory() as db:
        assert await db.get(LibraryFile, file.id)
        assert await db.scalar(select(StoryArcSyncWork))
    assert path.read_bytes() == artifact.read_bytes() == b"saved"
