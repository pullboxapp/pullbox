"""Qualify Database Check restart boundaries on disposable managed archives."""

from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import undefer

from pullbox.models import Issue, IssueCoverRecovery, LibraryFile, Series
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.models.issue import IssueStatus
from pullbox.models.library_conversion import LibraryConversion
from pullbox.models.story_arc import StoryArcPlacement
from pullbox.services import file_variants
from pullbox.services.story_arc_sync_queue import process_story_arc_sync_work
from pullbox.utilities.executors.db_check_cleanup import DBCheckCleanupExecutor
from pullbox.utilities.executors.rollback_executor import RollbackExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import ItemState, JobState, UtilityJob, UtilityJobItem
from tests.integration.metadata_identity.test_clean_library_qualification import _choose_cover
from tests.integration.metadata_identity.test_database_check import _preview
from tests.integration.metadata_identity.test_database_check_recovery import _job, _seed
from tests.integration.metadata_identity.test_deletion_qualification import _book, _register
from tests.integration.metadata_identity.test_file_reacquisition import _arc
from tests.integration.metadata_identity.test_rescan_identity import _comic, _owned
from tests.unit.test_library_delete_service import _seed_root


class _PowerLoss(BaseException):
    """Interrupt dispatch without invoking its ordinary exception handling."""


def _queue(factory):
    queue = JobQueueManager(factory)
    queue.register_executor("db_check_cleanup", DBCheckCleanupExecutor)
    queue.register_executor("rollback", RollbackExecutor)
    return queue


async def _interrupt(queue, job, monkeypatch, *, committed):
    executor = RollbackExecutor if job.parent_job_id else DBCheckCleanupExecutor
    method = "after_item_commit" if committed else "apply_item_result"
    original = getattr(executor, method)

    async def interrupt(*args, **kwargs):
        await original(*args, **kwargs)
        raise _PowerLoss

    with monkeypatch.context() as patch:
        patch.setattr(executor, method, interrupt)
        with pytest.raises(_PowerLoss):
            await queue.dispatch_next()


async def _restart(factory, job_id, *, cancel=False):
    fresh = _queue(factory)
    async with factory.begin() as db:
        assert await fresh.recover_interrupted_jobs(db) == 1
        assert await fresh.recover_interrupted_jobs(db) == 0
        job = await db.get(UtilityJob, job_id)
        assert job.state == (JobState.CANCELLED if cancel else JobState.PAUSED)
        if not cancel:
            await fresh.resume_job(db, job_id)
    await fresh.dispatch_next()
    async with factory() as db:
        job = await db.get(UtilityJob, job_id)
        items = await db.scalars(select(UtilityJobItem).where(UtilityJobItem.job_id == job_id))
        assert [item.state for item in items] == [
            ItemState.PENDING if cancel else ItemState.COMPLETED
        ] * job.total_items
        return job


@pytest.fixture(params=[".cbz", ".cbr"])
async def missing_book(identity_probe_db, tmp_path, monkeypatch, request):
    _, factory, _ = identity_probe_db
    suffix = request.param
    if suffix == ".cbr":
        monkeypatch.setattr("pullbox.core.rar_backend.configure_rarfile_backend", lambda: None)
    home = tmp_path.resolve() / "library"
    folder = home / "Test"
    folder.mkdir(parents=True)
    source = tmp_path / f"Test 1{suffix}"
    documents = _book(source, "First")
    original = source.read_bytes()
    async with factory.begin() as db:
        root = await _seed_root(db, home)
        series = Series(
            title="Test", sort_title="test", path=str(folder), library_root=root, monitored=True
        )
        issue = Issue(series=series, issue_number=1, status=IssueStatus.WANTED)
        db.add(issue)
    file = await _register(factory, root, issue, source, documents)
    path = Path(file.file_path)
    async with factory.begin() as db:
        chosen = await _choose_cover(db, await db.get(LibraryFile, file.id))
    _, _, placement_id, copy = await _arc((factory, root, series, issue, file, path, None), "copy")

    path.unlink()
    config = await _preview(factory, root, "orphans")
    (action,) = config["actions"]
    assert action["operation"] == "skip"
    action["operation"] = "remove"
    return factory, config, file, chosen, placement_id, copy, original


