"""Exercise backup integrity, atomic restore and restart fencing on disposable databases."""

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from sqlalchemy import text

from pullbox import database
from pullbox.core.exceptions import BackupError
from pullbox.services import backup_service, migration_upgrade
from pullbox.services.backup_restore import recover_interrupted_restore, restore_intent
from pullbox.services.backup_runtime_service import BackupRuntimeService
from pullbox.services.backup_service import BackupService
from pullbox.services.database_migration_preflight import SOURCE_REVISION
from tests.backup_fixtures import create_backup_db

INSERT = "INSERT INTO system_config(key,value,value_type) VALUES('sentinel','kept','string')"


@pytest.fixture
def db(tmp_path):
    return create_backup_db(tmp_path / "library.db")


@pytest.fixture
def svc(tmp_path, db):
    return BackupService(tmp_path, db)


def write_archive(folder, source, **updates):
    path = folder / "pullbox_backup_import.zip"
    meta = dict(
        pullbox_version="2.0.0-dev",
        created_at=datetime.now(UTC).isoformat(),
        backup_type="scheduled",
        db_size_bytes=source.stat().st_size,
        contents=["pullbox.db"],
    )
    with ZipFile(path, "w", ZIP_DEFLATED) as archive:
        archive.write(source, "pullbox.db")
        archive.writestr("backup_info.json", json.dumps(meta | updates))
    return path


def sentinel(db):
    with closing(sqlite3.connect(db)) as conn:
        return conn.execute("SELECT value FROM system_config WHERE key='sentinel'").fetchone()


def test_published_snapshot_has_verifiable_identity_and_never_overwrites(
    tmp_path, db, svc, monkeypatch
):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 1, 1, tzinfo=tz)

    monkeypatch.setattr(backup_service, "datetime", Frozen)
    first = tmp_path / svc.create_backup().filename
    previous = first.read_bytes()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(INSERT)
    second = tmp_path / svc.create_backup("scheduled").filename
    assert first != second and first.read_bytes() == previous
    with ZipFile(second) as archive:
        meta = json.loads(archive.read("backup_info.json"))
        assert meta["schema_revision"] == SOURCE_REVISION
        assert meta["db_sha256"] == hashlib.sha256(archive.read("pullbox.db")).hexdigest()
        assert meta["contents"] == ["pullbox.db"]


@pytest.mark.parametrize(
    "sql",
    [
        "DROP TABLE alembic_version",
        "UPDATE alembic_version SET version_num='future'",
        "DROP TABLE system_config",
        "INSERT INTO issues(series_id,issue_number,status) VALUES(999,1,'WANTED')",
    ],
)
def test_rejects_invalid_library_on_creation_and_restore(tmp_path, db, svc, sql):
    other = create_backup_db(tmp_path / "other.db")
    with closing(sqlite3.connect(other)) as conn, conn:
        conn.execute(sql)
    with pytest.raises(BackupError):
        BackupService(tmp_path, other).create_backup()
    assert not list(tmp_path.glob("*.zip"))
    archive = write_archive(tmp_path, other)
    before = db.read_bytes()
    with pytest.raises(BackupError):
        svc.restore_backup(archive.name)
    assert db.read_bytes() == before
    assert not list(tmp_path.glob("pullbox_pre_restore_*"))


@pytest.mark.parametrize(
    "fault", ["size", "checksum", "revision", "contents", "duplicate", "not_zip"]
)
def test_manifest_or_archive_error_never_swaps_database(tmp_path, db, svc, fault):
    changes = {
        "size": {"db_size_bytes": 1},
        "checksum": {"db_sha256": "a" * 64, "schema_revision": SOURCE_REVISION},
        "revision": {
            "schema_revision": "future",
            "db_sha256": hashlib.sha256(db.read_bytes()).hexdigest(),
        },
        "contents": {"contents": []},
    }
    archive = write_archive(tmp_path, db, **changes.get(fault, {}))
    if fault == "not_zip":
        archive.write_bytes(b"x" * 1000)
    if fault == "duplicate":
        with pytest.warns(UserWarning, match="Duplicate"), ZipFile(archive, "a") as z:
            z.writestr("backup_info.json", "{}")
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(INSERT)
    with pytest.raises(BackupError):
        svc.restore_backup(archive.name)
    assert sentinel(db) == ("kept",)
    assert not list(tmp_path.glob("pullbox_pre_restore_*"))


