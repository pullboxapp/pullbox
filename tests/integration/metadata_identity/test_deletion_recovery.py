"""Ordinary deletion is reversible until the caller's database transaction commits."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.models import Issue, LibraryFile, Series, SystemConfig
from pullbox.models.issue import IssueStatus
from pullbox.models.library_removal import LibraryRemoval
from pullbox.services.deletion_preview import DeleteScope
from pullbox.services.library_removal import decode_removal, recover_library_removals
from tests.integration.metadata_identity.test_library_disposal import _delete
from tests.integration.metadata_identity.test_library_disposal import library as library


@pytest.mark.parametrize("via", ["issue", "browser", "detail", "bulk"])
@pytest.mark.parametrize("trash_enabled", [True, False])
async def test_rollback_recovers_original_placement(library, via, trash_enabled):
    factory, _, series, issue, file, path, trash = library
    side = path.with_name("series.json")
    side.write_bytes(b"{}")
    if not trash_enabled:
        async with factory.begin() as db:
            (await db.get(SystemConfig, "utility_trash_folder")).value = ""
    initial = path.stat()
    async with factory() as db:
        await _delete(db, library, via, folder=via in {"detail", "bulk"})
        assert not path.exists()
        await db.rollback()
    assert path.read_bytes() == b"saved" and path.stat().st_ino == initial.st_ino
    assert side.read_bytes() == b"{}" and not list(trash.rglob(path.name))
    assert not list(path.parent.parent.rglob(".pullbox-removal-*"))
    async with factory() as db:
        assert await db.get(Series, series.id)
        assert (await db.get(Issue, issue.id)).status == IssueStatus.OWNED
        assert (await db.get(LibraryFile, file.id)).file_path == str(path)
        assert not await db.scalar(select(LibraryRemoval.id).where(LibraryRemoval.active.is_(True)))


async def test_rollback_never_displaces_a_new_file(library):
    factory, _, _, _, _, path, _ = library
    async with factory() as db:
        await _delete(db, library, "issue")
        path.write_bytes(b"new")
        await db.rollback()
    async with factory() as db:
        row = (await db.scalars(select(LibraryRemoval))).one()
        assert row.active and row.state == "review"
        assert decode_removal(row.plan_json).stage.read_bytes() == b"saved"
    assert path.read_bytes() == b"new"


@pytest.mark.parametrize("commit", [False, True])
@pytest.mark.parametrize("trash_enabled", [False, True])
async def test_restart_uses_durable_outcome(library, monkeypatch, commit, trash_enabled):
    from pullbox.services import deletion_recovery

    factory, _, _, _, file, path, trash = library
    if not trash_enabled:
        async with factory.begin() as db:
            (await db.get(SystemConfig, "utility_trash_folder")).value = ""
    with monkeypatch.context() as patch:
        patch.setattr(deletion_recovery, "_finish", lambda *args: None)
        async with factory() as db:
            await _delete(db, library, "detail", folder=True)
            if commit:
                await db.commit()
            else:
                await db.rollback()
    assert not path.exists()
    async with factory() as db:
        assert await recover_library_removals(db) == int(not commit)
        assert await recover_library_removals(db) == 0
        row = (await db.scalars(select(LibraryRemoval))).one()
        assert not row.active and row.workspace_cleaned
        assert bool(await db.get(LibraryFile, file.id)) == (not commit)
    assert path.exists() == (not commit)
    assert [p.read_bytes() for p in trash.rglob(path.name)] == (
        [b"saved"] if commit and trash_enabled else []
    )


async def test_manual_skip_survives_removal(library):
    factory, _, _, issue, _, _, _ = library
    async with factory.begin() as db:
        (await db.get(Issue, issue.id)).manual_skip = True
    async with factory.begin() as db:
        await _delete(db, library, "issue")
    async with factory() as db:
        saved = await db.get(Issue, issue.id)
        assert saved.manual_skip and saved.status == IssueStatus.SKIPPED


async def test_browser_also_protects_additional_copies(library):
    from pullbox.models.library import LibraryFileStorageMode

    factory, root, _, issue, file, path, _ = library
    extra = path.with_name("other.cbz")
    extra.write_bytes(b"extra")
    async with factory.begin() as db:
        db.add(
            LibraryFile(
                copy_issue_id=issue.id,
                library_root_id=root.id,
                storage_mode=LibraryFileStorageMode.REFERENCED,
                file_path=str(extra),
                file_name=extra.name,
                file_size=5,
                file_format=file.file_format,
                file_modified_at=file.file_modified_at,
            )
        )
    async with factory() as db:
        with pytest.raises(ValidationError, match="additional digital copies"):
            await _delete(db, library, "browser")
    assert path.exists() and extra.exists()


@pytest.mark.parametrize("caught", [False, True])
async def test_second_rename_failure_restores_entire_selection(library, monkeypatch, caught):
    from pullbox.api.v1.series import bulk_delete_series
    from pullbox.schemas.series import SeriesBulkDelete
    from pullbox.services import library_removal
    from tests.unit.test_library_delete_service import _seed_series_issue_file

    factory, root, series, _, file, path, trash = library
    sibling = path.parent.parent / "second" / "next.cbz"
    sibling.parent.mkdir()
    sibling.write_bytes(b"other")
    async with factory.begin() as db:
        second, _, other = await _seed_series_issue_file(db, root, sibling)
    rename = library_removal.rename_path_without_overwrite
    calls = []

    def fail_second(source, target):
        if target.name == "payload":
            calls.append(source)
            if len(calls) == 2:
                raise PermissionError("injected")
        rename(source, target)

    monkeypatch.setattr(library_removal, "rename_path_without_overwrite", fail_second)
    with pytest.raises(ValidationError, match="incomplete" if caught else "permissions"):
        async with factory.begin() as db:
            try:
                await bulk_delete_series(
                    SeriesBulkDelete(series_ids=[series.id, second.id], delete_folder=True),
                    SimpleNamespace(id=7),
                    db,
                    (await DeleteScope.series([series.id, second.id]).preview(db, 7)).tokens[
                        "folder"
                    ],
                )
            except ValidationError:
                if not caught:
                    raise
    assert len(calls) == 2
    assert path.read_bytes() == b"saved" and sibling.read_bytes() == b"other"
    assert not list(trash.rglob("*.cbz"))
    async with factory() as db:
        assert await db.get(LibraryFile, file.id) and await db.get(LibraryFile, other.id)
        assert not await db.scalar(select(LibraryRemoval.id).where(LibraryRemoval.active.is_(True)))


async def test_cleanup_failure_retries_only_committed_work(library, monkeypatch):
    from pullbox.services import library_removal_cleanup

    factory, _, _, _, file, path, _ = library
    async with factory.begin() as db:
        (await db.get(SystemConfig, "utility_trash_folder")).value = ""

    def denied(*args, **kwargs):
        raise PermissionError("temporary")

    with monkeypatch.context() as patch:
        patch.setattr(library_removal_cleanup, "remove_payload", denied)
        async with factory.begin() as db:
            await _delete(db, library, "issue")
    async with factory() as db:
        row = (await db.scalars(select(LibraryRemoval))).one()
        plan = decode_removal(row.plan_json)
        assert row.active and row.state == "detached" and plan.stage.read_bytes() == b"saved"
        assert await db.get(LibraryFile, file.id) is None
    path.write_bytes(b"replacement")
    async with factory() as db:
        await recover_library_removals(db)
        assert not plan.stage.exists()
        assert (await db.scalar(select(LibraryRemoval.state))) == "complete"
    assert path.read_bytes() == b"replacement"


@pytest.mark.parametrize("commit", [True, False])
async def test_restart_does_not_publish_or_restore_changed_staged_contents(
    library, monkeypatch, commit
):
    from pullbox.services import deletion_recovery

    factory, _, _, _, _, path, trash = library
    with monkeypatch.context() as patch:
        patch.setattr(deletion_recovery, "_finish", lambda *args: None)
        async with factory() as db:
            await _delete(db, library, "detail", folder=True)
            if commit:
                await db.commit()
            else:
                await db.rollback()
    async with factory() as db:
        plan = decode_removal(await db.scalar(select(LibraryRemoval.plan_json)))
    staged = plan.stage / path.name
    staged.write_bytes(b"other")
    async with factory() as db:
        await recover_library_removals(db)
        assert await db.scalar(select(LibraryRemoval.state)) == "review"
    assert not path.exists() and staged.read_bytes() == b"other"
    assert not list(trash.rglob(path.name))