async def _assert_owned(book):
    factory, _, file, chosen, placement_id, copy, original = book
    async with factory() as db:
        saved = (
            await db.scalars(select(LibraryFile).options(undefer(LibraryFile.original_metadata)))
        ).one()
        assert (saved.id, saved.issue_id, saved.file_path) == (
            file.id,
            file.issue_id,
            file.file_path,
        )
        assert saved.original_metadata == file.original_metadata
        assert saved.file_hash == file.file_hash and saved.page_count == 2
        assert (await db.get(Issue, file.issue_id)).status == IssueStatus.OWNED
        assert (await file_variants.review(db, file.issue_id, file.id)).variant_id == chosen
        assert await db.scalar(select(IssueCoverRecovery)) is None
        assert (await db.get(StoryArcPlacement, placement_id)).library_file_id == file.id
    assert copy.read_bytes() == original


@pytest.mark.parametrize("change", ["cancel", "returned", "moved"])
async def test_interrupted_removal_rechecks_approval(missing_book, monkeypatch, change):
    factory, config, file, _, _, _, original = missing_book
    path = Path(file.file_path)
    queue = _queue(factory)
    async with factory.begin() as db:
        parent = await queue.create_job(db, "db_check_cleanup", "Database Check", config)
    await _interrupt(queue, parent, monkeypatch, committed=False)
    await _assert_owned(missing_book)
    if change == "cancel":
        async with factory.begin() as db:
            await queue.cancel_job(db, parent.id)
    else:
        if change == "moved":
            path = path.with_stem("relocated")
        path.write_bytes(original)
    result = await _restart(factory, parent.id, cancel=change == "cancel")
    await _assert_owned(missing_book)
    if change == "cancel":
        assert result.state == JobState.CANCELLED and not path.exists()
    else:
        assert result.state == JobState.COMPLETED and result.warning_count == 1
        assert path.read_bytes() == original


@pytest.mark.parametrize("operation", ["remove", "undo"])
@pytest.mark.parametrize("committed", [False, True], ids=["before_commit", "after_commit"])
async def test_restart_restores_once(missing_book, monkeypatch, operation, committed):
    factory, config, file, chosen, _, copy, original = missing_book
    path = Path(file.file_path)
    queue = _queue(factory)
    if operation == "remove":
        async with factory.begin() as db:
            parent = await queue.create_job(db, "db_check_cleanup", "Database Check", config)
        await _interrupt(queue, parent, monkeypatch, committed=committed)
        async with factory() as db:
            assert (await db.get(LibraryFile, file.id) is None) == committed
        parent = await _restart(factory, parent.id)
    else:
        parent = await _job(factory, config)

    assert parent.state == JobState.COMPLETED and parent.completed_items == 1
    assert not parent.warning_count
    async with factory() as db:
        assert await db.get(LibraryFile, file.id) is None
        assert (await db.get(Issue, file.issue_id)).status == IssueStatus.WANTED
        assert await db.scalar(select(IssueCoverRecovery.variant_id)) == chosen
    assert not path.exists() and copy.read_bytes() == original
    path.write_bytes(original)
    if operation == "undo":
        async with factory.begin() as db:
            undo = await queue.queue_rollback_job(db, parent.id)
        await _interrupt(queue, undo, monkeypatch, committed=committed)
        undo = await _restart(factory, undo.id)
    else:
        undo = await _job(factory, undo=parent.id)
    await _assert_owned(missing_book)
    assert path.read_bytes() == original
    assert (await process_story_arc_sync_work(session_factory=factory)).completed == 1
    assert copy.read_bytes() == original
    assert undo.state == JobState.COMPLETED, undo.error_message
    assert undo.completed_items == undo.total_items == 1
    async with factory() as db:
        assert (await db.get(UtilityJob, parent.id)).state == JobState.ROLLED_BACK
        with pytest.raises(ValueError, match="got: ROLLED_BACK"):
            await _queue(factory).queue_rollback_job(db, parent.id)