def test_retention_keeps_newest_verified_scheduled_even_with_bad_newer_zip(tmp_path, db, svc):
    good = write_archive(tmp_path, db, created_at="2024-03-01T00:00:00+00:00").rename(
        tmp_path / "pullbox_backup_good.zip"
    )
    bad = write_archive(tmp_path, db, db_sha256="a" * 64)
    assert svc.cleanup_old_backups(28) == 0
    assert good.exists() and bad.exists()
    svc.create_backup("scheduled")
    assert svc.cleanup_old_backups(28) == 1
    assert not good.exists()


def test_legacy_snapshot_upgrades_only_on_scratch(tmp_path, db, svc, monkeypatch):
    old = create_backup_db(tmp_path / "old.db", "w26190de1234")
    with closing(sqlite3.connect(old)) as conn, conn:
        conn.execute(INSERT)
    archive = write_archive(tmp_path, old)
    original = archive.read_bytes()

    def fail(path, target):
        assert path != db and path.parent.stat().st_dev == db.parent.stat().st_dev
        path.write_bytes(b"partial migration")
        raise RuntimeError("failed")

    with monkeypatch.context() as patch:
        patch.setattr(migration_upgrade, "_upgrade", fail)
        with pytest.raises(BackupError, match="upgrade"):
            svc.restore_backup(archive.name)
    assert sentinel(db) is None
    assert not list(tmp_path.glob("pullbox_pre_restore_*"))
    assert svc.restore_backup(archive.name)
    assert sentinel(db) == ("kept",)
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [
            (SOURCE_REVISION,)
        ]
    assert archive.read_bytes() == original


def test_safety_copy_includes_committed_wal_and_does_not_replay_it(tmp_path, db, svc):
    info = svc.create_backup()
    subprocess.run(
        [
            sys.executable,
            "-c",
            "import os,sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
            "c.execute('pragma journal_mode=wal'); c.execute(sys.argv[2]); c.commit(); os._exit(0)",
            str(db),
            INSERT,
        ],
        check=True,
    )
    assert Path(str(db) + "-wal").stat().st_size > 0
    assert svc.restore_backup(info.filename)
    (safety,) = tmp_path.glob("pullbox_pre_restore_*.db")
    assert sentinel(safety) == ("kept",)
    assert sentinel(db) is None


@pytest.mark.parametrize("after", [False, True])
def test_interruption_never_leaves_partial_database_or_loses_aftercare(
    tmp_path, db, svc, monkeypatch, after
):
    info = svc.create_backup()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(INSERT)
    replace = os.replace

    def crash(source, target, *args, **kwargs):
        if Path(target) != db:
            return replace(source, target, *args, **kwargs)
        if after:
            replace(source, target)
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", crash)
        with pytest.raises(SystemExit):
            svc.restore_backup(info.filename)

    assert sentinel(db) == (None if after else ("kept",))
    recover_interrupted_restore(db, tmp_path)
    marker = tmp_path / "restore_recovery_pending.json"
    assert marker.exists() == after
    recover_interrupted_restore(db, tmp_path)
    assert marker.exists() == after
    (safety,) = tmp_path.glob("pullbox_pre_restore_*.db")
    assert sentinel(safety) == ("kept",)


def test_bad_staged_zip_never_visible_and_failed_backup_keeps_last_good(
    tmp_path, db, svc, monkeypatch
):
    good = write_archive(tmp_path, db, created_at="2024-01-01T00:00:00+00:00")
    verify = backup_service.verify_archive

    def break_zip(path):
        assert [info.filename for info in svc.list_backups()] == [good.name]
        path.write_bytes(b"incomplete")
        return verify(path)

    monkeypatch.setattr(backup_service, "verify_archive", break_zip)
    with pytest.raises(BackupError):
        svc.create_backup("scheduled")
    assert svc.cleanup_old_backups(28) == 0
    assert list(tmp_path.glob("*.zip")) == [good]


@pytest.mark.parametrize("fault", ["safety", "rename"])
def test_failure_before_commit_keeps_original_and_does_not_fence(db, svc, monkeypatch, fault):
    info = svc.create_backup()
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(INSERT)

    def fail(*_args):
        raise OSError("no space")

    if fault == "safety":
        monkeypatch.setattr(svc, "_backup_database", lambda path: path.write_bytes(b"incomplete"))
    else:
        monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(BackupError):
        svc.restore_backup(info.filename)
    assert not svc.restart_required
    assert sentinel(db) == ("kept",)


