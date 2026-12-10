"""Database boundary for managed story-arc placement synchronization."""

from __future__ import annotations

import asyncio
import os
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from pullbox.models.config import SystemConfig
from pullbox.models.issue import Issue
from pullbox.models.library import (
    FileFormat,
    LibraryFile,
    LibraryFileStorageMode,
    LibraryRoot,
    MatchConfidence,
)
from pullbox.models.publisher import Publisher
from pullbox.models.series import Series
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArc,
    StoryArcPlacement,
    StoryArcPlacementMode,
    StoryArcPlacementOwnership,
    StoryArcPlacementState,
    StoryArcResolutionState,
    StoryArcSourceKind,
    StoryArcSymlinkStyle,
)
from pullbox.services.story_arc_placement_integration import (
    StoryArcPlacementIntegrationError,
    StoryArcPlacementPolicyInput,
    StoryArcPlacementPolicyMode,
    StoryArcPlacementSyncService,
)
from tests.sqlite_schema import create_test_schema

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator


@pytest.fixture
async def db_factory(tmp_path: Path) -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'placements.db'}")
    async with engine.begin() as connection:
        await create_test_schema(connection)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()


async def _seed_membership(
    factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    *,
    arc_name: str = "Court of Owls",
    issue_number_text: str = "1000000",
    publisher_name: str | None = None,
) -> tuple[int, int, int, Path, Path]:
    canonical = tmp_path / "library" / "Batman.cbz"
    canonical.parent.mkdir(exist_ok=True)
    canonical.write_bytes(b"canonical archive")
    arc_root = canonical.parent / "StoryArcs"
    arc_root.mkdir(exist_ok=True)
    now = datetime.now(UTC)

    async with factory() as session:
        root = LibraryRoot(name="Comics", path=str(tmp_path / "library"), enabled=True)
        publisher = Publisher(name=publisher_name) if publisher_name is not None else None
        series = Series(
            title="Batman",
            sort_title="batman",
            year_start=2011,
            library_root=root,
            publisher=publisher,
        )
        issue = Issue(
            series=series,
            issue_number=float(issue_number_text),
            issue_number_text=issue_number_text,
            title="The Court of Owls",
        )
        library_file = LibraryFile(
            file_path=str(canonical),
            file_name=canonical.name,
            file_size=canonical.stat().st_size,
            file_format=FileFormat.CBZ,
            file_modified_at=now,
            match_confidence=MatchConfidence.HIGH,
            issue=issue,
            library_root=root,
        )
        arc = StoryArc(name=arc_name, source_kind=StoryArcSourceKind.PULLBOX)
        membership = IssueStoryArc(
            story_arc=arc,
            issue=issue,
            sequence_number=1,
            source_ordinal=1,
            resolution_state=StoryArcResolutionState.RESOLVED,
            source_kind=StoryArcSourceKind.PULLBOX,
            source_issue_number_text=issue_number_text,
        )
        session.add_all([library_file, membership])
        await session.commit()
        return arc.id, membership.id, root.id, canonical, arc_root


def _copy_policy(root_id: int, arc_root: Path) -> StoryArcPlacementPolicyInput:
    return StoryArcPlacementPolicyInput(
        mode=StoryArcPlacementPolicyMode.COPY,
        target_library_root_id=root_id,
        destination_root=str(arc_root),
        folder_template="{StoryArc}",
        file_template=("{ReadingOrder:03d} - {Series} {IssueNumber}{IssueTitleOptional}"),
        symlink_style=None,
        synchronize=True,
    )


