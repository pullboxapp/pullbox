"""Clean Library must not turn logical or explicitly referenced arcs into managed files."""

import shutil
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.core.story_arc_naming import DEFAULT_STORY_ARC_FILE_TEMPLATE
from pullbox.models import LibraryRoot
from pullbox.models.import_job import ImportJob, ImportJobStatus, ImportSourceType
from pullbox.models.story_arc import StoryArcPlacement, StoryArcPlacementOwnership
from pullbox.models.user import User
from pullbox.services.import_catalog_hydration import run_pending_catalog_hydration
from pullbox.services.story_arc_placement_integration import (
    StoryArcPlacementIntegrationError,
    StoryArcPlacementPolicyInput,
    StoryArcPlacementSyncService,
)
from pullbox.services.story_arc_service import StoryArcService
from tests.file_preservation import file_preservation_snapshot
from tests.integration.metadata_identity.test_clean_library_qualification import (
    _check_archive,
    _clean,
    _files,
    _reference,
)
from tests.integration.metadata_identity.test_import_paired_pipeline import run_pipeline_import


@pytest.mark.usefixtures("paired_import_writer_setting")
@pytest.mark.parametrize("use_title", [True, False])
@pytest.mark.parametrize("fmt", ["cbz", "cbr"])
async def test_non_managed_arcs_during_clean_and_rollback(
    identity_probe_db, tmp_path, monkeypatch, fmt, use_title
):
    if fmt == "cbr" and not shutil.which("unrar"):
        pytest.skip("Native UnRAR required in Docker")
    _, factory, _ = identity_probe_db
    job, originals, dest, service, _, _ = await run_pipeline_import(
        factory,
        tmp_path,
        monkeypatch,
        source_type=ImportSourceType.FILESYSTEM,
        in_place=True,
        source_format=fmt,
    )
    assert await run_pending_catalog_hydration(factory, series_service=service._series_service) == 1
    async with factory.begin() as db:
        db.add(User(id=73, username="organizer", password_hash="unused"))
        before = await _files(db)
        references = [_reference(file) for file in before]
        source_root = await db.get(LibraryRoot, before[0].library_root_id)
        arc_dir = Path(source_root.path) / "User arcs"
        arc_dir.mkdir()

    arcs = StoryArcService()
    sync = StoryArcPlacementSyncService()
    async with factory() as db:
        logical = await arcs.create(db, name="Logical")
        first = await arcs.add_membership(
            db, logical.id, issue_id=before[0].issue_id, sequence_number=1
        )
        await sync.update_policy(
            db,
            logical.id,
            expected_revision=logical.revision,
            proposal=StoryArcPlacementPolicyInput(
                mode="logical",
                synchronize=False,
                target_library_root_id=None,
                destination_root=None,
            ),
        )
        reference = await arcs.create(db, name="Reference")
        second = await arcs.add_membership(
            db, reference.id, issue_id=before[1].issue_id, sequence_number=1
        )
        await sync.update_policy(
            db,
            reference.id,
            expected_revision=reference.revision,
            proposal=StoryArcPlacementPolicyInput(
                mode="reference_only",
                synchronize=True,
                file_template=DEFAULT_STORY_ARC_FILE_TEMPLATE
                if use_title
                else "{ReadingOrder:03d} - {Series} {IssueNumber}",
                target_library_root_id=before[1].library_root_id,
                destination_root=str(arc_dir),
            ),
        )
    async with factory() as db:
        preview = await sync.preview_arc(db, reference.id, limit=1, offset=0)
    user_file = Path(preview.items[0].target_path)
    assert user_file.is_relative_to(arc_dir)
    user_file.parent.mkdir(parents=True)
    user_file.write_bytes(originals[Path(before[1].file_path)])
    snapshot = file_preservation_snapshot(user_file)
    async with factory() as db:
        adopted = await sync.sync_membership(
            db, reference.id, second.id, adopt_identical_existing=True
        )
        assert adopted.placement.ownership is StoryArcPlacementOwnership.REFERENCED

    async def check_untouched():
        async with factory() as db:
            outcome = await sync.sync_membership(db, logical.id, first.id)
            assert outcome.outcome == "logical" and outcome.placement is None
            only = (await db.scalars(select(StoryArcPlacement))).one()
            assert only.issue_story_arc_id == second.id
            assert only.ownership is StoryArcPlacementOwnership.REFERENCED
            assert only.placement_path == str(user_file)
        assert file_preservation_snapshot(user_file) == snapshot
        assert [p for p in arc_dir.rglob("*") if p.is_file() or p.is_symlink()] == [user_file]
        assert all(p.read_bytes() == data for p, data in originals.items())

    await check_untouched()
    clean_id = await _clean(factory, service, job, dest, sum(map(len, originals.values())))
    async with factory() as db:
        for file in await _files(db):
            _check_archive(Path(file.file_path), file)
        # A changed CBZ or a new CBZ extension is not authority to replace a user's file.
        with pytest.raises(StoryArcPlacementIntegrationError) as rejected:
            await sync.sync_membership(db, reference.id, second.id)
        assert rejected.value.code == (
            "reference_adoption_required" if use_title or fmt == "cbr" else "different_content"
        )
    await check_untouched()
    async with factory() as db:
        assert await service.rollback_import(db, clean_id)
        await db.commit()
    async with factory() as db:
        assert (await db.get(ImportJob, clean_id)).status is ImportJobStatus.ROLLED_BACK
        assert [_reference(file) for file in await _files(db)] == references
    async with factory() as db:
        after = await sync.preview_arc(db, reference.id, limit=1, offset=0)
    async with factory() as db:
        if use_title:
            # Library metadata survives rollback. A new title renders a different path;
            # do not silently transfer the user's approval or create a second arc file.
            assert after.items[0].target_path != str(user_file)
            with pytest.raises(StoryArcPlacementIntegrationError) as unapproved:
                await sync.sync_membership(db, reference.id, second.id)
            assert unapproved.value.code == "reference_adoption_required"
        else:
            assert after.items[0].target_path == str(user_file)
            restored = await sync.sync_membership(db, reference.id, second.id)
            assert restored.placement.ownership is StoryArcPlacementOwnership.REFERENCED
    await check_untouched()
