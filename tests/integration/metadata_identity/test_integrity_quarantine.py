"""Integrity inspection never owns a file. Quarantine requires fresh proof."""

import hashlib
import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.models import Issue, IssueVariant, LibraryFile, LibraryFileVariant, Series
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.models.issue import IssueStatus
from pullbox.models.issue_variant import IssueCoverRecovery
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.library_conversion import LibraryConversion
from pullbox.models.story_arc import StoryArcPlacement, StoryArcPlacementState
from pullbox.services.file_variants import _digest, review
from pullbox.utilities.base_executor import JobRunSummary
from pullbox.utilities.executors.integrity_checker import IntegrityCheckerExecutor
from pullbox.utilities.models import UtilityJobItem
from tests.integration.metadata_identity.test_clean_library_qualification import _choose_cover
from tests.integration.metadata_identity.test_file_reacquisition import _acquire, _arc
from tests.integration.metadata_identity.test_library_disposal import library as library
from tests.integration.metadata_identity.test_utility_checksum_continuity import _run
from tests.integration.metadata_identity.test_utility_rollback_protection import _undo

BROKEN = b"PK\x03\x04incomplete"


async def _damage(library, *, baseline=True):
    factory, _, _, _, file, path, _ = library
    path.write_bytes(BROKEN)
    async with factory.begin() as db:
        row = await db.get(LibraryFile, file.id)
        row.file_size = len(BROKEN)
        row.file_hash = hashlib.sha256(BROKEN).hexdigest() if baseline else None
        row.source_signature = {}


async def test_missing_baseline_blocks_quarantine(library):
    factory, _, _, issue, file, path, trash = library
    await _damage(library, baseline=False)
    job, item = await _run(factory, "check", path, trash, corrupt_action="quarantine")
    assert job.failed_items == 1 and path.read_bytes() == BROKEN
    assert json.loads(item.after_state)["quarantine_blocked_reason"] == "checksum_unverified"
    async with factory() as db:
        assert (await db.get(Issue, issue.id)).status == IssueStatus.OWNED
        assert (await db.get(LibraryFile, file.id)).file_hash is None


async def test_additional_copy_blocks_quarantine(library):
    factory, root, _, issue, file, path, trash = library
    await _damage(library)
    second = path.with_name("other.cbz")
    second.write_bytes(b"independent")
    async with factory.begin() as db:
        db.add(
            LibraryFile(
                library_root_id=root.id,
                file_path=str(second),
                file_name=second.name,
                file_size=second.stat().st_size,
                file_modified_at=file.file_modified_at,
                file_format=file.file_format,
                copy_issue_id=issue.id,
                storage_mode=LibraryFileStorageMode.REFERENCED,
            )
        )
    job, item = await _run(factory, "check", path, trash, corrupt_action="quarantine")
    assert job.failed_items == 1 and "multiple copies" in item.warning_message
    assert json.loads(item.after_state)["quarantine_blocked_reason"] == "multiple_copies"
    assert path.read_bytes() == BROKEN and second.read_bytes() == b"independent"
    async with factory() as db:
        assert (await db.get(Issue, issue.id)).status == IssueStatus.OWNED
        assert await db.get(LibraryFile, file.id)


@pytest.mark.parametrize("manual_skip", [True, False])
async def test_skipped_issue_cannot_queue_replacement(library, manual_skip, monkeypatch):
    factory, _, series, issue, _, path, trash = library
    await _damage(library)
    async with factory.begin() as db:
        (await db.get(Series, series.id)).monitored = manual_skip
        (await db.get(Issue, issue.id)).manual_skip = manual_skip
    scheduled = []
    monkeypatch.setattr(
        "pullbox.utilities.executors.integrity_checker._schedule_replacement_search",
        lambda **kwargs: scheduled.append(kwargs),
    )
    job, item = await _run(
        factory, "check", path, trash, corrupt_action="quarantine", requeue_search=True
    )
    assert job.completed_items == 1, item.error_message
    assert not path.exists() and not scheduled
    async with factory() as db:
        assert (await db.get(Issue, issue.id)).status == IssueStatus.SKIPPED


