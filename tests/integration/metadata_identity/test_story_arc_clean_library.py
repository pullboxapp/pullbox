"""Clean Library changes canonical files, never ownership of their Story Arc entries."""

import hashlib
import os
import shutil
from pathlib import Path
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.core.story_arc_naming import DEFAULT_STORY_ARC_FILE_TEMPLATE
from pullbox.models import Issue, LibraryRoot, SystemConfig
from pullbox.models.import_job import ImportJob, ImportJobStatus, ImportSourceType
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.story_arc import StoryArc, StoryArcPlacement, StoryArcPlacementState
from pullbox.models.user import User
from pullbox.services.import_catalog_hydration import run_pending_catalog_hydration
from pullbox.services.story_arc_placement_integration import (
    StoryArcPlacementPolicyInput,
    StoryArcPlacementSyncService,
)
from pullbox.services.story_arc_service import StoryArcService
from pullbox.services.story_arc_sync_queue import process_story_arc_sync_work
from pullbox.services.story_arc_sync_recovery import (
    load_story_arc_file_sync_status,
    retry_story_arc_files,
)
from tests.integration.metadata_identity.test_clean_library_continuity import change_bytes
from tests.integration.metadata_identity.test_clean_library_qualification import (
    _check_archive,
    _clean,
    _files,
    _reference,
)
from tests.integration.metadata_identity.test_import_paired_pipeline import run_pipeline_import


async def _add_arcs(factory, root, file, *, label, template):
    records = []
    dest = root / "arcs"
    dest.mkdir(exist_ok=True)
    for mode in ("copy", "hardlink", "relative", "absolute"):
        async with factory() as db:
            root_id = await db.scalar(select(LibraryRoot.id).where(LibraryRoot.path == str(root)))
            service = StoryArcService()
            arc = await service.create(db, name=f"{label} {mode}")
            member = await service.add_membership(
                db, arc.id, issue_id=file.issue_id, sequence_number=1
            )
            style = mode if mode in {"absolute", "relative"} else None
            await StoryArcPlacementSyncService().update_policy(
                db,
                arc.id,
                expected_revision=arc.revision,
                proposal=StoryArcPlacementPolicyInput(
                    mode="symlink" if style else mode,
                    symlink_style=style,
                    target_library_root_id=root_id,
                    destination_root=str(dest),
                    file_template=template,
                    synchronize=True,
                ),
            )
            records.append((arc.id, member.id, file.id, mode))
    return records