@pytest.mark.parametrize(
    "damage", ["missing_receipt", "invalid_receipt", "wrong_item", "incomplete", "empty"]
)
async def test_restart_rejects_unproven_completion(
    identity_probe_db, tmp_path, monkeypatch, damage
):
    _, factory, _ = identity_probe_db
    root, _, _, file, path = await _seed(factory, tmp_path)
    original = path.read_bytes()
    path.unlink()
    config = await _preview(factory, root, "orphans")
    config["actions"][0]["operation"] = "remove"
    parent = await _job(factory, config)
    path.write_bytes(original)
    queue = _queue(factory)
    async with factory.begin() as db:
        undo = await queue.queue_rollback_job(db, parent.id)
    await _interrupt(queue, undo, monkeypatch, committed=True)
    async with factory.begin() as db:
        action = await db.scalar(select(UtilityJobItem).where(UtilityJobItem.job_id == parent.id))
        child = await db.scalar(select(UtilityJobItem).where(UtilityJobItem.job_id == undo.id))
        assert action.state == ItemState.ROLLED_BACK and child.state == ItemState.COMPLETED
        if damage == "missing_receipt":
            action.after_state = "{}"
        elif damage == "invalid_receipt":
            action.after_state = '{"db_check":1,'
        elif damage == "wrong_item":
            child.before_state = (
                '{"db_check_item":"unrelated","original_job_type":"db_check_cleanup"}'
            )
        elif damage == "incomplete":
            (await db.get(UtilityJob, undo.id)).total_items = 2
        else:
            await db.delete(child)
    fresh = _queue(factory)
    async with factory.begin() as db:
        assert await fresh.recover_interrupted_jobs(db) == 1
        await fresh.resume_job(db, undo.id)
    await fresh.dispatch_next()
    async with factory() as db:
        result = await db.get(UtilityJob, undo.id)
        assert result.state == JobState.FAILED and "recovery record" in result.error_message
        assert (await db.get(UtilityJob, parent.id)).state == JobState.COMPLETED
        assert (await db.get(LibraryFile, file.id)).file_hash == file.file_hash
    assert path.read_bytes() == original


