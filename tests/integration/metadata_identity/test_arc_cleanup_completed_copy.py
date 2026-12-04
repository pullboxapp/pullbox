"""Reviewed removal of an automatic arc copy and its library original."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.models.import_job import ImportJob, ImportSourceType
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot
from pullbox.models.series import Series
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcPlacement,
    StoryArcResolutionState,
)
from pullbox.models.story_arc_sync import StoryArcSyncWork, StoryArcSyncWorkState
from pullbox.models.user import User
from pullbox.services.story_arc_cleanup import enqueue_reviewed_cleanup, preview_cleanup
from pullbox.services.story_arc_placement_integration import (
    StoryArcPlacementPolicyInput,
    StoryArcPlacementSyncService,
)
from pullbox.services.story_arc_service import StoryArcConflictError
from pullbox.services.story_arc_sync_queue import (
    enqueue_story_arc_sync_work,
    process_story_arc_sync_work,
)
from pullbox.utilities.executors.story_arc_cleanup import StoryArcCleanupExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobState, UtilityJob
from tests.fixtures.metadata_identity_persistence import IdentityProbeDatabase


@pytest.mark.parametrize(
    "case", ["both", "original_only", "other_arc", "import", "unknown", "lease"]
)
async def test_cleanup_after_automatic_copy(
    identity_probe_db: IdentityProbeDatabase, tmp_path: Path, case: str
) -> None:
    _, factory, _ = identity_probe_db
    mgr = JobQueueManager(factory)
    mgr.register_executor("story_arc_cleanup", StoryArcCleanupExecutor)
    path = tmp_path / "Issue 1.cbz"
    path.write_bytes(b"original comic")
    copies = tmp_path / "arc-copies"
    copies.mkdir()
    async with factory.begin() as db:
        root = LibraryRoot(name="Library", path=str(tmp_path))
        series = Series(title="Test comic", sort_title="test comic", library_root=root)
        issue = Issue(series=series, issue_number=1, status=IssueStatus.OWNED)
        actor = User(username="tester", password_hash="unused")
        arc, peer = StoryArc(name="Reviewed"), StoryArc(name="Keep")
        for owner in (arc, peer):
            db.add(
                IssueStoryArc(
                    story_arc=owner,
                    issue=issue,
                    sequence_number=1,
                    source_ordinal=1,
                    resolution_state=StoryArcResolutionState.RESOLVED,
                    sync_eligible=owner is arc or case == "other_arc",
                )
            )
        db.add(actor)
        await db.flush()
        book = LibraryFile(
            library_root=root,
            issue_id=issue.id,
            file_path=str(path),
            file_name=path.name,
            file_format=FileFormat.CBZ,
            file_size=path.stat().st_size,
            file_modified_at=datetime.fromtimestamp(path.stat().st_mtime, UTC),
        )
        db.add(book)
        await db.flush()
        aid, pid, uid, fid, iid, rid = arc.id, peer.id, actor.id, book.id, issue.id, root.id
    for arc_id in [aid, pid] if case == "other_arc" else [aid]:
        async with factory.begin() as db:
            await StoryArcPlacementSyncService().update_policy(
                db,
                arc_id,
                expected_revision=(await db.get(StoryArc, arc_id)).revision,
                proposal=StoryArcPlacementPolicyInput(
                    mode="copy",
                    destination_root=str(copies),
                    target_library_root_id=rid,
                    synchronize=True,
                ),
            )
    async with factory.begin() as db:
        assert await enqueue_story_arc_sync_work(db, await db.get(LibraryFile, fid)) == (
            2 if case == "other_arc" else 1
        )
    result = await process_story_arc_sync_work(session_factory=factory, discover=False)
    assert result.completed == (2 if case == "other_arc" else 1)
    async with factory.begin() as db:
        placements = (
            await db.execute(
                select(StoryArcPlacement, IssueStoryArc.story_arc_id).join(
                    IssueStoryArc, IssueStoryArc.id == StoryArcPlacement.issue_story_arc_id
                )
            )
        ).all()
        own_copy = next(p.id for p, parent in placements if parent == aid)
        paths = [Path(p.placement_path) for p, _ in placements]
        assert all(p.read_bytes() == path.read_bytes() for p in paths)
        work = await db.scalar(
            select(StoryArcSyncWork).where(StoryArcSyncWork.library_file_id == fid)
        )
        assert work.state == StoryArcSyncWorkState.COMPLETED
        if case == "import":
            job = ImportJob(source_type=ImportSourceType.MYLAR3, source_path="/legacy/mylar.db")
            db.add(job)
            await db.flush()
            work.origin_import_job_id = job.id
        elif case == "unknown":
            work.last_result = {**work.last_result, "recovery_required": True}
        elif case == "lease":
            work.claim_token = "still-claimed"
    selected = [] if case == "original_only" else [own_copy]
    async with factory.begin() as db:
        if case != "both":
            reason = "still uses" if case == "original_only" else "arc file work"
            with pytest.raises(StoryArcConflictError, match=reason):
                await preview_cleanup(db, aid, uid, selected, member_ids=[fid])
            assert await db.get(LibraryFile, fid) and await db.get(StoryArc, aid)
            assert all(p.read_bytes() == b"original comic" for p in [path, *paths])
            return
        plan = await preview_cleanup(db, aid, uid, selected, member_ids=[fid])
        assert set(plan["paths"]) == {str(path), str(paths[0])}
        assert plan["shared_arcs"] == [{"id": pid, "name": "Keep"}]
        job = await enqueue_reviewed_cleanup(
            db,
            mgr,
            aid,
            uid,
            "tester",
            selected,
            plan["token"],
            member_ids=[fid],
            allow_shared=True,
        )
        jid = job.id
    await mgr.dispatch_next()
    async with factory() as db:
        assert (await db.get(UtilityJob, jid)).state == JobState.COMPLETED
        assert await db.get(StoryArc, aid) is None and await db.get(StoryArc, pid)
        assert await db.get(LibraryFile, fid) is None
        issue = await db.get(Issue, iid)
        assert issue.status == IssueStatus.SKIPPED and issue.manual_skip
    assert not path.exists() and not paths[0].exists()
