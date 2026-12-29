"""Qualify reviewed removal across retained issues, protected folders and whole series."""

import pytest
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import create_async_engine

from pullbox.api.v1.issues import delete_file_for_issue
from pullbox.api.v1.library import delete_library_browser_entry, preview_library_deletion
from pullbox.api.v1.series import bulk_delete_series
from pullbox.core.exceptions import ValidationError
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.library import LibraryFileStorageMode, MatchConfidence
from pullbox.schemas.library import LibraryBrowserDeleteRequest
from pullbox.schemas.series import SeriesBulkDelete
from pullbox.services.deletion_preview import DeleteScope
from tests.integration.metadata_identity.test_library_disposal import ACTOR
from tests.integration.metadata_identity.test_library_disposal import library as library
from tests.sqlite_schema import SQLiteTestSchema
from tests.unit.test_library_delete_service import _seed_series_issue_file


@pytest.mark.parametrize("identity_probe_db", ["postgresql"], indirect=True)
async def test_sqlite_chapter_deletion_rules_survive_postgres_setup(identity_probe_db):
    # A worker can run PostgreSQL before it builds its first cached SQLite schema.
    postgres, _, _ = identity_probe_db
    sqlite = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with sqlite.begin() as connection:
            await SQLiteTestSchema().create(connection)
        for engine in (postgres, sqlite):
            async with engine.connect() as connection:
                keys = await connection.run_sync(
                    lambda conn: inspect(conn).get_foreign_keys("issue_story_arcs")
                )
            assert {
                tuple(key["constrained_columns"]): (
                    key["referred_table"],
                    key["options"]["ondelete"],
                )
                for key in keys
            } == {
                ("story_arc_id",): ("story_arcs", "CASCADE"),
                ("issue_id",): ("issues", "SET NULL"),
            }
    finally:
        await sqlite.dispose()


@pytest.mark.parametrize("action", ["records", "files", "folder"])
async def test_bulk_approval_separates_protected_contents_through_rollback(library, action):
    factory, root, series, _, file, path, trash = library
    sibling = path.parent / "Other edition.cbz"
    sibling.write_bytes(b"unregistered")
    other = path.parent.parent / "Second" / "Another.cbz"
    other.parent.mkdir()
    other.write_bytes(b"second")
    sidecar = other.with_name("series.json")
    sidecar.write_bytes(b"{}")
    async with factory.begin() as db:
        second, _, other_file = await _seed_series_issue_file(db, root, other)
    ids = [series.id, second.id]
    scope = DeleteScope.series(ids)
    body = SeriesBulkDelete(
        series_ids=ids, delete_files=action != "records", delete_folder=action == "folder"
    )

    async with factory() as db:
        preview = await scope.preview(db, ACTOR.id)
        assert preview.folders == [str(other.parent)]
        assert preview.protected_folders == [str(path.parent)]
        assert set(preview.tokens) == {"records", "files", "folder"}
    if action == "folder":
        sidecar.write_bytes(b'{"updated":true}')
        with pytest.raises(ValidationError, match="selection changed"):
            async with factory.begin() as db:
                await bulk_delete_series(body, ACTOR, db, preview.tokens[action])
        assert not trash.exists()
    contents = sidecar.read_bytes()
    async with factory() as db:
        preview = await scope.preview(db, ACTOR.id)
        await bulk_delete_series(body, ACTOR, db, preview.tokens[action])
        await db.rollback()
    assert (path.read_bytes(), other.read_bytes(), sidecar.read_bytes()) == (
        b"saved",
        b"second",
        contents,
    )
    assert not list(trash.rglob("*.cbz"))

    async with factory.begin() as db:
        preview = await scope.preview(db, ACTOR.id)
        assert await bulk_delete_series(body, ACTOR, db, preview.tokens[action]) == {
            "deleted": 2,
            "skipped": 0,
        }
    assert sibling.read_bytes() == b"unregistered"
    assert other.parent.exists() == (action != "folder")
    if action == "folder":
        assert [p.read_bytes() for p in trash.rglob(sidecar.name)] == [contents]
    else:
        assert sidecar.read_bytes() == contents
    async with factory() as db:
        for sid in ids:
            assert await db.get(Series, sid) is None
        for row, original, data in [(file, path, b"saved"), (other_file, other, b"second")]:
            saved = await db.get(LibraryFile, row.id)
            if action == "records":
                assert (
                    saved.issue_id is None and saved.match_confidence == MatchConfidence.UNMATCHED
                )
                assert saved.file_hash == row.file_hash and original.read_bytes() == data
            else:
                assert saved is None and not original.exists()
                assert [p.read_bytes() for p in trash.rglob(original.name)] == [data]


