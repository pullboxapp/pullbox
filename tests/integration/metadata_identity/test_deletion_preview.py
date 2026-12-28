"""The approval must cover the same selection as the eventual disk operation."""

from types import SimpleNamespace

import pytest
from itsdangerous import TimestampSigner
from sqlalchemy import select

from pullbox.api.v1.issues import delete_file_for_issue
from pullbox.api.v1.series import bulk_delete_series
from pullbox.core.acquisition import AcquisitionProtocol
from pullbox.core.exceptions import ValidationError
from pullbox.models import Issue, LibraryFile, Series, SystemConfig
from pullbox.models.download import DownloadClientType, DownloadHistory
from pullbox.models.issue_variant import LibraryFileVariant
from pullbox.models.library import LibraryFileStorageMode
from pullbox.schemas.series import SeriesBulkDelete
from pullbox.services import library_disposal
from pullbox.services.deletion_preview import DeleteScope
from tests.integration.metadata_identity import test_library_disposal
from tests.unit.test_library_delete_service import _seed_series_issue_file

USER = SimpleNamespace(id=7)
library = test_library_disposal.library


@pytest.mark.parametrize(
    "change", ["replace", "new_issue", "trash", "reference", "sidecar", "mode", "actor", "tamper"]
)
async def test_stale_bulk_review_never_moves_first_file(library, change):
    factory, root, series, _, _, path, trash = library
    other = path.parent.parent / "Second" / path.name
    other.parent.mkdir()
    other.write_bytes(b"other")
    note = other.with_name("series.json")
    note.write_text("old")
    async with factory.begin() as db:
        second, _, file = await _seed_series_issue_file(db, root, other)
    ids = [series.id, second.id]
    async with factory() as db:
        preview = await DeleteScope.series(ids).preview(db, USER.id)
        assert preview.managed_file_count == 2 and len(preview.folders) == 2
        assert not trash.exists()
    async with factory.begin() as db:
        if change == "replace":
            replacement = other.with_suffix(".new")
            replacement.write_bytes(other.read_bytes())
            replacement.replace(other)
        elif change == "new_issue":
            db.add(Issue(series_id=second.id, issue_number=2))
        elif change == "trash":
            row = await db.scalar(
                select(SystemConfig).where(SystemConfig.key == "utility_trash_folder")
            )
            row.value = str(trash.with_name("different"))
        elif change == "reference":
            (await db.get(LibraryFile, file.id)).storage_mode = LibraryFileStorageMode.REFERENCED
        elif change == "sidecar":
            note.write_text("new")
    token = preview.tokens["files" if change == "mode" else "folder"]
    actor = SimpleNamespace(id=8) if change == "actor" else USER
    with pytest.raises(ValidationError, match=r"review|preview"):
        async with factory.begin() as db:
            await bulk_delete_series(
                SeriesBulkDelete(series_ids=ids, delete_folder=True),
                actor,
                db,
                token + ("x" if change == "tamper" else ""),
            )
    assert path.read_bytes() == b"saved" and other.read_bytes() == b"other"
    assert not trash.exists()
    async with factory() as db:
        assert await db.get(Series, series.id) and await db.get(Series, second.id)


async def test_out_of_folder_selection_and_protected_contents(library):
    factory, _, series, _, file, path, trash = library
    external = path.parent.parent / "Elsewhere.cbz"
    path.rename(external)
    path.write_bytes(b"unregistered")
    async with factory.begin() as db:
        (await db.get(LibraryFile, file.id)).file_path = str(external)
    async with factory() as db:
        preview = await DeleteScope.series([series.id]).preview(db, USER.id)
        assert preview.managed_file_count == 1
        assert preview.outside_files == [str(external)]
        assert preview.protected_folders == [str(path.parent)] and not preview.folders
    async with factory.begin() as db:
        await bulk_delete_series(
            SeriesBulkDelete(series_ids=[series.id], delete_folder=True),
            USER,
            db,
            preview.tokens["folder"],
        )
    assert path.read_bytes() == b"unregistered" and not external.exists()
    assert [p.read_bytes() for p in trash.rglob(external.name)] == [b"saved"]