@pytest.mark.parametrize("mode", ["copy", "hardlink", "symlink", "reference_only"])
async def test_policy_checks_actual_destination_access(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    arc_id, _, root_id, canonical, destination = await _seed_membership(db_factory, tmp_path)
    original_access = os.access
    monkeypatch.setattr(
        os,
        "access",
        lambda path, flags: (
            False if Path(path) == destination and flags & os.W_OK else original_access(path, flags)
        ),
    )
    proposal = replace(
        _copy_policy(root_id, destination),
        mode=mode,
        symlink_style="relative" if mode == "symlink" else None,
    )
    async with db_factory() as session:
        if mode == "reference_only":
            await StoryArcPlacementSyncService().validate_policy(session, arc_id, proposal)
        else:
            with pytest.raises(StoryArcPlacementIntegrationError) as failure:
                await StoryArcPlacementSyncService().validate_policy(session, arc_id, proposal)
            assert failure.value.code == "destination_root_unavailable"
            assert str(destination) in str(failure.value)
    assert canonical.read_bytes() == b"canonical archive"


async def test_later_acquisition_uses_saved_arc_policy_after_global_defaults_change(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, member_id, root_id, canonical, arc_root = await _seed_membership(db_factory, tmp_path)
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        saved = await service.update_policy(
            session, arc_id, expected_revision=1, proposal=_copy_policy(root_id, arc_root)
        )
    another_destination = canonical.parent / "New Arcs"
    another_destination.mkdir()
    async with db_factory() as session:
        session.add_all(
            [
                SystemConfig(key="story_arc_files_enabled", value="true", value_type="bool"),
                SystemConfig(key="story_arc_files_method", value="symlink", value_type="string"),
                SystemConfig(
                    key="story_arc_files_library_root_id", value=str(root_id), value_type="string"
                ),
                SystemConfig(
                    key="story_arc_files_destination",
                    value=str(another_destination),
                    value_type="string",
                ),
                SystemConfig(key="story_arc_files_synchronize", value="false", value_type="bool"),
            ]
        )
        await session.commit()
        result = await service.sync_membership(session, arc_id, member_id)
        assert result.placement is not None
        placement = result.placement
        target = Path(placement.placement_path)
        assert placement.mode is StoryArcPlacementMode.COPY
        assert target.is_relative_to(arc_root)
        assert target.name.startswith("001 - Batman 1000000")
        assert target.read_bytes() == canonical.read_bytes() == b"canonical archive"
        assert not target.is_symlink()
        assert list(another_destination.iterdir()) == []
        assert (await service.get_policy(session, arc_id)).snapshot == saved.snapshot


async def test_policy_freezes_complete_snapshot_and_rejects_stale_revision(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, _canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()

    async with db_factory() as session:
        policy = await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )

    assert policy.configured is True
    assert policy.revision == 2
    assert policy.snapshot == {
        "schema_version": 1,
        "mode": "copy",
        "target_library_root_id": root_id,
        "destination_root": str(arc_root.resolve()),
        "folder_template": "{StoryArc}",
        "file_template": ("{ReadingOrder:03d} - {Series} {IssueNumber}{IssueTitleOptional}"),
        "symlink_style": None,
        "synchronize": True,
    }

    async with db_factory() as session:
        membership = await session.get(IssueStoryArc, membership_id)
        assert membership is not None and membership.sync_eligible is True
        with pytest.raises(StoryArcPlacementIntegrationError) as stale:
            await service.update_policy(
                session,
                arc_id,
                expected_revision=1,
                proposal=_copy_policy(root_id, arc_root),
            )
    assert stale.value.code == "revision_conflict"


@pytest.mark.parametrize(
    "template,prefix",
    [("{OriginalFilename}", ""), ("{ReadingOrder:02d} - {OriginalFilename}", "01 - ")],
)
async def test_original_filename_preview_and_copy_preserve_canonical_file(
    db_factory: async_sessionmaker[AsyncSession], tmp_path: Path, template: str, prefix: str
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    renamed = canonical.with_name("Batman  1000000 (Digital) [Team].CBZ")
    canonical.rename(renamed)
    before = renamed.stat()
    async with db_factory() as session:
        library_file = await session.scalar(select(LibraryFile))
        assert library_file is not None
        library_file.file_path = str(renamed)
        # Deliberately stale display metadata must not choose the copied name.
        library_file.file_name = "stale-name.cbz"
        await session.commit()
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=replace(_copy_policy(root_id, arc_root), file_template=template),
        )
    async with db_factory() as session:
        preview = await service.preview_arc(session, arc_id, limit=10, offset=0)
    target = arc_root / "Court of Owls" / (prefix + renamed.name)
    assert preview.items[0].target_path == str(target)
    assert preview.items[0].issue_number_text == "1000000"
    assert not target.exists()
    async with db_factory() as session:
        result = await service.sync_membership(session, arc_id, membership_id)
    assert result.placement is not None
    assert result.placement.placement_path == str(target)
    assert target.read_bytes() == renamed.read_bytes() == b"canonical archive"
    assert target.stat().st_ino != renamed.stat().st_ino
    assert (renamed.stat().st_ino, renamed.stat().st_mtime_ns, renamed.stat().st_mode) == (
        before.st_ino,
        before.st_mtime_ns,
        before.st_mode,
    )


async def test_original_filename_preview_waits_for_missing_canonical_file(
    db_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    arc_id, _membership_id, root_id, _canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    async with db_factory() as session:
        library_file = await session.scalar(select(LibraryFile))
        assert library_file is not None
        await session.delete(library_file)
        await session.commit()
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=replace(_copy_policy(root_id, arc_root), file_template="{OriginalFilename}"),
        )
    async with db_factory() as session:
        preview = await service.preview_arc(session, arc_id, limit=10, offset=0)
    assert preview.items[0].state == "blocked"
    assert preview.items[0].target_path is None
    assert preview.items[0].inspection_code == "source_unavailable"


async def test_original_filename_format_mismatch_is_blocked_without_changing_files(
    db_factory: async_sessionmaker[AsyncSession], tmp_path: Path
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    async with db_factory() as session:
        library_file = await session.scalar(select(LibraryFile))
        assert library_file is not None
        library_file.file_format = FileFormat.CBR
        await session.commit()
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=replace(_copy_policy(root_id, arc_root), file_template="{OriginalFilename}"),
        )
    async with db_factory() as session:
        preview = await service.preview_arc(session, arc_id, limit=10, offset=0)
    assert preview.items[0].state == "blocked"
    assert preview.items[0].target_path is None
    assert preview.items[0].inspection_code == "source_unavailable"
    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as blocked:
            await service.sync_membership(session, arc_id, membership_id)
    assert blocked.value.code == "original_filename_unsafe"
    assert str(tmp_path) not in str(blocked.value)
    assert canonical.read_bytes() == b"canonical archive"
    assert not list(arc_root.iterdir())


async def test_publisher_folder_token_uses_canonical_series_publisher(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, _membership_id, root_id, _canonical, arc_root = await _seed_membership(
        db_factory,
        tmp_path,
        publisher_name="DC Comics",
    )
    service = StoryArcPlacementSyncService()
    proposal = _copy_policy(root_id, arc_root)
    proposal = StoryArcPlacementPolicyInput(
        mode=proposal.mode,
        target_library_root_id=proposal.target_library_root_id,
        destination_root=proposal.destination_root,
        folder_template="{Publisher} - {StoryArc}",
        file_template=proposal.file_template,
        symlink_style=proposal.symlink_style,
        synchronize=proposal.synchronize,
    )

    async with db_factory() as session:
        preview = await service.preview_arc(
            session,
            arc_id,
            limit=1,
            offset=0,
            proposal=proposal,
        )

    target = Path(preview.items[0].target_path or "")
    assert target.parent.name == "DC Comics - Court of Owls"


@pytest.mark.parametrize(
    ("proposal", "code"),
    [
        (
            StoryArcPlacementPolicyInput(
                mode=StoryArcPlacementPolicyMode.COPY,
                target_library_root_id=1,
                destination_root="/tmp",
                folder_template="../{StoryArc}",
                file_template="{Series} {IssueNumber}",
                synchronize=False,
            ),
            "invalid_folder_template",
        ),
        (
            StoryArcPlacementPolicyInput(
                mode=StoryArcPlacementPolicyMode.SYMLINK,
                target_library_root_id=1,
                destination_root="/tmp",
                folder_template="{StoryArc}",
                file_template="{Series} {IssueNumber}",
                synchronize=False,
            ),
            "symlink_style_required",
        ),
    ],
)
async def test_policy_validation_fails_closed(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    proposal: StoryArcPlacementPolicyInput,
    code: str,
) -> None:
    arc_id, _membership_id, _root_id, _canonical, _arc_root = await _seed_membership(
        db_factory, tmp_path
    )

    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as error:
            await StoryArcPlacementSyncService().update_policy(
                session,
                arc_id,
                expected_revision=1,
                proposal=proposal,
            )
    assert error.value.code == code


@pytest.mark.parametrize(
    "destination_parts",
    [
        pytest.param(("outside", "StoryArcs"), id="outside-root"),
        pytest.param(("library-sibling", "StoryArcs"), id="sibling-prefix"),
    ],
)
async def test_policy_rejects_destination_outside_selected_library_root(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    destination_parts: tuple[str, ...],
) -> None:
    arc_id, _membership_id, root_id, _canonical, _arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    destination = tmp_path.joinpath(*destination_parts)
    destination.mkdir(parents=True)

    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as error:
            await StoryArcPlacementSyncService().validate_policy(
                session,
                arc_id,
                _copy_policy(root_id, destination),
            )

    assert error.value.code == "destination_root_outside_library_root"
    assert error.value.category == "safety"


async def test_policy_accepts_nested_destination_within_selected_library_root(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, _membership_id, root_id, canonical, _arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    destination = canonical.parent / "Collections" / "StoryArcs"
    destination.mkdir(parents=True)

    async with db_factory() as session:
        policy = await StoryArcPlacementSyncService().validate_policy(
            session,
            arc_id,
            _copy_policy(root_id, destination),
        )

    assert policy.destination_root == str(destination.resolve())


@pytest.mark.parametrize(
    "root_state",
    [
        pytest.param("disabled", id="disabled"),
        pytest.param("reference-only", id="reference-only"),
        pytest.param("unavailable", id="unavailable"),
    ],
)
async def test_policy_rejects_root_that_is_not_a_live_managed_destination(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    root_state: str,
) -> None:
    arc_id, _membership_id, root_id, _canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    async with db_factory() as session:
        root = await session.get(LibraryRoot, root_id)
        assert root is not None
        if root_state == "disabled":
            root.enabled = False
        elif root_state == "reference-only":
            root.allow_managed_writes = False
        else:
            root.path = str(tmp_path / "offline-library")
        await session.commit()

    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as error:
            await StoryArcPlacementSyncService().validate_policy(
                session,
                arc_id,
                _copy_policy(root_id, arc_root),
            )

    assert error.value.code == "target_library_root_unavailable"
    assert error.value.category == "safety"


async def test_reference_only_policy_accepts_a_live_reference_only_root(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, _membership_id, root_id, _canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    async with db_factory() as session:
        root = await session.get(LibraryRoot, root_id)
        assert root is not None
        root.allow_referenced_registrations = True
        root.allow_managed_writes = False
        await session.commit()

    async with db_factory() as session:
        policy = await StoryArcPlacementSyncService().validate_policy(
            session,
            arc_id,
            StoryArcPlacementPolicyInput(
                mode=StoryArcPlacementPolicyMode.REFERENCE_ONLY,
                target_library_root_id=root_id,
                destination_root=str(arc_root),
                synchronize=True,
            ),
        )

    assert policy.mode is StoryArcPlacementPolicyMode.REFERENCE_ONLY
    assert policy.target_library_root_id == root_id


async def test_preview_and_copy_sync_preserve_exact_issue_and_are_idempotent(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )

    async with db_factory() as session:
        preview = await service.preview_arc(session, arc_id, limit=25, offset=0)
    assert preview.total == 1
    assert preview.items[0].membership_id == membership_id
    assert preview.items[0].target_path is not None
    assert "1000000" in preview.items[0].target_path
    assert "e+" not in preview.items[0].target_path.casefold()

    async with db_factory() as session:
        first = await service.sync_membership(session, arc_id, membership_id)
    assert first.outcome == "created"
    assert first.placement is not None
    target = Path(first.placement.placement_path)
    assert target.read_bytes() == canonical.read_bytes()
    assert canonical.exists()

    async with db_factory() as session:
        second = await service.sync_membership(session, arc_id, membership_id)
    assert second.outcome == "idempotent"
    assert second.placement is not None
    assert second.placement.id == first.placement.id
    assert target.read_bytes() == canonical.read_bytes()


async def test_preview_classifies_managed_current_missing_and_drifted_without_mutation(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        synchronized = await service.sync_membership(session, arc_id, membership_id)
    assert synchronized.placement is not None
    placement_id = synchronized.placement.id
    target = Path(synchronized.placement.placement_path)
    original_target = target.read_bytes()

    async with db_factory() as session:
        current = await service.preview_arc(session, arc_id, limit=1, offset=0)
    assert current.items[0].classification == "managed_current"
    assert current.items[0].placement_id == placement_id
    assert current.items[0].current_ownership == "managed"
    assert current.items[0].state == "already_represented"
    assert current.items[0].collision == "none"

    target.unlink()
    async with db_factory() as session:
        missing = await service.preview_arc(session, arc_id, limit=1, offset=0)
    assert missing.items[0].classification == "managed_missing"
    assert missing.items[0].placement_id == placement_id
    assert missing.items[0].state == "missing"
    assert missing.items[0].collision == "managed_missing"
    assert missing.items[0].inspection_code == "target_missing"
    assert not target.exists()

    target.write_bytes(b"user replacement")
    replacement = target.read_bytes()
    async with db_factory() as session:
        drifted = await service.preview_arc(session, arc_id, limit=1, offset=0)
    assert drifted.items[0].classification == "managed_drifted"
    assert drifted.items[0].placement_id == placement_id
    assert drifted.items[0].state == "drifted"
    assert drifted.items[0].collision == "different_content"
    assert drifted.items[0].inspection_code == "target_fingerprint_mismatch"
    assert target.read_bytes() == replacement
    assert canonical.read_bytes() == original_target

    async with db_factory() as session:
        persisted = await session.get(StoryArcPlacement, placement_id)
    assert persisted is not None
    assert persisted.state is StoryArcPlacementState.CURRENT
    assert persisted.last_result["status"] == "complete"


async def test_preview_classifies_referenced_current_missing_and_changed_read_only(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    reference = StoryArcPlacementPolicyInput(
        mode=StoryArcPlacementPolicyMode.REFERENCE_ONLY,
        target_library_root_id=root_id,
        destination_root=str(arc_root),
        synchronize=True,
    )
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=reference,
        )
        initial = await service.preview_arc(session, arc_id, limit=1, offset=0)
    target = Path(initial.items[0].target_path or "")
    target.parent.mkdir(parents=True)
    target.write_bytes(canonical.read_bytes())
    async with db_factory() as session:
        adopted = await service.sync_membership(
            session,
            arc_id,
            membership_id,
            adopt_identical_existing=True,
        )
    assert adopted.placement is not None
    placement_id = adopted.placement.id

    async with db_factory() as session:
        current = await service.preview_arc(session, arc_id, limit=1, offset=0)
    assert current.items[0].classification == "referenced_current"
    assert current.items[0].placement_id == placement_id
    assert current.items[0].current_ownership == "referenced"
    assert current.items[0].state == "already_represented"
    assert current.items[0].proposed_ownership == "referenced"

    target.unlink()
    async with db_factory() as session:
        missing = await service.preview_arc(session, arc_id, limit=1, offset=0)
    assert missing.items[0].classification == "referenced_missing"
    assert missing.items[0].state == "missing"
    assert missing.items[0].collision == "reference_missing"
    assert missing.items[0].inspection_code == "target_missing"
    assert not target.exists()

    target.write_bytes(b"changed referenced artifact")
    changed = target.read_bytes()
    async with db_factory() as session:
        drifted = await service.preview_arc(session, arc_id, limit=1, offset=0)
    assert drifted.items[0].classification == "referenced_drifted"
    assert drifted.items[0].state == "drifted"
    assert drifted.items[0].collision == "different_content"
    assert drifted.items[0].inspection_code == "target_fingerprint_mismatch"
    assert target.read_bytes() == changed

    async with db_factory() as session:
        persisted = await session.get(StoryArcPlacement, placement_id)
    assert persisted is not None
    assert persisted.state is StoryArcPlacementState.CURRENT
    assert persisted.last_result["status"] == "complete"


async def test_preview_detects_managed_representation_drift_without_rewriting_link(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    symlink_policy = StoryArcPlacementPolicyInput(
        mode=StoryArcPlacementPolicyMode.SYMLINK,
        target_library_root_id=root_id,
        destination_root=str(arc_root),
        symlink_style=StoryArcSymlinkStyle.RELATIVE,
        synchronize=True,
    )
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=symlink_policy,
        )
        synchronized = await service.sync_membership(session, arc_id, membership_id)
    assert synchronized.placement is not None
    target = Path(synchronized.placement.placement_path)
    assert target.is_symlink()
    target.unlink()
    target.symlink_to(canonical)
    absolute_link_target = target.readlink()
    assert absolute_link_target.is_absolute()

    async with db_factory() as session:
        drifted = await service.preview_arc(session, arc_id, limit=1, offset=0)
    assert drifted.items[0].classification == "managed_drifted"
    assert drifted.items[0].state == "drifted"
    assert drifted.items[0].collision == "representation_changed"
    assert drifted.items[0].inspection_code == "representation_changed"
    assert target.is_symlink()
    assert target.readlink() == absolute_link_target
    assert target.resolve(strict=True) == canonical.resolve(strict=True)


async def test_preview_distinguishes_untracked_identical_from_different_content(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, _membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        free = await service.preview_arc(session, arc_id, limit=1, offset=0)
    assert free.items[0].classification == "will_materialize"
    target = Path(free.items[0].target_path or "")
    target.parent.mkdir(parents=True)
    target.write_bytes(canonical.read_bytes())
    identical_inode = target.stat().st_ino

    async with db_factory() as session:
        identical = await service.preview_arc(session, arc_id, limit=1, offset=0)
    assert identical.items[0].classification == "untracked_identical"
    assert identical.items[0].placement_id is None
    assert identical.items[0].current_ownership is None
    assert identical.items[0].state == "blocked"
    assert identical.items[0].collision == "identical_unconfirmed"
    assert identical.items[0].inspection_code == "untracked_identical"
    assert identical.items[0].proposed_ownership == "referenced"
    assert target.stat().st_ino == identical_inode

    target.write_bytes(b"different user artifact")
    different = target.read_bytes()
    async with db_factory() as session:
        collision = await service.preview_arc(session, arc_id, limit=1, offset=0)
        placement_count = int(await session.scalar(select(func.count(StoryArcPlacement.id))) or 0)
    assert collision.items[0].classification == "different_content"
    assert collision.items[0].state == "blocked"
    assert collision.items[0].collision == "different_content"
    assert placement_count == 0
    assert target.read_bytes() == different


async def test_preview_loads_only_matching_placement_evidence_for_bounded_page(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        free = await service.preview_arc(session, arc_id, limit=1, offset=0)
    target = Path(free.items[0].target_path or "")
    target.parent.mkdir(parents=True)
    target.write_bytes(canonical.read_bytes())

    async with db_factory() as session:
        exact = StoryArcPlacement(
            issue_story_arc_id=membership_id,
            library_file_id=None,
            library_root_id=root_id,
            placement_path=str(target),
            mode=StoryArcPlacementMode.REFERENCE_ONLY,
            ownership=StoryArcPlacementOwnership.REFERENCED,
            source_kind=StoryArcSourceKind.PULLBOX,
            rendered_reading_order=1,
            policy_schema_version=1,
            source_fingerprint={},
            state=StoryArcPlacementState.CURRENT,
            last_result={},
        )
        session.add(exact)
        for index in range(25):
            session.add(
                StoryArcPlacement(
                    issue_story_arc_id=membership_id,
                    library_file_id=None,
                    library_root_id=root_id,
                    placement_path=str(arc_root / f"stale-{index}.cbz"),
                    mode=StoryArcPlacementMode.REFERENCE_ONLY,
                    ownership=StoryArcPlacementOwnership.REFERENCED,
                    source_kind=StoryArcSourceKind.PULLBOX,
                    rendered_reading_order=index + 2,
                    policy_schema_version=1,
                    source_fingerprint={},
                    state=StoryArcPlacementState.DRIFTED,
                    last_result={},
                )
            )
        await session.commit()
        exact_id = exact.id

    loaded_placement_ids: list[int] = []

    def record_load(placement: StoryArcPlacement, _context: object) -> None:
        loaded_placement_ids.append(placement.id)

    event.listen(StoryArcPlacement, "load", record_load)
    try:
        async with db_factory() as session:
            preview = await service.preview_arc(session, arc_id, limit=1, offset=0)
    finally:
        event.remove(StoryArcPlacement, "load", record_load)

    assert preview.total == 1
    assert preview.items[0].placement_id == exact_id
    assert loaded_placement_ids == [exact_id]


async def test_failed_copy_is_persisted_without_changing_canonical_state(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )

    def fail_copy(*_args: object, **_kwargs: object) -> object:
        from pullbox.services.story_arc_placement_service import StoryArcPlacementSafetyError

        raise StoryArcPlacementSafetyError("copy_failed", "Copy could not be published")

    monkeypatch.setattr(
        "pullbox.services.story_arc_placement_integration.execute_story_arc_placement",
        fail_copy,
    )
    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as failure:
            await service.sync_membership(session, arc_id, membership_id)
    assert failure.value.code == "copy_failed"
    assert canonical.read_bytes() == b"canonical archive"

    async with db_factory() as session:
        issue_count = int(await session.scalar(select(func.count(Issue.id))) or 0)
        file_count = int(await session.scalar(select(func.count(LibraryFile.id))) or 0)
        placement = await session.scalar(select(StoryArcPlacement))
        membership = await session.get(IssueStoryArc, membership_id)
    assert issue_count == 1
    assert file_count == 1
    assert placement is not None
    assert placement.state == StoryArcPlacementState.FAILED
    assert placement.last_result["error_code"] == "copy_failed"
    assert membership is not None
    assert membership.last_materialization_result["error_code"] == "copy_failed"


async def test_concurrent_sync_creates_one_row_and_one_artifact(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, _canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )

    async def synchronize() -> str:
        async with db_factory() as session:
            result = await service.sync_membership(session, arc_id, membership_id)
            return result.outcome

    outcomes = await asyncio.gather(synchronize(), synchronize())
    assert sorted(outcomes) == ["created", "idempotent"]
    async with db_factory() as session:
        assert int(await session.scalar(select(func.count(StoryArcPlacement.id))) or 0) == 1
        placement = await session.scalar(select(StoryArcPlacement))
    assert placement is not None
    assert placement.ownership == StoryArcPlacementOwnership.MANAGED
    assert len(list(arc_root.rglob("*.cbz"))) == 1


async def test_one_canonical_issue_can_sync_into_two_arcs(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    first_arc_id, first_membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    async with db_factory() as session:
        first_membership = await session.get(IssueStoryArc, first_membership_id)
        assert first_membership is not None
        second_arc = StoryArc(name="Night of the Owls", source_kind=StoryArcSourceKind.PULLBOX)
        second_membership = IssueStoryArc(
            story_arc=second_arc,
            issue_id=first_membership.issue_id,
            sequence_number=1,
            source_ordinal=1,
            resolution_state=StoryArcResolutionState.RESOLVED,
            source_kind=StoryArcSourceKind.PULLBOX,
            source_issue_number_text="1000000",
        )
        session.add(second_membership)
        await session.commit()
        second_arc_id = second_arc.id
        second_membership_id = second_membership.id

    service = StoryArcPlacementSyncService()
    for arc_id in (first_arc_id, second_arc_id):
        async with db_factory() as session:
            await service.update_policy(
                session,
                arc_id,
                expected_revision=1,
                proposal=_copy_policy(root_id, arc_root),
            )
    for arc_id, membership_id in (
        (first_arc_id, first_membership_id),
        (second_arc_id, second_membership_id),
    ):
        async with db_factory() as session:
            await service.sync_membership(session, arc_id, membership_id)

    assert canonical.read_bytes() == b"canonical archive"
    assert len(list(arc_root.rglob("*.cbz"))) == 2
    async with db_factory() as session:
        rows = list((await session.scalars(select(StoryArcPlacement))).all())
    assert len(rows) == 2
    assert {row.issue_story_arc_id for row in rows} == {
        first_membership_id,
        second_membership_id,
    }


async def test_explicit_adoption_keeps_identical_user_artifact_referenced(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        preview = await service.preview_arc(session, arc_id, limit=1, offset=0)
    target = Path(preview.items[0].target_path or "")
    target.parent.mkdir(parents=True)
    target.write_bytes(canonical.read_bytes())
    inode_before = target.stat().st_ino

    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as unconfirmed:
            await service.sync_membership(session, arc_id, membership_id)
    assert unconfirmed.value.code == "identical_unconfirmed"
    async with db_factory() as session:
        assert int(await session.scalar(select(func.count(StoryArcPlacement.id))) or 0) == 0

    async with db_factory() as session:
        adopted = await service.sync_membership(
            session,
            arc_id,
            membership_id,
            adopt_identical_existing=True,
        )
    assert adopted.outcome == "referenced_existing"
    assert adopted.placement is not None
    assert adopted.placement.ownership == StoryArcPlacementOwnership.REFERENCED
    assert target.stat().st_ino == inode_before


async def test_missing_managed_placement_can_be_repaired(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        synced = await service.sync_membership(session, arc_id, membership_id)
    assert synced.placement is not None
    target = Path(synced.placement.placement_path)
    target.unlink()

    async with db_factory() as session:
        repaired = await service.repair_placement(
            session,
            arc_id,
            synced.placement.id,
        )
    assert repaired.outcome == "created"
    assert target.read_bytes() == canonical.read_bytes()


async def test_managed_placement_can_be_removed_without_touching_canonical_file(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        synced = await service.sync_membership(session, arc_id, membership_id)
    assert synced.placement is not None
    target = Path(synced.placement.placement_path)

    async with db_factory() as session:
        removed = await service.remove_placement(
            session,
            arc_id,
            synced.placement.id,
            confirm_managed_artifact_removal=True,
        )

    assert removed.placement_id == synced.placement.id
    assert removed.ownership is StoryArcPlacementOwnership.MANAGED
    assert removed.artifact_removed is True
    assert removed.canonical_preserved is True
    assert removed.referenced_artifact_preserved is False
    assert canonical.read_bytes() == b"canonical archive"
    assert not target.exists()
    async with db_factory() as session:
        assert await session.get(StoryArcPlacement, synced.placement.id) is None
        membership = await session.get(IssueStoryArc, membership_id)
        assert membership is not None
        assert membership.sync_eligible is False

    async with db_factory() as session:
        recreated = await service.sync_membership(session, arc_id, membership_id)
    assert recreated.outcome == "created"
    assert target.read_bytes() == canonical.read_bytes()
    async with db_factory() as session:
        membership = await session.get(IssueStoryArc, membership_id)
        assert membership is not None
        assert membership.sync_eligible is True


@pytest.mark.parametrize("mode", ["copy", "hardlink", "symlink"])
@pytest.mark.parametrize("trash_available", [True, False])
async def test_managed_arc_removal_honors_configured_trash(
    db_factory: async_sessionmaker[AsyncSession], tmp_path: Path, mode: str, trash_available: bool
) -> None:
    from pullbox.ui.story_arc_presenters import _placement_state_view

    arc_id, member_id, root_id, canonical, destination = await _seed_membership(
        db_factory, tmp_path
    )
    trash = tmp_path / "trash"
    if trash_available:
        trash.mkdir()
    os.utime(canonical, (10, 10))
    original = canonical.stat()
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        session.add(SystemConfig(key="utility_trash_folder", value=str(trash), value_type="string"))
        await session.commit()
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=replace(
                _copy_policy(root_id, destination),
                mode=StoryArcPlacementPolicyMode(mode),
                symlink_style=StoryArcSymlinkStyle.RELATIVE if mode == "symlink" else None,
            ),
        )
        synced = await service.sync_membership(session, arc_id, member_id)
        placement = synced.placement
        assert placement is not None
        path = Path(placement.placement_path)
        link_text = os.readlink(path) if mode == "symlink" else None
        with pytest.raises(StoryArcPlacementIntegrationError, match="Trash settings changed"):
            await service.remove_placement(
                session,
                arc_id,
                placement.id,
                confirm_managed_artifact_removal=True,
                expected_trash_enabled=False,
            )
        assert path.read_bytes() == b"canonical archive"
        if not trash_available:
            with pytest.raises(StoryArcPlacementIntegrationError, match="trash"):
                await service.remove_placement(
                    session, arc_id, placement.id, confirm_managed_artifact_removal=True
                )
            assert path.read_bytes() == b"canonical archive"
            assert await session.get(StoryArcPlacement, placement.id) is not None
            page = await service.list_placements(session, arc_id, limit=1, offset=0)
            actions = _placement_state_view(page.items[0])
            assert actions.can_remove and not actions.can_repair and not actions.can_retry
            trash.mkdir()
        await service.remove_placement(
            session, arc_id, placement.id, confirm_managed_artifact_removal=True
        )
        backups = list(trash.rglob(path.name))
        assert len(backups) == 1
        backup = backups[0]
        receipt = (
            await session.get(IssueStoryArc, member_id, populate_existing=True)
        ).last_materialization_result
        assert receipt["trash_path"] == str(backup)
        assert receipt["original_path"] == str(path)
        if link_text is not None:
            assert backup.is_symlink()
            assert os.readlink(backup) == link_text
        else:
            assert backup.read_bytes() == b"canonical archive"
            assert not backup.samefile(canonical)
        assert backup.lstat().st_mtime_ns > original.st_mtime_ns
        assert not os.path.lexists(path)
    assert canonical.read_bytes() == b"canonical archive"
    assert canonical.stat().st_ino == original.st_ino
    assert canonical.stat().st_mtime_ns == original.st_mtime_ns


@pytest.mark.parametrize("hazard", ["symlink_parent", "registered_root", "disk_full"])
async def test_unusable_trash_never_falls_back_to_unlink(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hazard: str,
) -> None:
    import pullbox.services.story_arc_placement_service as filesystem

    arc_id, member_id, root_id, canonical, destination = await _seed_membership(
        db_factory, tmp_path
    )
    trash = tmp_path / "trash"
    outside = tmp_path / "other-files"
    trash.mkdir()
    outside.mkdir()
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        session.add(SystemConfig(key="utility_trash_folder", value=str(trash), value_type="string"))
        await session.commit()
        await service.update_policy(
            session, arc_id, expected_revision=1, proposal=_copy_policy(root_id, destination)
        )
        synced = await service.sync_membership(session, arc_id, member_id)
        assert synced.placement is not None
        path = Path(synced.placement.placement_path)
        if hazard == "symlink_parent":
            (trash / "Story Arcs").symlink_to(outside, target_is_directory=True)
        elif hazard == "registered_root":
            session.add(LibraryRoot(name="Other library", path=str(trash), enabled=True))
            await session.commit()
        else:

            def full(*args: object, **kwargs: object) -> None:
                raise OSError(28, "No space left on device")

            monkeypatch.setattr(filesystem, "_publish_copy_at", full)
        with pytest.raises(StoryArcPlacementIntegrationError, match="trash"):
            await service.remove_placement(
                session, arc_id, synced.placement.id, confirm_managed_artifact_removal=True
            )
        assert path.read_bytes() == canonical.read_bytes() == b"canonical archive"
        assert await session.get(StoryArcPlacement, synced.placement.id) is not None
        assert not list(outside.iterdir())


@pytest.mark.parametrize(
    ("change", "expected_code"),
    [
        ("disabled", "target_library_root_unavailable"),
        ("read_only", "target_library_root_unavailable"),
        ("rebound", "destination_root_outside_library_root"),
        ("canonical", "placement_registered_as_library_file"),
        ("referenced", "placement_registered_as_library_file"),
    ],
)
async def test_managed_cleanup_requires_current_root_and_exclusive_path_ownership(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    change: str,
    expected_code: str,
) -> None:
    arc_id, member_id, root_id, canonical, destination = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session, arc_id, expected_revision=1, proposal=_copy_policy(root_id, destination)
        )
        result = await service.sync_membership(session, arc_id, member_id)
        assert result.placement is not None
        pid = result.placement.id
        path = Path(result.placement.placement_path)
        inode = path.stat().st_ino
    async with db_factory.begin() as session:
        root = await session.get(LibraryRoot, root_id)
        assert root is not None
        if change == "disabled":
            root.enabled = False
        elif change == "read_only":
            root.allow_managed_writes = False
        elif change == "rebound":
            replacement = tmp_path / "other-library"
            replacement.mkdir()
            root.path = str(replacement)
        else:
            session.add(
                LibraryFile(
                    library_root=root,
                    file_path=str(path),
                    file_name=path.name,
                    file_size=path.stat().st_size,
                    file_modified_at=datetime.now(UTC),
                    file_format=FileFormat.CBZ,
                    storage_mode=LibraryFileStorageMode.REFERENCED
                    if change == "referenced"
                    else LibraryFileStorageMode.MANAGED,
                )
            )
    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as failure:
            await service.remove_placement(
                session, arc_id, pid, confirm_managed_artifact_removal=True
            )
        assert failure.value.code == expected_code
    assert path.read_bytes() == canonical.read_bytes() == b"canonical archive"
    assert path.stat().st_ino == inode
    async with db_factory() as session:
        tracked = await session.get(StoryArcPlacement, pid)
        assert tracked and tracked.operation_token is None
        assert tracked.last_result["target_fingerprint"]


@pytest.mark.parametrize(
    ("checkpoint_status", "checkpoint_token"),
    [
        ("published_pending_reconcile", "different-checkpoint-token"),
        ("prepared", "placement-operation-token"),
    ],
)
async def test_abandoned_publish_takeover_requires_exact_published_checkpoint(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    checkpoint_status: str,
    checkpoint_token: str,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        synchronized = await service.sync_membership(session, arc_id, membership_id)
        assert synchronized.placement is not None
        placement_id = int(synchronized.placement.id)
        placement = await session.get(StoryArcPlacement, placement_id)
        assert placement is not None
        target = Path(placement.placement_path)
        target_fingerprint = dict(placement.last_result)["target_fingerprint"]
        placement.operation_token = "placement-operation-token"
        placement.last_result = {
            "schema_version": 1,
            "status": checkpoint_status,
            "operation_token": checkpoint_token,
            "target_fingerprint": target_fingerprint,
        }
        await session.commit()

    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as blocked:
            await service.remove_placement(
                session,
                arc_id,
                placement_id,
                confirm_managed_artifact_removal=True,
                abandoned_published_operation_token="placement-operation-token",
            )

    assert blocked.value.code == "placement_published_operation_token_invalid"
    assert target.read_bytes() == canonical.read_bytes()
    async with db_factory() as session:
        retained = await session.get(StoryArcPlacement, placement_id)
        assert retained is not None
        assert retained.operation_token == "placement-operation-token"


async def test_live_published_checkpoint_requires_explicit_takeover_authority(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        synchronized = await service.sync_membership(session, arc_id, membership_id)
        assert synchronized.placement is not None
        placement_id = int(synchronized.placement.id)
        placement = await session.get(StoryArcPlacement, placement_id)
        assert placement is not None
        target = Path(placement.placement_path)
        target_fingerprint = dict(placement.last_result)["target_fingerprint"]
        placement.operation_token = "live-published-token"
        placement.last_result = {
            "schema_version": 1,
            "status": "published_pending_reconcile",
            "operation_token": "live-published-token",
            "target_fingerprint": target_fingerprint,
        }
        await session.commit()

    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as blocked:
            await service.remove_placement(
                session,
                arc_id,
                placement_id,
                confirm_managed_artifact_removal=True,
            )

    assert blocked.value.code == "placement_operation_in_progress"
    assert target.read_bytes() == canonical.read_bytes()


async def test_referenced_placement_record_removal_preserves_user_artifact(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        preview = await service.preview_arc(session, arc_id, limit=1, offset=0)
    target = Path(preview.items[0].target_path or "")
    target.parent.mkdir(parents=True)
    target.write_bytes(canonical.read_bytes())

    async with db_factory() as session:
        adopted = await service.sync_membership(
            session,
            arc_id,
            membership_id,
            adopt_identical_existing=True,
        )
    assert adopted.placement is not None
    assert adopted.placement.ownership is StoryArcPlacementOwnership.REFERENCED

    async with db_factory() as session:
        removed = await service.remove_placement(session, arc_id, adopted.placement.id)

    assert removed.ownership is StoryArcPlacementOwnership.REFERENCED
    assert removed.artifact_removed is False
    assert removed.canonical_preserved is True
    assert removed.referenced_artifact_preserved is True
    assert target.read_bytes() == canonical.read_bytes()
    async with db_factory() as session:
        assert await session.get(StoryArcPlacement, adopted.placement.id) is None
        membership = await session.get(IssueStoryArc, membership_id)
        assert membership is not None
        assert membership.sync_eligible is False

    async with db_factory() as session:
        readopted = await service.sync_membership(
            session,
            arc_id,
            membership_id,
            adopt_identical_existing=True,
        )
    assert readopted.placement is not None
    assert readopted.placement.ownership is StoryArcPlacementOwnership.REFERENCED
    assert target.read_bytes() == canonical.read_bytes()
    async with db_factory() as session:
        membership = await session.get(IssueStoryArc, membership_id)
        assert membership is not None
        assert membership.sync_eligible is True


async def test_referenced_forget_waits_for_in_flight_sync_and_cannot_be_undone(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pullbox.services.story_arc_placement_integration as integration

    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        preview = await service.preview_arc(session, arc_id, limit=1, offset=0)
    target = Path(preview.items[0].target_path or "")
    target.parent.mkdir(parents=True)
    target.write_bytes(canonical.read_bytes())
    async with db_factory() as session:
        adopted = await service.sync_membership(
            session,
            arc_id,
            membership_id,
            adopt_identical_existing=True,
        )
    assert adopted.placement is not None

    started = threading.Event()
    release = threading.Event()
    execute = integration.execute_story_arc_placement

    def delayed_execute(*args: object, **kwargs: object) -> object:
        started.set()
        assert release.wait(timeout=5)
        return execute(*args, **kwargs)

    monkeypatch.setattr(integration, "execute_story_arc_placement", delayed_execute)

    async def recheck_reference() -> object:
        async with db_factory() as session:
            return await service.sync_membership(session, arc_id, membership_id)

    async def forget_reference() -> object:
        async with db_factory() as session:
            return await service.remove_placement(session, arc_id, adopted.placement.id)

    sync_task = asyncio.create_task(recheck_reference())
    assert await asyncio.to_thread(started.wait, 5)
    forget_task = asyncio.create_task(forget_reference())
    await asyncio.sleep(0.05)
    forgot_before_sync_finished = forget_task.done()
    release.set()
    await sync_task
    removed = await forget_task

    assert forgot_before_sync_finished is False
    assert removed.referenced_artifact_preserved is True
    assert target.read_bytes() == canonical.read_bytes()
    async with db_factory() as session:
        assert await session.get(StoryArcPlacement, adopted.placement.id) is None
        membership = await session.get(IssueStoryArc, membership_id)
        assert membership is not None
        assert membership.sync_eligible is False


async def test_remounted_copies_recheck_without_writes_then_require_fresh_replacement_preview(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc, member, root, source, dest = await _seed_membership(db_factory, tmp_path)
    trash = tmp_path / "trash"
    trash.mkdir()
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        session.add(SystemConfig(key="utility_trash_folder", value=str(trash)))
        await service.update_policy(
            session, arc, expected_revision=1, proposal=_copy_policy(root, dest)
        )
        synced = await service.sync_membership(session, arc, member)
        assert synced.placement
        placement = await session.get(StoryArcPlacement, synced.placement.id)
        assert placement
        target = Path(placement.placement_path)
        old = target.stat()
        real = dict(placement.source_fingerprint)
        placement.source_fingerprint = {**real, "device": old.st_dev + 1}
        target_fp = placement.last_result["target_fingerprint"]
        placement.last_result = {
            **placement.last_result,
            "target_fingerprint": {**target_fp, "device": old.st_dev + 1},
        }
        await session.commit()
        rechecked = await service.sync_membership(session, arc, member)
        assert rechecked.outcome == "idempotent"
        assert rechecked.placement and rechecked.placement.source_fingerprint == real
        assert (target.stat().st_ino, target.stat().st_ctime_ns) == (old.st_ino, old.st_ctime_ns)
        source.write_bytes(b"complete replacement library issue")
        with pytest.raises(StoryArcPlacementIntegrationError, match=r"review|preview"):
            await service.sync_membership(session, arc, member)
        review = await service.preview_changed_copy(session, arc, member)
        assert review.source_size > review.target_size
        assert target.read_bytes() == b"canonical archive"
        source.write_bytes(b"newer replacement")
        for keep in (True, False):
            with pytest.raises(StoryArcPlacementIntegrationError):
                await service.resolve_changed_copy(session, arc, member, review.token, keep=keep)
        assert target.read_bytes() == b"canonical archive"
        review = await service.preview_changed_copy(session, arc, member)
        before = source.stat()
        await service.resolve_changed_copy(session, arc, member, review.token, keep=False)
        assert target.read_bytes() == source.read_bytes() == b"newer replacement"
        assert source.stat().st_ctime_ns == before.st_ctime_ns
        assert [p.read_bytes() for p in trash.rglob("*.cbz")] == [b"canonical archive"]


async def test_changed_managed_placement_is_not_removed(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        synced = await service.sync_membership(session, arc_id, membership_id)
    assert synced.placement is not None
    target = Path(synced.placement.placement_path)
    target.write_bytes(b"user changed this arc artifact")

    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as blocked:
            await service.remove_placement(
                session,
                arc_id,
                synced.placement.id,
                confirm_managed_artifact_removal=True,
            )

    assert blocked.value.code == "fingerprint_mismatch"
    assert blocked.value.category == "safety"
    assert canonical.read_bytes() == b"canonical archive"
    assert target.read_bytes() == b"user changed this arc artifact"
    async with db_factory() as session:
        assert await session.get(StoryArcPlacement, synced.placement.id) is not None


@pytest.mark.parametrize("trash_state", ["off", "retained", "changed", "missing"])
async def test_managed_removal_recovers_after_unlink_before_database_checkpoint(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trash_state: str,
) -> None:
    import pullbox.services.story_arc_placement_integration as integration

    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        synced = await service.sync_membership(session, arc_id, membership_id)
    assert synced.placement is not None
    target = Path(synced.placement.placement_path)
    checkpoint = integration._delete_removed_placement_checkpoint
    trash = tmp_path / "trash"
    if trash_state != "off":
        trash.mkdir()
        async with db_factory.begin() as session:
            session.add(
                SystemConfig(key="utility_trash_folder", value=str(trash), value_type="string")
            )

    async def crash_after_unlink(*_args: object, **_kwargs: object) -> None:
        raise StoryArcPlacementIntegrationError(
            "remove_checkpoint_interrupted",
            "Simulated crash after managed placement unlink",
            category="conflict",
        )

    monkeypatch.setattr(
        integration,
        "_delete_removed_placement_checkpoint",
        crash_after_unlink,
    )
    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError, match="Simulated crash"):
            await service.remove_placement(
                session,
                arc_id,
                synced.placement.id,
                confirm_managed_artifact_removal=True,
            )
    assert not target.exists()
    assert canonical.read_bytes() == b"canonical archive"

    async with db_factory() as session:
        prepared = await session.get(StoryArcPlacement, synced.placement.id)
        assert prepared is not None
        assert prepared.last_result["status"] == "remove_prepared"
        prepared.updated_at = datetime.now(UTC) - timedelta(minutes=10)
        await session.commit()

    monkeypatch.setattr(
        integration,
        "_delete_removed_placement_checkpoint",
        checkpoint,
    )
    if trash_state in {"changed", "missing"}:
        (backup,) = trash.rglob(target.name)
        if trash_state == "changed":
            backup.write_bytes(b"unrelated file")
        else:
            backup.unlink()
        async with db_factory() as session:
            with pytest.raises(StoryArcPlacementIntegrationError, match="trash"):
                await service.remove_placement(
                    session, arc_id, synced.placement.id, confirm_managed_artifact_removal=True
                )
            assert await session.get(StoryArcPlacement, synced.placement.id) is not None
        assert canonical.read_bytes() == b"canonical archive"
        return
    async with db_factory() as session:
        recovered = await service.remove_placement(
            session,
            arc_id,
            synced.placement.id,
            confirm_managed_artifact_removal=True,
        )
    assert recovered.artifact_removed is (trash_state == "retained")
    if trash_state == "retained":
        assert list(trash.rglob(target.name)) == [recovered.trash_path]
        assert recovered.trash_path is not None
        assert recovered.trash_path.read_bytes() == b"canonical archive"
    assert canonical.read_bytes() == b"canonical archive"
    async with db_factory() as session:
        assert await session.get(StoryArcPlacement, synced.placement.id) is None


async def test_managed_policy_destination_change_is_blocked_until_migrated(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, _canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
        await service.sync_membership(session, arc_id, membership_id)

    replacement_root = arc_root.parent / "ReplacementStoryArcs"
    replacement_root.mkdir()
    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as blocked:
            await service.update_policy(
                session,
                arc_id,
                expected_revision=2,
                proposal=_copy_policy(root_id, replacement_root),
            )
    assert blocked.value.code == "managed_policy_change_requires_migration"
    assert blocked.value.category == "conflict"


async def test_publish_checkpoint_recovers_after_reconcile_crash(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pullbox.services.story_arc_placement_integration as integration

    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )

    reconcile = integration._reconcile_result

    async def crash_after_publish(*_args: object, **_kwargs: object) -> object:
        raise StoryArcPlacementIntegrationError(
            "reconcile_interrupted",
            "Simulated crash after filesystem publish",
            category="conflict",
        )

    monkeypatch.setattr(integration, "_reconcile_result", crash_after_publish)
    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError, match="Simulated crash"):
            await service.sync_membership(session, arc_id, membership_id)

    target = next(arc_root.rglob("*.cbz"))
    assert target.read_bytes() == canonical.read_bytes()
    async with db_factory() as session:
        prepared = await session.scalar(select(StoryArcPlacement))
    assert prepared is not None
    assert prepared.last_result["status"] == "published_pending_reconcile"
    assert prepared.source_fingerprint
    assert prepared.last_result["target_fingerprint"]

    monkeypatch.setattr(integration, "_reconcile_result", reconcile)
    async with db_factory() as session:
        recovered = await service.sync_membership(session, arc_id, membership_id)
    assert recovered.outcome == "idempotent"
    assert recovered.placement is not None
    assert recovered.placement.ownership == StoryArcPlacementOwnership.MANAGED
    assert len(list(arc_root.rglob("*.cbz"))) == 1


async def test_prepared_ownership_recovers_after_publish_before_checkpoint_crash(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restart must recover the publish/checkpoint crash window safely."""
    import pullbox.services.story_arc_placement_integration as integration

    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )

    checkpoint = integration._persist_published_checkpoint

    async def crash_before_checkpoint(*_args: object, **_kwargs: object) -> None:
        raise StoryArcPlacementIntegrationError(
            "checkpoint_interrupted",
            "Simulated crash before the published checkpoint",
            category="conflict",
        )

    monkeypatch.setattr(integration, "_persist_published_checkpoint", crash_before_checkpoint)
    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError, match="Simulated crash"):
            await service.sync_membership(session, arc_id, membership_id)

    target = next(arc_root.rglob("*.cbz"))
    assert target.read_bytes() == canonical.read_bytes()
    async with db_factory() as session:
        prepared = await session.scalar(select(StoryArcPlacement))
    assert prepared is not None
    assert prepared.last_result["status"] == "prepared"
    assert prepared.source_fingerprint

    # A normal concurrent caller must not steal a live reservation.  Simulate
    # startup reconciliation after the prior process lease has expired.
    async with db_factory() as session:
        stale = await session.get(StoryArcPlacement, prepared.id)
        assert stale is not None
        stale.updated_at = datetime.now(UTC) - timedelta(minutes=10)
        await session.commit()

    monkeypatch.setattr(integration, "_persist_published_checkpoint", checkpoint)
    async with db_factory() as session:
        recovered = await service.sync_membership(session, arc_id, membership_id)
    assert recovered.outcome == "referenced_existing"
    assert recovered.placement is not None
    assert recovered.placement.ownership == StoryArcPlacementOwnership.REFERENCED
    assert recovered.placement.state == StoryArcPlacementState.CURRENT
    assert len(list(arc_root.rglob("*.cbz"))) == 1


async def test_cancelled_sync_is_truthful_and_publishes_nothing(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )

    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as cancelled:
            await service.sync_membership(
                session,
                arc_id,
                membership_id,
                cancellation_requested=lambda: True,
            )
    assert cancelled.value.code == "cancelled"
    assert cancelled.value.category == "cancelled"
    assert canonical.read_bytes() == b"canonical archive"
    assert not list(arc_root.rglob("*.cbz"))
    async with db_factory() as session:
        placement = await session.scalar(select(StoryArcPlacement))
        membership = await session.get(IssueStoryArc, membership_id)
    assert placement is None
    assert membership is not None
    assert membership.last_materialization_result["error_category"] == "cancelled"


async def test_task_cancellation_waits_for_publish_checkpoint_and_reconciliation(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import pullbox.services.story_arc_placement_integration as integration

    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )

    started = threading.Event()
    release = threading.Event()
    execute = integration.execute_story_arc_placement

    def delayed_execute(*args: object, **kwargs: object) -> object:
        started.set()
        assert release.wait(timeout=5)
        return execute(*args, **kwargs)

    monkeypatch.setattr(integration, "execute_story_arc_placement", delayed_execute)
    async with db_factory() as session:
        task = asyncio.create_task(service.sync_membership(session, arc_id, membership_id))
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert canonical.read_bytes() == b"canonical archive"
    assert len(list(arc_root.rglob("*.cbz"))) == 1
    async with db_factory() as session:
        placement = await session.scalar(select(StoryArcPlacement))
    assert placement is not None
    assert placement.state == StoryArcPlacementState.CURRENT
    assert placement.last_result["status"] == "complete"
    assert placement.last_result["target_fingerprint"]


async def test_logical_and_reference_only_have_distinct_safe_sync_semantics(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, membership_id, root_id, canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    service = StoryArcPlacementSyncService()
    logical = StoryArcPlacementPolicyInput(
        mode=StoryArcPlacementPolicyMode.LOGICAL,
        target_library_root_id=None,
        destination_root=None,
        synchronize=False,
    )
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=logical,
        )
        preview = await service.preview_arc(session, arc_id, limit=1, offset=0)
    assert preview.items[0].mode == "logical"
    assert preview.items[0].target_path is None
    async with db_factory() as session:
        logical_result = await service.sync_membership(session, arc_id, membership_id)
    assert logical_result.outcome == "logical"
    assert logical_result.placement is None

    reference = StoryArcPlacementPolicyInput(
        mode=StoryArcPlacementPolicyMode.REFERENCE_ONLY,
        target_library_root_id=root_id,
        destination_root=str(arc_root),
        synchronize=True,
    )
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=2,
            proposal=reference,
        )
    target = arc_root / "Court of Owls" / ("001 - Batman 1000000 - The Court of Owls.cbz")
    target.parent.mkdir(parents=True)
    target.write_bytes(canonical.read_bytes())
    async with db_factory() as session:
        reference_preview = await service.preview_arc(session, arc_id, limit=1, offset=0)
    assert reference_preview.items[0].mode == "reference_only"
    assert reference_preview.items[0].target_path == str(target)
    assert reference_preview.items[0].proposed_ownership == "referenced"

    async with db_factory() as session:
        with pytest.raises(StoryArcPlacementIntegrationError) as confirmation:
            await service.sync_membership(session, arc_id, membership_id)
    assert confirmation.value.code == "reference_adoption_required"
    async with db_factory() as session:
        adopted = await service.sync_membership(
            session,
            arc_id,
            membership_id,
            adopt_identical_existing=True,
        )
    assert adopted.outcome == "referenced_existing"
    assert adopted.placement is not None
    assert adopted.placement.ownership == StoryArcPlacementOwnership.REFERENCED
    assert target.read_bytes() == canonical.read_bytes()


async def test_preview_and_placement_lists_are_server_paginated(
    db_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
) -> None:
    arc_id, first_membership_id, root_id, _canonical, arc_root = await _seed_membership(
        db_factory, tmp_path
    )
    membership_ids = [first_membership_id]
    async with db_factory() as session:
        arc = await session.get(StoryArc, arc_id)
        root = await session.get(LibraryRoot, root_id)
        series = await session.scalar(select(Series).limit(1))
        assert arc is not None and root is not None and series is not None
        for number in (2, 3):
            canonical = tmp_path / "library" / f"Batman {number}.cbz"
            canonical.write_bytes(f"canonical {number}".encode())
            issue = Issue(
                series=series,
                issue_number=float(number),
                issue_number_text=str(number),
                title=f"Part {number}",
            )
            library_file = LibraryFile(
                file_path=str(canonical),
                file_name=canonical.name,
                file_size=canonical.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(UTC),
                match_confidence=MatchConfidence.HIGH,
                issue=issue,
                library_root=root,
            )
            membership = IssueStoryArc(
                story_arc=arc,
                issue=issue,
                sequence_number=number,
                source_ordinal=number,
                resolution_state=StoryArcResolutionState.RESOLVED,
                source_kind=StoryArcSourceKind.PULLBOX,
                source_issue_number_text=str(number),
            )
            session.add_all([library_file, membership])
            await session.flush()
            membership_ids.append(membership.id)
        await session.commit()

    service = StoryArcPlacementSyncService()
    async with db_factory() as session:
        await service.update_policy(
            session,
            arc_id,
            expected_revision=1,
            proposal=_copy_policy(root_id, arc_root),
        )
    async with db_factory() as session:
        preview = await service.preview_arc(session, arc_id, limit=1, offset=1)
    assert preview.total == 3
    assert preview.limit == 1
    assert preview.offset == 1
    assert preview.has_more is True
    assert [item.membership_id for item in preview.items] == [membership_ids[1]]

    for membership_id in membership_ids:
        async with db_factory() as session:
            await service.sync_membership(session, arc_id, membership_id)
    async with db_factory() as session:
        placements = await service.list_placements(session, arc_id, limit=1, offset=1)
    assert placements.total == 3
    assert placements.limit == 1
    assert placements.offset == 1
    assert placements.has_more is True
    assert placements.items[0].issue_story_arc_id == membership_ids[1]