@pytest.mark.parametrize("choice", ["wanted", "skipped"])
async def test_browser_mixed_folder_keeps_reference_and_applies_one_signed_choice(library, choice):
    factory, root, series, issue, file, path, trash = library
    reference = path.with_name("Reference.cbz")
    reference.write_bytes(b"external")
    async with factory.begin() as db:
        (await db.get(Series, series.id)).path = None
        other, second, external = await _seed_series_issue_file(
            db,
            root,
            reference,
            monitored=False,
            series_path=path.parent / "Other",
            storage_mode=LibraryFileStorageMode.REFERENCED,
        )
    body = LibraryBrowserDeleteRequest(path=str(path.parent))
    async with factory() as db:
        preview = (await preview_library_deletion(body, ACTOR, db))["preview"]
        assert preview.files == [str(path)] and preview.references == [str(reference)]
        assert preview.issue_count == 2 and preview.monitored_issue_count == 1
        assert preview.protected_folders == [str(path.parent)]
        wrong_scope = await DeleteScope(issue_id=issue.id).preview(db, ACTOR.id)
    with pytest.raises(ValidationError, match="selection changed"):
        async with factory.begin() as db:
            await delete_library_browser_entry(body, ACTOR, db, wrong_scope.tokens[choice])
    assert path.read_bytes() == b"saved" and reference.read_bytes() == b"external"
    async with factory.begin() as db:
        result = await delete_library_browser_entry(body, ACTOR, db, preview.tokens[choice])
        assert result["managed_files_deleted"] == result["referenced_files_detached"] == 1
    assert reference.read_bytes() == b"external" and not path.exists()
    assert [p.read_bytes() for p in trash.rglob("*.cbz")] == [b"saved"]
    async with factory() as db:
        for record in (file, external):
            assert await db.get(LibraryFile, record.id) is None
        for item in (issue, second):
            remaining = await db.get(Issue, item.id)
            assert remaining.status.value == choice and remaining.manual_skip == (
                choice == "skipped"
            )
        assert (await db.get(Series, series.id)).monitored
        assert not (await db.get(Series, other.id)).monitored


@pytest.mark.parametrize("kind", ["missing", "reference"])
async def test_issue_record_only_approval_rejects_file_return_or_ownership_change(library, kind):
    factory, _, _, issue, file, path, trash = library
    if kind == "missing":
        path.unlink()
    else:
        async with factory.begin() as db:
            (await db.get(LibraryFile, file.id)).storage_mode = LibraryFileStorageMode.REFERENCED
    async with factory() as db:
        preview = await DeleteScope(issue_id=issue.id).preview(db, ACTOR.id)
        assert not preview.files
        assert (preview.missing if kind == "missing" else preview.references) == [str(path)]
    if kind == "missing":
        path.write_bytes(b"saved")
    else:
        async with factory.begin() as db:
            (await db.get(LibraryFile, file.id)).storage_mode = LibraryFileStorageMode.MANAGED
    with pytest.raises(ValidationError, match="selection changed"):
        async with factory.begin() as db:
            await delete_file_for_issue(issue.id, ACTOR, db, preview.tokens["skipped"])
    assert path.read_bytes() == b"saved" and not trash.exists()
    async with factory() as db:
        assert (await db.get(LibraryFile, file.id)).issue_id == issue.id
        assert (await db.get(Issue, issue.id)).status == issue.status