@pytest.mark.parametrize("change", ["bytes", "ownership", "baseline", "busy"])
async def test_no_move_before_commit_side_guards(library, change):
    factory, _, _, issue, file, path, trash = library
    await _damage(library)
    config = dict(scope="library", corrupt_action="quarantine", trash_folder=str(trash))
    executor = IntegrityCheckerExecutor()
    async with factory() as db:
        context = await executor.build_job_context(db, config)
    (payload,) = await executor.generate_items(config, context)
    result = executor.process_item(payload, config, context)
    assert result.after_state["action"] == "report" and path.read_bytes() == BROKEN
    async with factory.begin() as db:
        if change == "bytes":
            path.write_bytes(b"replacement")
        elif change == "ownership":
            (await db.get(Issue, issue.id)).manual_skip = True
        elif change == "baseline":
            (await db.get(LibraryFile, file.id)).file_hash = "a" * 64
        else:
            db.add(
                LibraryConversion(
                    operation_id=str(uuid4()),
                    library_file_id=file.id,
                    active=True,
                    state="intended",
                    plan_json="{}",
                )
            )
    with pytest.raises(ValidationError):
        async with factory.begin() as db:
            await executor.apply_item_result(
                db, UtilityJobItem(), payload, result, config, context, JobRunSummary()
            )
    assert path.read_bytes() == (b"replacement" if change == "bytes" else BROKEN)
    async with factory() as db:
        assert await db.get(LibraryFile, file.id)


@pytest.mark.parametrize(
    "finish", ["rollback", "rollback_signature", "rollback_legacy", "identical", "different"]
)
async def test_integrity_quarantine_preserves_arc_cover_and_history(library, finish):
    factory, _, _, issue, file, path, trash = library
    await _damage(library)
    async with factory.begin() as db:
        row = await db.get(LibraryFile, file.id)
        if finish == "rollback_signature":
            row.file_hash = None
            row.source_signature = build_managed_placement_signature(path)
        chosen = await _choose_cover(db, row)
        if finish == "rollback_legacy":
            # Older selections stored a digest of the key and its provider listings.
            primary = await db.scalar(
                select(IssueVariant).where(IssueVariant.variant_key == "primary")
            )
            decision = await db.scalar(select(LibraryFileVariant))
            chosen = decision.variant_id = primary.id
            decision.evidence = _digest((primary.variant_key, []))
            await db.flush()
            assert (await review(db, issue.id, file.id)).variant_id == chosen
        sync = ArchiveMetadataPublication(
            operation_id=str(uuid4()),
            library_file_id=file.id,
            state=PublicationState.FINALIZED,
            plan_json="{}",
        )
        converted = LibraryConversion(
            operation_id=str(uuid4()),
            library_file_id=file.id,
            active=False,
            state="complete",
            plan_json="{}",
        )
        db.add_all([sync, converted])
    _, _, pid, artifact = await _arc(library, "copy")
    job, item = await _run(factory, "check", path, trash, corrupt_action="quarantine")
    assert job.completed_items == 1, item.error_message
    assert Path(json.loads(item.after_state)["trash_path"]).read_bytes() == BROKEN
    assert artifact.read_bytes() == BROKEN and not path.exists()
    async with factory() as db:
        assert await db.scalar(select(IssueCoverRecovery.issue_id)) == issue.id
        placement = await db.get(StoryArcPlacement, pid)
        assert placement.state == StoryArcPlacementState.MISSING
        assert placement.last_result["detached_source"]["issue_id"] == issue.id
        assert (await db.get(ArchiveMetadataPublication, sync.id)).library_file_id is None
    if finish.startswith("rollback"):
        undone, item = await _undo(factory, job)
        assert undone.completed_items == 1, item.error_message
        assert path.read_bytes() == BROKEN
        async with factory() as db:
            assert (await db.get(ArchiveMetadataPublication, sync.id)).library_file_id == file.id
            assert (await db.get(LibraryConversion, converted.id)).library_file_id == file.id
            if finish == "rollback_signature":
                assert (await db.get(LibraryFile, file.id)).file_hash is None
    else:
        await _acquire(library, data=BROKEN if finish == "identical" else b"other")
    async with factory() as db:
        assert not await db.scalar(select(IssueCoverRecovery))
        restored = await db.scalar(select(LibraryFileVariant.variant_id))
        assert restored == (None if finish == "different" else chosen)
        assert (await db.get(Issue, issue.id)).status == IssueStatus.OWNED
