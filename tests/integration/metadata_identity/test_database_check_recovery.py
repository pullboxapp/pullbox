"""Exercise Database Check recovery through the queue without mutating source bytes."""

import pytest
from sqlalchemy import select
from sqlalchemy.orm import undefer

from pullbox.models import Issue, IssueCoverRecovery, LibraryFile, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.story_arc import StoryArcPlacement, StoryArcPlacementState
from pullbox.services import file_variants
from pullbox.services.story_arc_sync_queue import process_story_arc_sync_work
from pullbox.utilities.executors.db_check_cleanup import DBCheckCleanupExecutor
from pullbox.utilities.executors.rollback_executor import RollbackExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobState, UtilityJob
from pullbox.utilities.router import db_check_preview
from pullbox.utilities.schemas import DBCheckPreviewRequest
from tests.integration.metadata_identity.test_clean_library_qualification import _choose_cover
from tests.integration.metadata_identity.test_database_check import _change, _preview
from tests.integration.metadata_identity.test_file_reacquisition import _arc
from tests.integration.metadata_identity.test_rescan_identity import _comic, _owned
from tests.integration.metadata_identity.test_rescan_ownership import ID, _folder


async def _job(factory, config=None, *, undo=None, failed=False):
    queue = JobQueueManager(factory)
    queue.register_executor("db_check_cleanup", DBCheckCleanupExecutor)
    queue.register_executor("rollback", RollbackExecutor)
    async with factory.begin() as db:
        if undo:
            job = await queue.queue_rollback_job(db, undo)
        else:
            job = await queue.create_job(db, "db_check_cleanup", "Database Check", config)
    await queue.dispatch_next()
    async with factory() as db:
        result = await db.get(UtilityJob, job.id)
        assert result.state == (JobState.FAILED if failed else JobState.COMPLETED), (
            result.error_message
        )
        if undo:
            assert (await db.get(UtilityJob, undo)).state == (
                JobState.COMPLETED if failed else JobState.ROLLED_BACK
            )
        return result


async def _seed(factory, temp, mode="monitored"):
    async with factory() as db:
        root, series, issue, folder = await _folder(db, temp)
        series.monitored = mode != "unmonitored"
        issue.manual_skip = mode == "skip"
        path = _comic(folder, "Harbor Lights 003.cbz", mi=ID)
        file = _owned(root, issue, path)
        file.page_count = 71
        file.original_metadata = {"ComicInfo.xml": "YQ=="}
        db.add(file)
        await db.commit()
    return root, series, issue, file, path


@pytest.mark.parametrize("mode", ["monitored", "skip", "unmonitored"])
async def test_explicit_removal_and_verified_restore(identity_probe_db, tmp_path, mode):
    _, factory, _ = identity_probe_db
    root, series, issue, file, path = await _seed(factory, tmp_path, mode)
    async with factory.begin() as db:
        chosen = await _choose_cover(db, await db.get(LibraryFile, file.id))
    arc = await _arc((factory, root, series, issue, file, path, None), "copy")
    original = path.read_bytes()
    path.unlink()
    expected = IssueStatus.WANTED if mode == "monitored" else IssueStatus.SKIPPED
    async with factory() as db:
        preview = await db_check_preview(
            DBCheckPreviewRequest(checks=["orphans"], library_root=root.path), None, db
        )
        (row,) = preview.findings
        assert row.suggested_action == "skip" and "remove" in row.allowed_actions
        assert expected.value.lower() in row.description.lower()
    config = await _preview(factory, root, "orphans")
    (action,) = config["actions"]
    # Filesystem identities must survive JSON.parse + JSON.stringify in the browser.
    assert all(isinstance(value, str) for value in action["context"]["parent"])
    action["operation"] = "remove"
    job = await _job(factory, config)
    assert not job.warning_count
    async with factory() as db:
        assert await db.get(LibraryFile, file.id) is None
        assert (await db.get(Issue, issue.id)).status == expected
        assert await db.scalar(select(IssueCoverRecovery.variant_id)) == chosen
        placement = await db.get(StoryArcPlacement, arc[2])
        assert placement.state == StoryArcPlacementState.MISSING
        assert placement.library_file_id is None
    assert arc[3].read_bytes() == original
    await _job(factory, undo=job.id, failed=True)
    assert not path.exists()
    path.write_bytes(original)
    _change(path)
    await _job(factory, undo=job.id, failed=True)
    async with factory() as db:
        assert await db.get(LibraryFile, file.id) is None
        assert (await db.get(Issue, issue.id)).status == expected
    path.write_bytes(original)
    await _job(factory, undo=job.id)
    async with factory() as db:
        saved = await db.get(LibraryFile, file.id, options=[undefer(LibraryFile.original_metadata)])
        assert saved.original_metadata == file.original_metadata
        assert saved.page_count == 71 and saved.file_hash == file.file_hash
        assert saved.naming_snapshot == file.naming_snapshot and saved.issue_id == issue.id
        assert (await db.get(Issue, issue.id)).status == IssueStatus.OWNED
        assert (await file_variants.review(db, issue.id, file.id)).variant_id == chosen
        assert await db.scalar(select(IssueCoverRecovery)) is None
        assert (await db.get(StoryArcPlacement, arc[2])).library_file_id == file.id
    assert (await process_story_arc_sync_work(session_factory=factory)).completed == 1
    assert path.read_bytes() == arc[3].read_bytes() == original