@pytest.mark.parametrize("change", ["monitoring", "replacement", "ownership"])
async def test_issue_review_rejects_changed_target_or_disposition(library, change):
    factory, _, series, issue, file, path, trash = library
    async with factory() as db:
        preview = await DeleteScope(issue_id=issue.id).preview(db, USER.id)
        assert preview.next_status == "wanted"
    async with factory.begin() as db:
        if change == "monitoring":
            (await db.get(Series, series.id)).monitored = False
        elif change == "ownership":
            (await db.get(LibraryFile, file.id)).storage_mode = LibraryFileStorageMode.REFERENCED
        else:
            replacement = path.with_suffix(".other")
            replacement.write_bytes(path.read_bytes())
            replacement.replace(path)
    with pytest.raises(ValidationError, match=r"review|preview"):
        async with factory.begin() as db:
            await delete_file_for_issue(issue.id, USER, db, preview.tokens["files"])
    assert path.is_file() and not trash.exists()


async def test_records_preview_includes_transfer_identity(library):
    factory, _, series, issue, _, path, _ = library
    scope = DeleteScope.series([series.id])
    async with factory.begin() as db:
        job = DownloadHistory(
            issue_id=issue.id,
            title="Comics",
            download_url="https://example.invalid/",
            download_client=DownloadClientType.SABNZBD,
            protocol=AcquisitionProtocol.USENET,
            external_id="a",
        )
        db.add(job)
        await db.flush()
        preview = await scope.preview(db, USER.id)
        assert preview.active_download_count == 1
        job.external_id = "b"
    with pytest.raises(ValidationError, match="selection changed"):
        async with factory.begin() as db:
            await scope.confirm(db, USER.id, preview.tokens["records"], delete_files=False)
    assert path.exists()


async def test_cover_decision_change_during_confirmation(library):
    factory, _, _, issue, file, path, trash = library
    scope = DeleteScope(issue_id=issue.id)
    async with factory.begin() as db:
        preview = await scope.preview(db, USER.id)
        db.add(LibraryFileVariant(library_file_id=file.id, placement="test", revision="1"))
    with pytest.raises(ValidationError, match="selection changed"):
        async with factory() as db:
            await scope.confirm(db, USER.id, preview.tokens["files"])
    assert path.exists() and not trash.exists()


async def test_post_reservation_change_cancels_before_staging(library, monkeypatch):
    factory, _, series, _, _, path, trash = library
    original = library_disposal._recheck_files

    async def add_sidecar(db, files):
        await original(db, files)
        path.with_name("late.txt").write_text("keep")

    monkeypatch.setattr(library_disposal, "_recheck_files", add_sidecar)
    async with factory() as db:
        preview = await DeleteScope.series([series.id]).preview(db, USER.id)
    with pytest.raises(ValidationError, match="selection changed"):
        async with factory.begin() as db:
            await bulk_delete_series(
                SeriesBulkDelete(series_ids=[series.id], delete_folder=True),
                USER,
                db,
                preview.tokens["folder"],
            )
    assert path.exists() and path.with_name("late.txt").read_text() == "keep"
    assert not list(trash.rglob(path.name))
    assert not list(trash.parent.rglob(".pullbox-removal-*"))


async def test_expired_approval_is_not_renewed_by_submit(library, monkeypatch):
    factory, _, _, issue, _, path, trash = library
    async with factory() as db:
        scope = DeleteScope(issue_id=issue.id)
        preview = await scope.preview(db, USER.id)
        now = TimestampSigner.get_timestamp
        monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: now(self) + 901)
        with pytest.raises(ValidationError, match="expired"):
            await scope.confirm(db, USER.id, preview.tokens["files"])
    assert path.exists() and not trash.exists()
