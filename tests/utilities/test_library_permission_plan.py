"""The permission plan is a review of managed objects, not a recursive chmod."""

import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import ValidationError
from pullbox.models.library import FileFormat, LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.utilities import router
from pullbox.utilities.executors.library_permissions import LibraryPermissionsExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType, UtilityJobItem
from pullbox.utilities.preview_builders import build_library_permissions_preview
from pullbox.utilities.schemas import JobCreateRequest, LibraryPermissionsPreviewRequest

pytestmark = pytest.mark.asyncio


def put(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"original")
    path.chmod(0o600)
    return path


def record(root: LibraryRoot, path: Path, *, reference: bool = False) -> LibraryFile:
    return LibraryFile(
        file_path=str(path),
        file_name=path.name,
        file_size=path.stat().st_size,
        file_format=FileFormat.CBZ,
        file_modified_at=datetime.now(UTC),
        library_root_id=root.id,
        storage_mode=LibraryFileStorageMode.REFERENCED
        if reference
        else LibraryFileStorageMode.MANAGED,
    )


@pytest.fixture
async def library(db_session: AsyncSession, tmp_path: Path) -> LibraryRoot:
    root = LibraryRoot(path=str(tmp_path / "library"), name="Library")
    db_session.add(root)
    await db_session.flush()
    db_session.add(record(root, put(Path(root.path) / "nested" / "Series" / "issue.cbz")))
    await db_session.flush()
    return root


async def test_managed_scope_and_artwork_opt_in(
    db_session: AsyncSession, library: LibraryRoot
) -> None:
    base = Path(library.path)
    series = base / "nested" / "Series"
    series.chmod(0o700)
    side = put(series / "series.json")
    side.chmod(0o644)
    art = put(base / ".covers" / "1" / "series.jpg")
    put(base / ".covers" / "1" / ".upload.tmp")
    put(series / "not-managed.cbz")
    put(series / "notes.txt")
    db_session.add(LibraryRoot(path=str(series.parent), name="Nested"))
    denied = LibraryRoot(path=str(base / "other"), name="Protected", allow_managed_writes=False)
    db_session.add(denied)
    await db_session.flush()
    for relative in ("other/1.cbz", ".trash/old.cbz", ".pullbox-metadata-stage-x/a.cbz"):
        db_session.add(record(library, put(base / relative)))
    ref = put(base / "shared" / "reference.cbz")
    db_session.add(record(library, ref, reference=True))
    db_session.add(record(library, put(ref.parent / "ok.cbz")))
    await db_session.flush()
    preview = await build_library_permissions_preview(
        LibraryPermissionsPreviewRequest(), session=db_session
    )
    assert {i.file_path for i in preview.items} == {
        str(series),
        str(series / "issue.cbz"),
        str(side),
        str(ref.parent / "ok.cbz"),
    }
    assert preview.item_count == 4
    assert preview.change_count == 3
    assert preview.unchanged_count == 1
    assert preview.preview_token
    assert next(i for i in preview.items if i.name == "issue.cbz").current_mode == "600"
    more = await build_library_permissions_preview(
        LibraryPermissionsPreviewRequest(include_artwork=True), session=db_session
    )
    assert str(art) in {i.file_path for i in more.items}
    assert all(i.name != ".upload.tmp" for i in more.items)
    assert more.preview_token != preview.preview_token


async def test_selected_links_are_not_followed(
    db_session: AsyncSession, library: LibraryRoot
) -> None:
    base = Path(library.path)
    link = base / "shortcut.cbz"
    link.symlink_to(base / "nested" / "Series" / "issue.cbz")
    with pytest.raises(ValidationError, match="symlink"):
        await build_library_permissions_preview(
            LibraryPermissionsPreviewRequest(scope="files", file_paths=[str(link)]),
            session=db_session,
        )


async def test_dry_run_does_not_probe_or_prune(
    db_session: AsyncSession, library: LibraryRoot, monkeypatch: pytest.MonkeyPatch
) -> None:
    prune = Mock(side_effect=AssertionError("dry run attempted trash cleanup"))
    monkeypatch.setattr(router, "_enforce_utility_trash_retention", prune)
    monkeypatch.setattr(router, "_schedule_dispatch", Mock())
    manager = JobQueueManager(Mock())
    manager.register_executor(JobType.LIBRARY_PERMISSIONS, LibraryPermissionsExecutor)
    monkeypatch.setattr(router, "_get_manager", lambda: manager)
    cfg = {"scope": "library", "run_mode": "dry_run"}
    before = Path(library.path).stat().st_mtime_ns
    await router.create_job(
        JobCreateRequest(job_type="library_permissions", display_name="Preview", config=cfg),
        SimpleNamespace(username="test"),
        db_session,
    )
    await LibraryPermissionsExecutor().build_job_context(db_session, cfg)
    assert Path(library.path).stat().st_mtime_ns == before
    prune.assert_not_called()