@pytest.mark.parametrize(
    "mode", ["returned", "folder", "moved", "no_digest", "skip", "copy", "forged"]
)
async def test_stale_or_ambiguous_removal_never_changes_ownership(
    identity_probe_db, tmp_path, mode
):
    _, factory, _ = identity_probe_db
    root, _, issue, file, path = await _seed(factory, tmp_path)
    original = path.read_bytes()
    path.unlink()
    config = await _preview(factory, root, "orphans")
    (action,) = config["actions"]
    action["operation"] = "remove"
    if mode == "returned":
        path.write_bytes(original)
    elif mode == "folder":
        path.parent.rmdir()
    elif mode == "moved":
        path.with_name("moved.cbz").write_bytes(original)
    elif mode == "forged":
        action["context"]["issue_id"] = 999
    else:
        async with factory.begin() as db:
            if mode == "no_digest":
                row = await db.get(LibraryFile, file.id)
                row.file_hash = None
                row.source_signature = {}
            elif mode == "skip":
                (await db.get(Issue, issue.id)).manual_skip = True
            else:
                extra = _owned(
                    root, await db.get(Issue, issue.id), _comic(path.parent, "second.cbz")
                )
                extra.issue_id = None
                extra.copy_issue_id = issue.id
                extra.storage_mode = LibraryFileStorageMode.REFERENCED
                db.add(extra)
    job = await _job(factory, config)
    assert job.warning_count == 1
    async with factory() as db:
        with pytest.raises(ValueError, match="recovery record"):
            await JobQueueManager(factory).queue_rollback_job(db, job.id)
    async with factory() as db:
        assert (await db.get(LibraryFile, file.id)).issue_id == issue.id
        assert (await db.get(Issue, issue.id)).status == IssueStatus.OWNED


@pytest.mark.parametrize("mode", ["add", "reindex", "file", "folder"])
async def test_rollback_only_verified_unchanged_records(identity_probe_db, tmp_path, mode):
    _, factory, _ = identity_probe_db
    if mode == "add":
        async with factory() as db:
            root, series, issue, folder = await _folder(db, tmp_path)
            path = _comic(folder, "Harbor Lights 003.cbz", mi=ID)
            issue.status = IssueStatus.WANTED
            await db.commit()
    else:
        root, series, issue, file, path = await _seed(factory, tmp_path)
    original = path.read_bytes()
    moved = path
    if mode == "file":
        moved = path.rename(path.with_name("moved.cbz"))
    if mode == "folder":
        moved = path.parent.rename(path.parent.with_name("renamed")) / path.name
    config = await _preview(factory, root, "reindex" if mode == "reindex" else "orphans stale")
    assert len(config["actions"]) == 1
    job = await _job(factory, config)
    assert not job.warning_count
    if moved != path:
        await _job(factory, undo=job.id, failed=True)
        assert not path.exists() and moved.read_bytes() == original
        path.parent.mkdir(exist_ok=True)
        moved.rename(path)
        if mode == "folder":
            moved.parent.rmdir()
    else:
        _change(path)
        await _job(factory, undo=job.id, failed=True)
        path.write_bytes(original)
    await _job(factory, undo=job.id)
    async with factory() as db:
        row = await db.scalar(select(LibraryFile))
        if mode == "add":
            assert row is None
            assert (await db.get(Issue, issue.id)).status == IssueStatus.WANTED
        else:
            assert row.id == file.id and row.file_hash == file.file_hash
            assert row.file_path == str(path) and row.page_count == 71
            assert (await db.get(Series, series.id)).path == str(path.parent)
    assert path.read_bytes() == original


async def test_retry_undo_only_processes_unrestored_registrations(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    root, series, issue, file, first = await _seed(factory, tmp_path)
    async with factory.begin() as db:
        other = Issue(series_id=series.id, issue_number=4, issue_number_text="4")
        db.add(other)
        await db.flush()
        second = _comic(first.parent, "Harbor Lights 004.cbz", ci="<Number>4</Number>")
        db.add(_owned(root, other, second))
    originals = [first.read_bytes(), second.read_bytes()]
    first.unlink()
    second.unlink()
    config = await _preview(factory, root, "orphans")
    assert len(config["actions"]) == 2
    for action in config["actions"]:
        action["operation"] = "remove"
    parent = await _job(factory, config)
    assert not parent.warning_count
    first.write_bytes(originals[0])
    partial = await _job(factory, undo=parent.id, failed=True)
    assert partial.completed_items == partial.failed_items == 1
    async with factory.begin() as db:
        assert (await db.get(Issue, issue.id)).status == IssueStatus.OWNED
        assert (await db.get(Issue, other.id)).status == IssueStatus.WANTED
        (await db.get(LibraryFile, file.id)).page_count = 72
    second.write_bytes(originals[1])
    retried = await _job(factory, undo=parent.id)
    assert retried.total_items == retried.completed_items == 1
    async with factory() as db:
        assert (await db.get(Issue, other.id)).status == IssueStatus.OWNED
        assert (await db.get(LibraryFile, file.id)).page_count == 72
    assert [first.read_bytes(), second.read_bytes()] == originals


async def test_missing_managed_file_outside_series_folder_is_review_only(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    root, series, _, _, path = await _seed(factory, tmp_path)
    path.unlink()
    async with factory.begin() as db:
        (await db.get(Series, series.id)).path = str(path.parent.with_name("other"))
    async with factory() as db:
        result = await db_check_preview(
            DBCheckPreviewRequest(checks=["orphans"], library_root=root.path), None, db
        )
        (finding,) = result.findings
        assert finding.allowed_actions == ["skip"]