async def test_restart_mid_rollback_only_restores_remaining_file(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    root, series, _, _, first = await _seed(factory, tmp_path)
    async with factory.begin() as db:
        other = Issue(series_id=series.id, issue_number=4, issue_number_text="4")
        db.add(other)
        await db.flush()
        second = _comic(first.parent, "Harbor Lights 004.cbz", ci="<Number>4</Number>")
        db.add(_owned(root, other, second))
    originals = {path: path.read_bytes() for path in (first, second)}
    for path in originals:
        path.unlink()
    config = await _preview(factory, root, "orphans")
    assert len(config["actions"]) == 2
    for action in config["actions"]:
        action["operation"] = "remove"
    parent = await _job(factory, config)
    for path, data in originals.items():
        path.write_bytes(data)
    queue = _queue(factory)
    async with factory.begin() as db:
        undo = await queue.queue_rollback_job(db, parent.id)
    await _interrupt(queue, undo, monkeypatch, committed=True)
    async with factory.begin() as db:
        restored = (await db.scalars(select(LibraryFile))).one()
        restored.page_count = 72
    result = await _restart(factory, undo.id)
    assert result.state == JobState.COMPLETED and result.completed_items == 2
    async with factory() as db:
        assert (await db.get(UtilityJob, parent.id)).state == JobState.ROLLED_BACK
        assert (await db.get(LibraryFile, restored.id)).page_count == 72
        assert set(await db.scalars(select(LibraryFile.file_path))) == {str(p) for p in originals}
    assert all(path.read_bytes() == data for path, data in originals.items())


@pytest.mark.parametrize("committed", [False, True], ids=["before_commit", "after_commit"])
async def test_reindex_resume_and_undo_skip_changed_sibling(
    identity_probe_db, tmp_path, monkeypatch, committed
):
    _, factory, _ = identity_probe_db
    root, series, issue, first, path = await _seed(factory, tmp_path)
    async with factory.begin() as db:
        chosen = await _choose_cover(db, await db.get(LibraryFile, first.id))
        other = Issue(series_id=series.id, issue_number=4, issue_number_text="4", page_count=32)
        db.add(other)
        await db.flush()
        second_path = _comic(path.parent, "Harbor Lights 004.cbz", ci="<Publisher>DC</Publisher>")
        second = _owned(root, other, second_path)
        second.page_count = 24
        db.add(second)
    before = {p: p.read_bytes() for p in (path, second_path)}
    config = await _preview(factory, root, "reindex relationships")
    assert [a["record_id"] for a in config["actions"]] == [first.id, second.id]
    queue = _queue(factory)
    async with factory.begin() as db:
        parent = await queue.create_job(db, "db_check_cleanup", "Refresh details", config)
    await _interrupt(queue, parent, monkeypatch, committed=committed)
    async with factory.begin() as db:
        assert (await db.get(LibraryFile, first.id)).page_count == (2 if committed else 71)
        # An operator corrects only the second registration while the queue is offline.
        (await db.get(LibraryFile, second.id)).parsed_publisher = "Reviewed"
    result = await _restart(factory, parent.id)
    assert result.state == JobState.COMPLETED and result.warning_count == 1
    async with factory() as db:
        items = list(
            await db.scalars(
                select(UtilityJobItem)
                .where(UtilityJobItem.job_id == parent.id)
                .order_by(UtilityJobItem.item_index)
            )
        )
        assert items[0].after_state and not items[0].warning_message
        assert items[1].warning_message and items[1].after_state in (None, "{}", "")
        assert (await db.get(LibraryFile, first.id)).page_count == 2
        assert (await db.get(LibraryFile, second.id)).page_count == 24
    undo = await _job(factory, undo=parent.id)
    assert undo.total_items == undo.completed_items == 1
    async with factory() as db:
        restored = await db.get(
            LibraryFile, first.id, options=[undefer(LibraryFile.original_metadata)]
        )
        assert restored.page_count == 71 and restored.original_metadata == first.original_metadata
        assert (await file_variants.review(db, issue.id, first.id)).variant_id == chosen
        assert (await db.get(LibraryFile, second.id)).parsed_publisher == "Reviewed"
        assert (await db.get(Issue, other.id)).page_count == 32
    assert all(p.read_bytes() == data for p, data in before.items())


@pytest.mark.parametrize("committed", [False, True], ids=["before_commit", "after_commit"])
async def test_restore_history_and_cover_share_one_checkpoint(missing_book, monkeypatch, committed):
    factory, config, file, _, _, _, original = missing_book
    async with factory.begin() as db:
        sync = ArchiveMetadataPublication(
            library_file_id=file.id,
            operation_id=str(uuid4()),
            state=PublicationState.FINALIZED,
            plan_json='{"sync":"retained"}',
        )
        conversion = LibraryConversion(
            library_file_id=file.id,
            operation_id=str(uuid4()),
            active=False,
            state="complete",
            plan_json='{"conversion":"retained"}',
        )
        db.add_all([sync, conversion])
    parent = await _job(factory, config)
    assert not parent.warning_count
    path = Path(file.file_path)
    path.write_bytes(original)
    queue = _queue(factory)
    async with factory.begin() as db:
        undo = await queue.queue_rollback_job(db, parent.id)
    await _interrupt(queue, undo, monkeypatch, committed=committed)
    async with factory() as db:
        expected = file.id if committed else None
        assert await db.scalar(select(LibraryFile.id)) == expected
        assert (await db.get(ArchiveMetadataPublication, sync.id)).library_file_id == expected
        assert (await db.get(LibraryConversion, conversion.id)).library_file_id == expected
        assert (await db.scalar(select(IssueCoverRecovery.id)) is None) == committed
    result = await _restart(factory, undo.id)
    assert result.state == JobState.COMPLETED and result.completed_items == 1
    await _assert_owned(missing_book)
    async with factory() as db:
        for journal in (sync, conversion):
            saved = (await db.scalars(select(type(journal)))).one()
            assert saved.library_file_id == file.id
            assert (saved.operation_id, saved.plan_json) == (
                journal.operation_id,
                journal.plan_json,
            )
    assert path.read_bytes() == original