async def _check_files(factory, dest, arcs):
    result = await process_story_arc_sync_work(session_factory=factory)
    assert (await process_story_arc_sync_work(session_factory=factory)).claimed == 0
    async with factory() as db:
        files = {file.id: file for file in await _files(db)}
        paths = set()
        for aid, mid, fid, mode in arcs:
            file = files[fid]
            row = await db.scalar(
                select(StoryArcPlacement).where(StoryArcPlacement.issue_story_arc_id == mid)
            )
            status = await load_story_arc_file_sync_status(db, aid)
            assert row.library_file_id == fid and row.state is StoryArcPlacementState.CURRENT, (
                mode,
                row.last_result.get("error_code"),
            )
            assert status.completed == status.total == 1 and not status.review_count
            path = Path(row.placement_path)
            paths.add(path)
            source = Path(file.file_path)
            assert path.suffix == source.suffix
            assert path.read_bytes() == source.read_bytes()
            assert path.samefile(source) == (mode != "copy")
            assert path.is_symlink() == (mode in {"relative", "absolute"})
            if path.is_symlink():
                assert Path(os.readlink(path)).is_absolute() == (mode == "absolute")
                assert path.resolve(strict=True) == source
            assert (
                row.source_fingerprint["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
            )
            assert "canonical_change" not in row.last_result
        assert result.failed == result.retrying == 0
        assert {p for p in (dest / "arcs").rglob("*") if p.is_symlink() or p.is_file()} == paths


async def _setup(factory, tmp_path, monkeypatch, fmt, case):
    if fmt == "cbr" and not shutil.which("unrar"):
        pytest.skip("Native UnRAR required in Docker")
    job, originals, dest, service, _, _ = await run_pipeline_import(
        factory,
        tmp_path,
        monkeypatch,
        source_type=ImportSourceType.FILESYSTEM,
        in_place=True,
        source_format=fmt,
    )
    assert await run_pending_catalog_hydration(factory, series_service=service._series_service) == 1
    trash = tmp_path / "trash"
    trash.mkdir()
    async with factory.begin() as db:
        db.add(User(id=73, username="organizer", password_hash="unused"))
        db.add(SystemConfig(key="utility_trash_folder", value=str(trash)))
        if case == "plain":
            for key in (
                "convert_to_preferred_format_on_import",
                "update_embedded_comicinfo_from_match_on_import",
            ):
                (await db.get(SystemConfig, key)).value = "false"
        before = await _files(db)
    template = (
        DEFAULT_STORY_ARC_FILE_TEMPLATE
        if case == "title"
        else "{ReadingOrder:03d} - {Series} {IssueNumber}"
    )
    arcs = await _add_arcs(factory, dest, before[0], label="Existing", template=template)
    await _check_files(factory, dest, arcs)
    return job, originals, dest, service, before, template, arcs


@pytest.mark.usefixtures("paired_import_writer_setting")
@pytest.mark.parametrize("fmt", ["cbz", "cbr"])
@pytest.mark.parametrize(
    ("case", "paired_import_writer_setting"),
    [
        ("plain", True),
        ("paired", True),
        ("title", True),
        ("early-rollback", True),
        ("single", False),
    ],
    indirect=["paired_import_writer_setting"],
)
async def test_clean_library_arc_round_trip(identity_probe_db, tmp_path, monkeypatch, fmt, case):
    _, factory, _ = identity_probe_db
    job, originals, dest, service, before, template, arcs = await _setup(
        factory, tmp_path, monkeypatch, fmt, case
    )
    refs = [_reference(f) for f in before]
    clean_id = await _clean(factory, service, job, dest, sum(map(len, originals.values())))
    async with factory() as db:
        managed = await _files(db)
        for file, original in zip(managed, before, strict=True):
            assert file.storage_mode is LibraryFileStorageMode.MANAGED
            if case == "plain":
                assert Path(file.file_path).read_bytes() == originals[Path(original.file_path)]
            elif case == "single":
                assert (
                    file.file_hash == hashlib.sha256(Path(file.file_path).read_bytes()).hexdigest()
                )
                with ZipFile(file.file_path) as archive:
                    assert archive.testzip() is None
                    assert b"My local title" in archive.read("ComicInfo.xml")
                    assert "MetronInfo.xml" not in archive.namelist()
            else:
                _check_archive(Path(file.file_path), file)
    if case != "early-rollback":
        arcs += await _add_arcs(factory, dest, managed[1], label="Added", template=template)
        await _check_files(factory, dest, arcs)
    async with factory() as db:
        assert await service.rollback_import(db, clean_id)
        await db.commit()
    async with factory() as db:
        assert (await db.get(ImportJob, clean_id)).status is ImportJobStatus.ROLLED_BACK
        assert [_reference(f) for f in await _files(db)] == refs
        assert all(issue.status is IssueStatus.OWNED for issue in await db.scalars(select(Issue)))
    await _check_files(factory, dest, arcs)
    async with factory.begin() as db:
        for aid, *_ in arcs:
            arc = await db.get(StoryArc, aid)
            assert await retry_story_arc_files(db, aid, expected_revision=arc.revision) == 0
    assert all(p.read_bytes() == data for p, data in originals.items())


@pytest.mark.usefixtures("paired_import_writer_setting")
@pytest.mark.parametrize("changed", ["arc-copy", "restored-inode", "restored-content"])
async def test_rollback_does_not_reuse_completion_after_change(
    identity_probe_db, tmp_path, monkeypatch, changed
):
    _, factory, _ = identity_probe_db
    job, originals, dest, service, before, _, arcs = await _setup(
        factory, tmp_path, monkeypatch, "cbz", "paired"
    )
    aid, mid, _, _ = arcs[0]
    async with factory() as db:
        copy = Path(
            await db.scalar(
                select(StoryArcPlacement.placement_path).where(
                    StoryArcPlacement.issue_story_arc_id == mid
                )
            )
        )
    if changed == "arc-copy":
        change_bytes(copy)
        edited = copy.read_bytes()
    clean_id = await _clean(factory, service, job, dest, sum(map(len, originals.values())))
    result = await process_story_arc_sync_work(session_factory=factory)
    assert result.failed == (1 if changed == "arc-copy" else 0)
    if changed == "arc-copy":
        assert copy.read_bytes() == edited
    saved = copy.read_bytes()
    async with factory() as db:
        assert await service.rollback_import(db, clean_id)
        await db.commit()
    source = Path(before[0].file_path)
    if changed == "restored-inode":
        replacement = source.with_suffix(".replacement")
        shutil.copy2(source, replacement)
        replacement.replace(source)
    elif changed == "restored-content":
        change_bytes(source)
    async with factory() as db:
        status = await load_story_arc_file_sync_status(db, aid)
        assert status.completed == 0 and status.pending == 1
    await process_story_arc_sync_work(session_factory=factory)
    async with factory() as db:
        status = await load_story_arc_file_sync_status(db, aid)
        assert status.completed == 0 and status.failed == 1
    assert copy.read_bytes() == saved