def test_unknown_restore_state_stops_before_startup_migration(tmp_path, db, svc, monkeypatch):
    from pullbox import docker_entrypoint
    from pullbox.config import get_settings

    info = svc.create_backup()
    assert svc.restore_backup(info.filename)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(INSERT)
    settings = get_settings().model_copy(
        update={"db_url": f"sqlite+aiosqlite:///{db}", "data_dir": tmp_path}
    )
    monkeypatch.setattr("pullbox.config.get_settings", lambda: settings)
    monkeypatch.setattr(docker_entrypoint, "_run_process", lambda _: pytest.fail("ran migrations"))
    with pytest.raises(BackupError, match="uncertain"):
        docker_entrypoint._run_migrations()
    assert sentinel(db) == ("kept",)
    assert restore_intent(db).is_file()


def test_application_checks_pending_restore_before_first_database_probe(tmp_path, db, monkeypatch):
    from pullbox import app
    from pullbox.core import config_file

    settings = app.get_runtime_settings().model_copy(
        update={"data_dir": tmp_path, "db_url": f"sqlite+aiosqlite:///{db}"}
    )
    monkeypatch.setattr(app, "get_runtime_settings", lambda: settings)
    monkeypatch.setattr(config_file, "init_config_provider", lambda _: None)
    monkeypatch.setattr(app, "configure_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(app, "get_session_factory", lambda: pytest.fail("database opened early"))
    restore_intent(db).write_text("unreadable")
    with pytest.raises(BackupError, match="Cannot verify"):
        app.create_app()


@pytest.mark.parametrize("cancel", [True, False])
async def test_success_fences_both_cached_and_new_sessions_until_restart(
    tmp_path, db, monkeypatch, cancel
):
    from pullbox.config import get_settings

    settings = get_settings().model_copy(update={"db_url": f"sqlite+aiosqlite:///{db}"})
    monkeypatch.setattr(database, "get_settings", lambda: settings)
    monkeypatch.setattr(database, "_restore_restart_required", False)
    monkeypatch.setattr(database, "_maintenance_gate", asyncio.Event())
    database._maintenance_gate.set()
    monkeypatch.setattr(database, "_maintenance_lock", asyncio.Lock())
    monkeypatch.setattr(database, "_engine", None)
    monkeypatch.setattr(database, "_session_factory", None)
    runtime = BackupRuntimeService(tmp_path, db)
    old = database.get_session_factory()
    engine = database.get_engine()
    info = runtime.service.create_backup()
    assert not await runtime.restore_backup("missing.zip")
    await database.wait_for_database_ready()
    if cancel:
        installed = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()
        restore = runtime.service.restore_backup

        def paused(filename):
            ok = restore(filename)
            loop.call_soon_threadsafe(installed.set)
            release.wait(5)
            return ok

        monkeypatch.setattr(runtime.service, "restore_backup", paused)
        task = asyncio.create_task(runtime.restore_backup(info.filename))
        try:
            await asyncio.wait_for(installed.wait(), 5)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        from pullbox.api.deps import get_db_dep
        from pullbox.api.v1 import system
        from pullbox.services import restore_recovery_service

        local = settings.model_copy(update={"data_dir": tmp_path, "backup_dir": tmp_path})
        monkeypatch.setattr("pullbox.config.get_settings", lambda: local)
        monkeypatch.setattr(system, "get_settings", lambda: local)
        monkeypatch.setattr(restore_recovery_service, "get_settings", lambda: local)
        async for request_session in get_db_dep():
            await request_session.execute(text("SELECT 1"))
            response = await system.restore_backup(info.filename, object(), request_session)
            assert response.restart_required
        assert (tmp_path / "restore_recovery_pending.json").exists()
    async with asyncio.timeout(2):
        async with old() as session:
            with pytest.raises(database.DatabaseMaintenanceBusyError, match="Restart"):
                await session.execute(text("SELECT 1"))
        with pytest.raises(database.DatabaseMaintenanceBusyError, match="Restart"):
            database.get_session_factory()
        with pytest.raises(database.DatabaseMaintenanceBusyError):
            await runtime.create_backup(backup_type="manual")
        with pytest.raises(database.DatabaseMaintenanceBusyError, match="Restart"):
            async with engine.connect():
                pytest.fail("A cached engine reopened the installed database")
    await database.dispose_engine()


async def test_restore_fence_rejects_web_requests_without_running_handlers(monkeypatch):
    from starlette.requests import Request

    from pullbox.api.middleware import RequestLoggingMiddleware

    monkeypatch.setattr(database, "_restore_restart_required", True)
    request = Request({"type": "http", "path": "/api/v1/series", "headers": [], "method": "POST"})
    middleware = RequestLoggingMiddleware(None)
    response = await middleware.dispatch(request, lambda _: pytest.fail("reached handler"))
    assert response.status_code == 503
    assert b"Restart" in response.body
