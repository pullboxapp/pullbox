"""Automatic arc copy updates follow verified metadata publications, never file drift."""

from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.models import LibraryFile
from pullbox.models.config import SystemConfig
from pullbox.models.story_arc import StoryArcPlacement, StoryArcPlacementState
from pullbox.models.story_arc_sync import StoryArcSyncWork, StoryArcSyncWorkState
from pullbox.services import story_arc_placement_integration as integration
from pullbox.services.story_arc_placement_integration import (
    StoryArcPlacementPolicyInput,
    StoryArcPlacementSyncService,
)
from pullbox.services.story_arc_service import StoryArcService
from pullbox.services.story_arc_sync_queue import process_story_arc_sync_work
from tests.integration.metadata_identity.test_archive_metadata_finalization import finish, published
from tests.integration.metadata_identity.test_archive_metadata_publication import (
    prepare_registered,
    seed_archive,
)


@pytest.mark.parametrize(
    "case", ["sync", "no_trash", "wrong_hash", "edited_copy", "changed_pages", "kept", "race"]
)
async def test_background_copy_after_paired_metadata_write(
    identity_probe_db, tmp_path, case, monkeypatch
):
    _, factory, _ = identity_probe_db
    trash = tmp_path / "trash"
    trash.mkdir()
    source, fid = await seed_archive(factory, tmp_path)
    destination = source.parent / "arcs"
    destination.mkdir()
    async with factory() as db:
        file = await db.get(LibraryFile, fid)
        file.file_hash = sha256(source.read_bytes()).hexdigest()
        db.add(
            SystemConfig(key="utility_trash_folder", value="" if case == "no_trash" else str(trash))
        )
        service = StoryArcService()
        arc = await service.create(db, name="Metadata continuity")
        member = await service.add_membership(db, arc.id, issue_id=file.issue_id, sequence_number=1)
        await StoryArcPlacementSyncService().update_policy(
            db,
            arc.id,
            expected_revision=arc.revision,
            proposal=StoryArcPlacementPolicyInput(
                mode="copy",
                target_library_root_id=file.library_root_id,
                destination_root=str(destination),
                synchronize=True,
            ),
        )
    async with prepare_registered(factory, source, fid) as (_, _, plan):
        initial = await process_story_arc_sync_work(session_factory=factory)
        assert initial.completed == 1
        async with factory() as db:
            placement = await db.scalar(select(StoryArcPlacement))
            assert placement.issue_story_arc_id == member.id
            target = Path(placement.placement_path)
        assert source.read_bytes() == target.read_bytes()
        receipt, inspection = await published(factory, plan)
        await finish(factory, receipt, inspection)
        if case == "race":
            review = integration._review_arc_copy

            async def change_registration(*args, **kwargs):
                result = await review(*args, **kwargs)
                async with factory.begin() as other:
                    file = await other.get(LibraryFile, fid)
                    file.file_hash = "0" * 64
                return result

            monkeypatch.setattr(integration, "_review_arc_copy", change_registration)
        if case == "kept":
            sync = StoryArcPlacementSyncService()
            async with factory() as db:
                preview = await sync.preview_changed_copy(db, arc.id, member.id)
                await sync.resolve_changed_copy(db, arc.id, member.id, preview.token, keep=True)
            with ZipFile(source) as archive:
                entries = {name: archive.read(name) for name in archive.namelist()}
            entries["ComicInfo.xml"] = b"<ComicInfo><Title>Another update</Title></ComicInfo>"
            with ZipFile(source, "w") as archive:
                for name, data in entries.items():
                    archive.writestr(name, data)
        if case == "edited_copy":
            with ZipFile(target, "a") as archive:
                archive.writestr("notes.txt", "User edits")
        if case == "changed_pages":
            with ZipFile(source, "a") as archive:
                archive.writestr("second.jpg", b"new page")
        if case in {"wrong_hash", "changed_pages", "kept"}:
            async with factory.begin() as db:
                file = await db.get(LibraryFile, fid)
                file.file_size = source.stat().st_size
                file.file_hash = (
                    "0" * 64 if case == "wrong_hash" else sha256(source.read_bytes()).hexdigest()
                )
        old, current = target.read_bytes(), source.read_bytes()
        assert old != current
        before = source.stat()
        result = await process_story_arc_sync_work(session_factory=factory)
        assert source.read_bytes() == current and source.stat() == before
        async with factory() as db:
            work = await db.scalar(select(StoryArcSyncWork).order_by(StoryArcSyncWork.id.desc()))
            saved = await db.get(StoryArcPlacement, placement.id)
            assert saved.library_file_id == fid and saved.placement_path == str(target)
            if case != "sync":
                assert result.failed == 1 and work.state == StoryArcSyncWorkState.FAILED
                if case == "race":
                    assert work.last_error_code == "canonical_context_changed"
                elif case != "edited_copy":
                    assert work.last_error_code == "managed_copy_review_required"
                assert target.read_bytes() == old and not list(trash.iterdir())
                return
            assert result.completed == 1, work.last_error_code
            assert work.state == StoryArcSyncWorkState.COMPLETED
            assert work.last_result["outcome"] == "metadata_updated"
            assert saved.state == StoryArcPlacementState.CURRENT
            assert saved.source_fingerprint["sha256"] == plan.output_digest
            assert saved.last_result["target_fingerprint"]["sha256"] == plan.output_digest
        assert target.read_bytes() == current
        assert [f.read_bytes() for f in trash.rglob("*") if f.is_file()] == [old]
        stamp = target.stat()
        assert (await process_story_arc_sync_work(session_factory=factory)).claimed == 0
        assert target.stat() == stamp
