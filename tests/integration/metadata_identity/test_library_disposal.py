"""Physical deletion must agree across issue, browser and series entry points."""

import hashlib
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pullbox.api.v1.issues import delete_file_for_issue
from pullbox.api.v1.library import delete_library_browser_entry, preview_library_deletion
from pullbox.api.v1.series import build_series_delete_context, bulk_delete_series
from pullbox.core.exceptions import ValidationError
from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.models import LibraryFile, Series, SystemConfig
from pullbox.schemas.library import LibraryBrowserDeleteRequest
from pullbox.schemas.series import SeriesBulkDelete, SeriesDeleteContextRequest
from pullbox.services.deletion_preview import DeleteScope
from pullbox.services.issue_file_service import delete_issue_library_file
from pullbox.services.library_trash_cleanup import cleanup_trash
from pullbox.services.series_service import SeriesService
from pullbox.ui.series_detail_routes import htmx_delete_series
from tests.unit.test_library_delete_service import _seed_root, _seed_series_issue_file


@pytest.fixture
async def library(identity_probe_db, tmp_path: Path):
    _, factory, _ = identity_probe_db
    folder = tmp_path.resolve() / "library" / "Comics"
    folder.mkdir(parents=True)
    trash = folder.parent / ".trash"
    path = folder / "Issue.cbz"
    path.write_bytes(b"saved")
    async with factory.begin() as db:
        db.add(SystemConfig(key="utility_trash_folder", value=str(trash)))
        root = await _seed_root(db, folder.parent)
        series, issue, file = await _seed_series_issue_file(db, root, path)
        file.file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    return factory, root, series, issue, file, path, trash


ACTOR = SimpleNamespace(id=7)


async def _token(db, library, via, folder=False):
    _, _, series, issue, _, path, _ = library
    if via == "browser":
        response = await preview_library_deletion(
            LibraryBrowserDeleteRequest(path=str(path.parent if folder else path)), ACTOR, db
        )
        preview = response["preview"]
    else:
        scope = (
            DeleteScope(issue_id=issue.id) if via == "issue" else DeleteScope.series([series.id])
        )
        preview = await scope.preview(db, ACTOR.id)
    return preview.tokens["folder" if folder else "files"]


async def _delete(db, library, via: str, *, folder: bool = False) -> None:
    _, _, series, issue, _, path, _ = library
    token = await _token(db, library, via, folder)
    if via == "issue":
        await delete_file_for_issue(issue.id, ACTOR, db, token)
    elif via == "browser":
        await delete_library_browser_entry(
            LibraryBrowserDeleteRequest(path=str(path.parent if folder else path)), ACTOR, db, token
        )
    elif via == "detail":
        request = AsyncMock()
        request.json.return_value = {"delete_files": True, "delete_folder": folder}
        await htmx_delete_series(request, series.id, ACTOR, db, token)
    else:
        await bulk_delete_series(
            SeriesBulkDelete(series_ids=[series.id], delete_files=True, delete_folder=folder),
            ACTOR,
            db,
            token,
        )


@pytest.mark.parametrize("via", ["issue", "browser", "detail", "bulk"])
async def test_configured_trash_and_import_checksum(library, via):
    factory, _, _, _, file, path, trash = library
    async with factory.begin() as db:
        row = await db.get(LibraryFile, file.id)
        row.file_hash = None
        row.source_signature = build_managed_placement_signature(path)
    async with factory.begin() as db:
        await _delete(db, library, via)
    assert not path.exists()
    assert [p.read_bytes() for p in trash.rglob(path.name)] == [b"saved"]


@pytest.mark.parametrize("via", ["issue", "browser", "detail", "bulk"])
async def test_changed_file_never_removed(library, via):
    factory, _, series, _, file, path, trash = library
    info = path.stat()
    path.write_bytes(b"other")
    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
    async with factory() as db:
        with pytest.raises(ValidationError, match="checksum"):
            await _delete(db, library, via, folder=via in ("detail", "bulk"))
        await db.rollback()
        assert await db.get(Series, series.id)
        assert await db.get(LibraryFile, file.id)
    assert path.read_bytes() == b"other" and not list(trash.rglob("*.cbz"))


