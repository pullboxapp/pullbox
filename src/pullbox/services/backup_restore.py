"""Verified SQLite snapshots and the restart boundary for an atomic restore."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING

import structlog

from pullbox.core.exceptions import BackupError
from pullbox.services.database_migration_preflight import SOURCE_REVISION, verified_sqlite_layout
from pullbox.services.migration_backup_input import BackupInputError, verify_archive
from pullbox.services.migration_upgrade import upgrade_restore_copy

if TYPE_CHECKING:
    from pathlib import Path

logger = structlog.get_logger(__name__)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_snapshot(path: Path) -> str:
    """Check an isolated SQLite image, never a live database with uncheckpointed writes."""
    try:
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            revision, _ = verified_sqlite_layout(db)
            if db.execute("PRAGMA integrity_check(1)").fetchone() != ("ok",):
                raise BackupError("Backup database failed validation: SQLite integrity error.")
            if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise BackupError("Backup database failed validation: broken foreign key.")
            return revision
    except BackupInputError as exc:
        raise BackupError(
            "Backup database failed validation: unsupported Pullbox schema or revision."
        ) from exc
    except sqlite3.Error as exc:
        raise BackupError("Backup database failed validation: unreadable SQLite database.") from exc


def extract_verified(path: Path, candidate: Path) -> str:
    try:
        manifest = verify_archive(path, candidate)
    except BackupInputError as exc:
        if str(exc) == "scratch_space":
            raise BackupError("Check free disk space and the 32 GiB restore limit.") from exc
        raise BackupError("Backup failed validation: invalid ZIP, manifest or checksum.") from exc
    revision = verify_snapshot(candidate)
    if manifest.get("schema_revision", revision) != revision:
        raise BackupError("Backup failed validation: schema revision disagrees with manifest.")
    return revision


def prepare_restore(path: Path, candidate: Path) -> None:
    revision = extract_verified(path, candidate)
    if revision != SOURCE_REVISION:
        try:
            upgrade_restore_copy(candidate, SOURCE_REVISION)
        except BackupInputError:
            # Migration exceptions can include private SQL values.
            raise BackupError(
                "Backup schema upgrade failed. The current database was kept."
            ) from None
        if verify_snapshot(candidate) != SOURCE_REVISION:
            raise BackupError("Backup schema upgrade did not reach the current version.")
    _require_standalone(candidate)
    _flush(candidate)


def _flush(path: Path) -> None:
    path.chmod(0o600)
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def _sync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish_snapshot(staged: Path, target: Path) -> Path:
    """Publish a complete file on the same filesystem without ever clobbering a sibling."""
    _flush(staged)
    for index in range(1000):
        path = target if not index else target.with_stem(f"{target.stem}_{index:03d}")
        try:
            os.link(staged, path)
        except FileExistsError:
            continue
        _sync_directory(path.parent)
        return path
    raise BackupError("Could not reserve a unique backup filename.")


def _require_standalone(path: Path) -> None:
    if any(os.path.lexists(f"{path}{suffix}") for suffix in ("-wal", "-shm", "-journal")):
        raise BackupError("Database still has an active SQLite journal. Close other connections.")


def restore_intent(database: Path) -> Path:
    return database.with_name(f".{database.name}.restore.json")


def install_restore(database: Path, candidate: Path, filename: str, safety: Path) -> None:
    """Commit with one rename. A durable intent covers process death on either side."""
    intent = restore_intent(database)
    if intent.exists():
        raise BackupError("A previous restore is pending. Restart Pullbox before retrying.")
    _require_standalone(database)
    record = {
        "archive": filename,
        "safety": safety.name,
        "original": digest(database),
        "replacement": digest(candidate),
    }
    staged = candidate.with_name("intent.json")
    staged.write_text(json.dumps(record), encoding="utf-8")
    _flush(staged)
    os.link(staged, intent)
    try:
        _sync_directory(database.parent)
        os.replace(candidate, database)
    except OSError:
        # A failed rename leaves the original in place. Never remove an ambiguous intent.
        if candidate.exists():
            intent.unlink()
            _sync_directory(database.parent)
        raise
    _sync_directory(database.parent)


def recover_interrupted_restore(database: Path, data_dir: Path) -> None:
    """Run before migrations or opening any application sessions, including on normal restart."""
    intent = restore_intent(database)
    if not intent.exists():
        return
    from pullbox.services.restore_recovery_service import mark_restore_recovery_pending

    try:
        record = json.loads(intent.read_text(encoding="utf-8"))
        _require_standalone(database)
        current = digest(database)
        if current == record["replacement"]:
            mark_restore_recovery_pending(record["archive"], data_dir=data_dir)
            _sync_directory(data_dir)
            logger.info("restore_installed", safety=record["safety"])
        elif current == record["original"]:
            logger.warning("restore_interrupted_before_swap", safety=record["safety"])
        else:
            raise BackupError("Restore state is uncertain. Check the pre-restore safety copy.")
    except (KeyError, ValueError, TypeError, OSError) as exc:
        raise BackupError("Cannot verify interrupted restore. Check the safety copy.") from exc
    intent.unlink()
    _sync_directory(database.parent)
