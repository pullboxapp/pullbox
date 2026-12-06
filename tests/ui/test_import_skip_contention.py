"""Step 3 Skip under a competing writer on a real SQLite library."""

import asyncio
import sqlite3
from contextlib import closing
from time import monotonic

import pytest
from sqlalchemy import event, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullbox.database import GateAwareAsyncSession
from pullbox.models.import_job import ImportedFile, ImportedFileStatus
from pullbox.services.import_safety_skip import commit_review_file_skip
from tests.api.test_metadata_sources_api import csrf
from tests.sqlite_schema import create_test_schema
from tests.ui.test_import_collection_shell_ui_routes import _seed_import_review_job

pytest_plugins = ["conftest_security"]


@pytest.fixture
async def sec_db(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'library.db'}", pool_size=1, max_overflow=0
    )
    try:
        async with engine.begin() as conn:
            await create_test_schema(conn)
            assert (await conn.exec_driver_sql("PRAGMA journal_mode")).scalar_one() == "wal"
        yield async_sessionmaker(engine, class_=GateAwareAsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()


@pytest.mark.parametrize("contention", ["brief-writer", "sustained-writer", "reader-at-commit"])
async def test_skip_contended_file(authenticated_client, sec_db, tmp_path, contention):
    job = await _seed_import_review_job(sec_db)
    source = tmp_path / "Postal - The Complete Collection.cbz"
    original = b"unreadable archive"
    source.write_bytes(original)
    async with sec_db.begin() as session:
        rows = (
            await session.scalars(select(ImportedFile).order_by(ImportedFile.id).limit(2))
        ).all()
        target, sibling = rows
        target_id, sibling_id = target.id, sibling.id
        target.file_name, target.file_path = source.name, str(source)
        for row in rows:
            row.status = ImportedFileStatus.SAFETY_BLOCKED
            row.include_in_import = False
            row.error_message = f"Archive could not be inspected: {row.file_name}"
            row.diagnostics = {
                "safety_block": {
                    "kind": "file_safety_blocked",
                    "reason": row.error_message,
                    "source": "file_safety",
                    "overrideable": False,
                    "details": [],
                }
            }

    url = f"/import/{job}/files/{target_id}/safety/skip?status=fix_source"
    headers = {**csrf(authenticated_client), "HX-Request": "true"}
    # Opening Review is setup; the timed request starts when the user clicks Skip.
    review = await authenticated_client.get(f"/import/{job}/review-partial?status=fix_source")
    assert review.status_code == 200
    assert f'hx-post="{url}' in review.text

    saw_busy = asyncio.Event()
    busy_count = 0
    scope_reads = 0
    engine = sec_db.kw["bind"].sync_engine

    @event.listens_for(engine, "before_cursor_execute")
    def count_scope_reads(conn, cursor, statement, parameters, context, executemany):
        nonlocal scope_reads
        if statement.startswith("SELECT ") and any(
            f"\nFROM {table} " in statement
            for table in ("import_jobs", "import_files", "import_series")
        ):
            scope_reads += 1

    @event.listens_for(engine, "handle_error")
    def record_contention(context):
        nonlocal busy_count
        if getattr(context.original_exception, "sqlite_errorcode", 0) == sqlite3.SQLITE_BUSY:
            busy_count += 1
            saw_busy.set()

    async def assert_state(expected):
        async with sec_db() as session:
            assert (await session.get(ImportedFile, target_id)).status == expected
            assert (
                await session.get(ImportedFile, sibling_id)
            ).status == ImportedFileStatus.SAFETY_BLOCKED
            conn = await session.connection()
            assert (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar_one() == 15_000

    if contention == "reader-at-commit":
        async with sec_db() as session:
            conn = await session.connection()
            assert (
                await conn.exec_driver_sql("PRAGMA journal_mode=DELETE")
            ).scalar_one() == "delete"
    with closing(sqlite3.connect(tmp_path / "library.db")) as writer:
        if contention == "reader-at-commit":
            writer.execute("BEGIN")
            writer.execute("SELECT count(*) FROM import_files").fetchone()
        else:
            writer.execute("BEGIN IMMEDIATE")
        start = monotonic()
        pending = asyncio.create_task(authenticated_client.post(url, headers=headers))
        if contention == "brief-writer":
            await asyncio.wait_for(saw_busy.wait(), timeout=4)
            writer.rollback()
        response = await pending
        elapsed = monotonic() - start
        if contention != "brief-writer":
            assert response.status_code == 503
            assert response.headers["Retry-After"] == "1"
            assert response.json()["error"]["code"] == "IMPORT_REVIEW_SKIP_BUSY"
            assert elapsed < 4
            assert busy_count == 3
            if contention == "sustained-writer":
                # Validate job, file and parent scope in one read on each real retry.
                assert scope_reads == busy_count
            await assert_state(ImportedFileStatus.SAFETY_BLOCKED)
            writer.rollback()
            response = await authenticated_client.post(url, headers=headers)
        assert response.status_code == 200
        await assert_state(ImportedFileStatus.SKIPPED)
        assert source.read_bytes() == original
        assert (await authenticated_client.post(url, headers=headers)).status_code == 409


async def test_unrelated_database_error_is_not_retried_or_reported_as_busy(sec_db):
    attempts = 0

    async def fail(writer, job_id, file_id):
        nonlocal attempts
        attempts += 1
        await writer.execute(text('SELECT * FROM "database is locked"'))

    async with sec_db() as session:
        conn = await session.connection()
        await conn.exec_driver_sql("PRAGMA busy_timeout=1234")
        with pytest.raises(OperationalError, match="no such table"):
            await commit_review_file_skip(session, sec_db, fail, 1, 1)
        assert attempts == 1
        conn = await session.connection()
        assert (await conn.exec_driver_sql("PRAGMA busy_timeout")).scalar_one() == 1234