@pytest.mark.parametrize(
    "change", ["late", "replace", "mode", "scope", "missing_token", "injected"]
)
async def test_apply_requires_exact_preview(
    db_session: AsyncSession, library: LibraryRoot, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(library.path)
    preview = await build_library_permissions_preview(
        LibraryPermissionsPreviewRequest(), session=db_session
    )
    cfg = dict(
        run_mode="apply", scope="library", confirm_apply=True, preview_token=preview.preview_token
    )
    if change == "late":
        db_session.add(record(library, put(root / "nested" / "Series" / "late.cbz")))
        await db_session.flush()
    elif change == "replace":
        put(root / "new").replace(root / "nested" / "Series" / "issue.cbz")
    elif change == "mode":
        cfg["file_mode"] = "640"
    elif change == "scope":
        cfg["include_artwork"] = True
    elif change == "injected":
        cfg["items"] = [{"file_path": str(root / "other.cbz")}]
    else:
        del cfg["preview_token"]
    manager = JobQueueManager(Mock())
    manager.register_executor(JobType.LIBRARY_PERMISSIONS, LibraryPermissionsExecutor)
    monkeypatch.setattr(router, "_get_manager", lambda: manager)
    monkeypatch.setattr(router, "_schedule_dispatch", Mock())
    with pytest.raises(ValidationError, match=r"(?i)preview"):
        await router.create_job(
            JobCreateRequest(job_type="library_permissions", display_name="Apply", config=cfg),
            SimpleNamespace(username="test"),
            db_session,
        )
    assert await db_session.scalar(select(UtilityJobItem)) is None


@pytest.mark.parametrize(
    "change", ["same", "replaced", "edited", "hardlink", "mode", "referenced", "disabled"]
)
async def test_frozen_target_rechecked_before_chmod(
    db_session: AsyncSession, library: LibraryRoot, change: str
) -> None:
    from pullbox.utilities.permission_plan import approved_changes

    base = Path(library.path)
    path = base / "nested" / "Series" / "issue.cbz"
    preview = await build_library_permissions_preview(
        LibraryPermissionsPreviewRequest(), session=db_session
    )
    cfg = dict(
        scope="library", run_mode="apply", confirm_apply=True, preview_token=preview.preview_token
    )
    [item] = await approved_changes(db_session, cfg)
    if change == "replaced":
        put(base / "replacement").replace(path)
    if change == "edited":
        path.write_bytes(b"new data")
    if change == "mode":
        path.chmod(0o640)
    if change == "hardlink":
        os.link(path, base / "hardlink")
    if change == "referenced":
        comic = await db_session.scalar(
            select(LibraryFile).where(LibraryFile.file_path == str(path))
        )
        assert comic
        comic.storage_mode = LibraryFileStorageMode.REFERENCED
    if change == "disabled":
        library.allow_managed_writes = False
    await db_session.flush()
    executor = LibraryPermissionsExecutor()
    context = await executor.build_job_context(db_session, cfg)
    result = executor.process_item(item, cfg, context)
    assert stat.S_IMODE(path.stat().st_mode) == (
        0o644 if change == "same" else 0o640 if change == "mode" else 0o600
    )
    assert result.result.value == ("completed" if change == "same" else "skipped")


async def test_arc_copy_must_be_current_managed_and_opted_in(library: LibraryRoot) -> None:
    from pullbox.utilities.permission_plan import _inventory, plan_items

    main = Path(library.path)
    entries = [
        ("copy", "managed", "current"),
        ("reference_only", "referenced", "current"),
        ("copy", "managed", "drifted"),
        ("hardlink", "managed", "current"),
    ]
    arcs = [
        (i, str(put(main / "Arcs" / f"{i}.cbz")), mode, own, state, library.id)
        for i, (mode, own, state) in enumerate(entries)
    ]
    scope = _inventory([(library.id, str(main), True, True)], {}, [], arcs)
    assert not plan_items({}, scope)
    assert [i["file_path"] for i in plan_items({"include_arc_copies": True}, scope)] == [arcs[0][1]]


async def test_submitted_apply_queues_only_reviewed_changes(
    db_session: AsyncSession, library: LibraryRoot, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = Path(library.path)
    folder = root / "nested" / "Series"
    folder.chmod(0o755)
    preview = await build_library_permissions_preview(
        LibraryPermissionsPreviewRequest(), session=db_session
    )
    manager = JobQueueManager(Mock())
    manager.register_executor(JobType.LIBRARY_PERMISSIONS, LibraryPermissionsExecutor)
    monkeypatch.setattr(router, "_get_manager", lambda: manager)
    monkeypatch.setattr(router, "_schedule_dispatch", Mock())
    cfg = dict(
        run_mode="apply", scope="library", confirm_apply=True, preview_token=preview.preview_token
    )
    await router.create_job(
        JobCreateRequest(job_type="library_permissions", display_name="Apply", config=cfg),
        SimpleNamespace(username="test"),
        db_session,
    )
    db_session.add(record(library, put(folder / "late.cbz")))
    await db_session.flush()
    [item] = (await db_session.scalars(select(UtilityJobItem))).all()
    assert item.file_path == str(folder / "issue.cbz")
    assert item.operation == "permission_apply"
    assert "identity" in item.before_state
    with pytest.raises(ValueError, match="approved"):
        await LibraryPermissionsExecutor().generate_items(cfg, {})


async def test_preview_pages_share_one_plan(db_session: AsyncSession, library: LibraryRoot) -> None:
    base = Path(library.path) / "nested" / "Series"
    for n in range(101):
        db_session.add(record(library, put(base / f"extra-{n}.cbz")))
    await db_session.flush()
    first = await build_library_permissions_preview(
        LibraryPermissionsPreviewRequest(), session=db_session
    )
    last = await build_library_permissions_preview(
        LibraryPermissionsPreviewRequest(offset=100, preview_token=first.preview_token),
        session=db_session,
    )
    assert last.preview_token == first.preview_token
    assert len(first.items) == 100
    assert len(last.items) == 3
    assert first.item_count == last.item_count == 103
    assert not {x.file_path for x in first.items}.intersection(x.file_path for x in last.items)
    (base / "extra-0.cbz").chmod(0o640)
    with pytest.raises(ValidationError, match="preview"):
        await build_library_permissions_preview(
            LibraryPermissionsPreviewRequest(offset=100, preview_token=first.preview_token),
            session=db_session,
        )


async def test_recheck_accounts_for_configured_root_alias_and_new_references(
    db_session: AsyncSession, tmp_path: Path
) -> None:
    from pullbox.utilities.permission_plan import load_permission_scope, target_owner

    real = tmp_path / "library"
    real.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    root = LibraryRoot(name="Linked root", path=str(alias))
    db_session.add(root)
    await db_session.flush()
    path = put(alias / "Series" / "1.cbz")
    db_session.add(record(root, path))
    await db_session.flush()
    direct = path.resolve()
    scope = await load_permission_scope(db_session, target=direct)
    assert target_owner(scope, direct, {}) is not None
    db_session.add(record(root, put(alias / "Series" / "other.cbz"), reference=True))
    await db_session.flush()
    scope = await load_permission_scope(db_session, target=direct.parent)
    assert target_owner(scope, direct.parent, {}) is None


async def test_recheck_does_not_follow_a_replaced_parent(
    db_session: AsyncSession, library: LibraryRoot
) -> None:
    from pullbox.utilities.permission_plan import approved_changes

    folder = Path(library.path) / "nested" / "Series"
    target = folder / "issue.cbz"
    preview = await build_library_permissions_preview(
        LibraryPermissionsPreviewRequest(include_folders=False), session=db_session
    )
    cfg = dict(
        scope="library",
        run_mode="apply",
        confirm_apply=True,
        include_folders=False,
        preview_token=preview.preview_token,
    )
    [item] = await approved_changes(db_session, cfg)
    executor = LibraryPermissionsExecutor()
    context = await executor.build_job_context(db_session, cfg)
    other = folder.with_name("Other")
    folder.rename(other)
    folder.symlink_to(other, target_is_directory=True)
    assert executor.process_item(item, cfg, context).result.value == "skipped"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