async def test_missing_checksum_is_not_permission_to_delete(library):
    factory, _, series, _, file, path, _ = library
    async with factory.begin() as db:
        (await db.get(LibraryFile, file.id)).file_hash = None
    async with factory() as db:
        with pytest.raises(ValidationError, match="Legacy file checksums"):
            await delete_issue_library_file(db, file.issue_id)
        assert path.exists()
    async with factory.begin() as db:
        await SeriesService.delete(db, series.id)
    assert path.read_bytes() == b"saved"


async def test_bulk_checks_every_selection_before_first_move(library):
    factory, root, series, _, _, path, trash = library
    other = path.parent.parent / "Other" / path.name
    other.parent.mkdir()
    other.write_bytes(b"second")
    async with factory.begin() as db:
        second, _, file = await _seed_series_issue_file(db, root, other)
        file.file_hash = hashlib.sha256(b"before").hexdigest()
    async with factory() as db:
        with pytest.raises(ValidationError, match="checksum"):
            await bulk_delete_series(
                SeriesBulkDelete(series_ids=[series.id, second.id], delete_files=True),
                ACTOR,
                db,
                (await DeleteScope.series([series.id, second.id]).preview(db, ACTOR.id)).tokens[
                    "files"
                ],
            )
    assert path.exists() and other.exists() and not list(trash.rglob("*.cbz"))


@pytest.mark.parametrize("shared", ["same", "nested", "different-path", "unregistered"])
async def test_series_folder_keeps_other_editions(library, shared):
    factory, root, series, _, _, path, trash = library
    other = path.parent / "Other.cbz"
    other.write_bytes(b"sibling")
    sidecar = path.with_name("series.json")
    sidecar.write_bytes(b"{}")
    async with factory.begin() as db:
        if shared != "unregistered":
            folder = {
                "same": path.parent,
                "nested": path.parent / "Nested",
                "different-path": path.parent.parent / "Different",
            }[shared]
            sibling, _, file = await _seed_series_issue_file(db, root, other, series_path=folder)
            if shared == "nested":
                folder.mkdir()
    async with factory.begin() as db:
        await SeriesService.delete(db, series.id, delete_folder=True)
    assert not path.exists() and len(list(trash.rglob(path.name))) == 1
    assert other.read_bytes() == b"sibling" and sidecar.exists()
    if shared != "unregistered":
        async with factory() as db:
            assert await db.get(Series, sibling.id)
            assert await db.get(LibraryFile, file.id)


async def test_browser_ambiguous_series_requires_selection(library):
    factory, root, _, _, _, path, _ = library
    async with factory.begin() as db:
        db.add(
            Series(
                title="Other", sort_title="other", library_root_id=root.id, path=str(path.parent)
            )
        )
    async with factory() as db:
        with pytest.raises(ValidationError, match="Series"):
            await _delete(db, library, "browser", folder=True)
    assert path.exists()


@pytest.mark.parametrize("via", ["detail", "browser", "bulk"])
async def test_retention_starts_when_whole_folder_enters_trash(library, via, monkeypatch):
    factory, _, _, _, _, path, trash = library
    nested = path.parent / "notes" / "series.json"
    nested.parent.mkdir()
    nested.write_bytes(b"{}")
    for item in (path, nested):
        os.utime(item, (1, 1))
    async with factory.begin() as db:
        await _delete(db, library, via, folder=True)
    assert not path.parent.exists()
    async with factory() as db:
        await cleanup_trash(db, trash, retention_days=30)
        assert [p.read_bytes() for p in trash.rglob(path.name)] == [b"saved"]
        assert [p.read_bytes() for p in trash.rglob(nested.name)] == [b"{}"]
        later = time.time_ns() + 31 * 86400 * 10**9
        monkeypatch.setattr(time, "time_ns", lambda: later)
        await cleanup_trash(db, trash, retention_days=30)
        assert not list(trash.iterdir())


async def test_disabled_trash_and_latest_checksum(library):
    factory, _, _, _, file, path, trash = library
    async with factory.begin() as db:
        (await db.get(SystemConfig, "utility_trash_folder")).value = ""
        previous = build_managed_placement_signature(path)
        previous["content_digest"] = "0" * 64
        (await db.get(LibraryFile, file.id)).source_signature = previous
    async with factory.begin() as db:
        await _delete(db, library, "detail")
    assert not path.exists() and not trash.exists()


@pytest.mark.parametrize("via", ["issue", "browser", "detail", "bulk"])
async def test_never_permanently_delete_after_trash_preview(library, via):
    factory, _, series, issue, _, path, _ = library
    async with factory.begin() as db:
        context = await build_series_delete_context(
            SeriesDeleteContextRequest(series_ids=[series.id]), None, db
        )
        assert context.trash_enabled
        token = await _token(db, library, via)
        (await db.get(SystemConfig, "utility_trash_folder")).value = ""
    async with factory() as db:
        with pytest.raises(ValidationError, match=r"Trash|selection changed"):
            if via == "issue":
                await delete_file_for_issue(issue.id, ACTOR, db, token, expected_trash_enabled=True)
            elif via == "browser":
                await delete_library_browser_entry(
                    LibraryBrowserDeleteRequest(path=str(path), expected_trash_enabled=True),
                    ACTOR,
                    db,
                    token,
                )
            elif via == "detail":
                request = AsyncMock()
                request.json.return_value = {"delete_files": True, "expected_trash_enabled": True}
                await htmx_delete_series(request, series.id, ACTOR, db, token)
            else:
                await bulk_delete_series(
                    SeriesBulkDelete(
                        series_ids=[series.id], delete_files=True, expected_trash_enabled=True
                    ),
                    ACTOR,
                    db,
                    token,
                )
    assert path.read_bytes() == b"saved"


async def test_hardlink_retention_does_not_touch_other_copy(library):
    factory, _, _, _, _, path, trash = library
    sibling = path.with_name("Other.cbz")
    sibling.hardlink_to(path)
    os.utime(path, (1, 1))
    async with factory.begin() as db:
        await _delete(db, library, "issue")
    async with factory() as db:
        await cleanup_trash(db, trash, retention_days=30)
        assert next(trash.rglob(path.name)).read_bytes() == b"saved"
        assert sibling.stat().st_mtime == 1
        await cleanup_trash(db, trash, retention_days=None)
    assert not list(trash.iterdir())
    assert sibling.read_bytes() == b"saved"


async def test_no_fallback_to_permanent_delete_if_trash_invalid(library):
    factory, _, series, _, file, path, trash = library
    trash.write_bytes(b"obstruction")
    async with factory() as db:
        with pytest.raises(ValidationError):
            await _delete(db, library, "bulk")
    assert path.read_bytes() == b"saved" and trash.read_bytes() == b"obstruction"
    async with factory() as db:
        assert await db.get(Series, series.id)
        assert await db.get(LibraryFile, file.id)


async def test_changed_after_verification(library, monkeypatch):
    factory, _, _, _, _, path, trash = library
    original = SeriesService.build_delete_target

    async def replace_file(db, series):
        target = await original(db, series)
        path.rename(path.with_suffix(".bak"))
        path.write_bytes(b"other")
        return target

    monkeypatch.setattr(SeriesService, "build_delete_target", replace_file)
    async with factory() as db:
        with pytest.raises(ValidationError, match="changed"):
            await _delete(db, library, "detail", folder=True)
    assert path.read_bytes() == b"other" and not trash.exists()


async def test_browser_never_follows_alias_to_registered_comic(library):
    factory, _, _, _, _, path, _ = library
    alias = path.with_name("alias.cbz")
    alias.symlink_to(path)
    async with factory() as db:
        with pytest.raises(ValidationError):
            await delete_library_browser_entry(
                LibraryBrowserDeleteRequest(path=str(alias)), ACTOR, db, "invalid"
            )
    assert path.read_bytes() == b"saved" and alias.is_symlink()


async def test_series_folder_outside_all_roots_is_not_removable(library):
    factory, _, series, _, _, path, _ = library
    outside = path.parent.parent.parent / "elsewhere"
    outside.mkdir()
    notes = outside / "notes.txt"
    notes.write_bytes(b"unrelated")
    async with factory.begin() as db:
        row = await db.get(Series, series.id)
        row.path = str(outside)
        row.library_root_id = None
    async with factory.begin() as db:
        await _delete(db, library, "detail", folder=True)
    assert not path.exists() and notes.read_bytes() == b"unrelated"
