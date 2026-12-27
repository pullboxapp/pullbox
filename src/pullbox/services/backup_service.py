"""Backup service — create, list, delete, and restore Pullbox backups.

Produces zip archives containing the SQLite database and a metadata file.
Uses SQLite's built-in backup API for safe hot copies of the database
while the application is running.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import structlog

import pullbox
from pullbox.core.backup_storage import DB_FILENAME, METADATA_FILENAME
from pullbox.core.exceptions import BackupError
from pullbox.core.timezone import get_timezone
from pullbox.services.backup_restore import (
    digest,
    extract_verified,
    install_restore,
    prepare_restore,
    publish_snapshot,
    restore_intent,
    verify_snapshot,
)
from pullbox.services.migration_backup_input import BackupInputError, verify_archive

logger = structlog.get_logger(__name__)

BACKUP_PREFIX = "pullbox_backup_"
BACKUP_EXTENSION = ".zip"
PRE_RESTORE_PREFIX = "pullbox_pre_restore_"
PRE_RESTORE_EXTENSION = ".db"
_BACKUP_BUSY_TIMEOUT_PRAGMA = "PRAGMA busy_timeout=30000"


@dataclass
class BackupInfo:
    """Metadata about a backup archive."""

    filename: str
    created_at: str
    size_bytes: int
    pullbox_version: str
    db_size_bytes: int
    backup_type: str  # "manual" or "scheduled"


class BackupService:
    """Manages backup creation, listing, deletion, and restoration."""

    _BACKUP_ATTEMPTS = 5
    _BACKUP_BUSY_TIMEOUT_MS = 30_000
    _BACKUP_RETRY_BASE_DELAY_SECONDS = 0.5
    _BACKUP_RETRY_PAGE_COUNT = 2048

    def __init__(self, backup_dir: Path, db_path: Path) -> None:
        self._backup_dir = backup_dir
        self._db_path = db_path

    @property
    def restart_required(self) -> bool:
        return restore_intent(self._db_path).exists()

    def create_backup(self, backup_type: str = "manual") -> BackupInfo:
        """Create a new backup archive.

        Uses SQLite's online backup API to safely copy the database while
        the application may be actively writing to it.

        Args:
            backup_type: Either "manual" (user-triggered) or "scheduled".

        Returns:
            BackupInfo with details about the created archive.

        Raises:
            BackupError: If the backup cannot be created or fails verification.
        """
        try:
            self._backup_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise BackupError(f"Cannot create backup directory: {exc}") from exc

        timestamp = datetime.now(get_timezone()).strftime("%Y%m%d_%H%M%S")
        filename = f"{BACKUP_PREFIX}{timestamp}{BACKUP_EXTENSION}"
        try:
            with tempfile.TemporaryDirectory(dir=self._backup_dir, prefix=".backup-") as work:
                scratch = Path(work)
                tmp_db = scratch / DB_FILENAME
                if not self._db_path.is_file():
                    raise BackupError(f"Database file not found: {self._db_path}")
                self._backup_database(tmp_db)
                revision = verify_snapshot(tmp_db)
                db_size = tmp_db.stat().st_size
                metadata = {
                    "schema_revision": revision,
                    "db_sha256": digest(tmp_db),
                    "pullbox_version": pullbox.__version__,
                    "created_at": datetime.now(UTC).isoformat(),
                    "backup_type": backup_type,
                    "db_size_bytes": db_size,
                    "contents": [DB_FILENAME],
                    "notes": (
                        "Restore this backup by placing the zip in your backup directory "
                        "and using the Pullbox UI or API restore endpoint. "
                        "IMPORTANT: Keep the same resolved application secret after restore. "
                        "For normal Docker installs, preserve /data/config.xml. For "
                        "env-managed deployments, keep PULLBOX_SECRET_KEY unchanged. "
                        "Changing the secret prevents encrypted credentials from decrypting "
                        "and invalidates existing browser sessions."
                    ),
                }
                staged = scratch / "snapshot.zip"
                with ZipFile(staged, "x", ZIP_DEFLATED) as archive:
                    archive.write(tmp_db, DB_FILENAME)
                    archive.writestr(METADATA_FILENAME, json.dumps(metadata, indent=2))
                if verify_archive(staged) != metadata:
                    raise BackupError("Backup manifest changed during verification.")
                zip_path = publish_snapshot(staged, self._backup_dir / filename)
                filename = zip_path.name
        except BackupInputError as exc:
            raise BackupError(
                "Backup ZIP failed verification. Previous backups were kept."
            ) from exc
        except (sqlite3.Error, OSError) as exc:
            logger.error("backup_creation_failed", error=str(exc), exc_info=True)
            raise BackupError(f"Backup creation failed: {exc}") from exc

        zip_size = zip_path.stat().st_size

        logger.info(
            "backup_created",
            filename=filename,
            size_bytes=zip_size,
            db_size_bytes=db_size,
            backup_type=backup_type,
        )

        return BackupInfo(
            filename=filename,
            created_at=str(metadata["created_at"]),
            size_bytes=zip_size,
            pullbox_version=pullbox.__version__,
            db_size_bytes=db_size,
            backup_type=backup_type,
        )

    def list_backups(self) -> list[BackupInfo]:
        """List all backup archives in the backup directory.

        Returns backups sorted by creation time, newest first.
        """
        if not self._backup_dir.is_dir():
            return []

        backups: list[BackupInfo] = []
        for path in sorted(
            self._backup_dir.glob(f"{BACKUP_PREFIX}*{BACKUP_EXTENSION}"), reverse=True
        ):
            try:
                info = self._read_backup_info(path)
                if info:
                    backups.append(info)
            except Exception:
                logger.warning("backup_metadata_read_failed", filename=path.name)
                # Include it anyway with minimal info
                backups.append(
                    BackupInfo(
                        filename=path.name,
                        created_at=datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat(),
                        size_bytes=path.stat().st_size,
                        pullbox_version="unknown",
                        db_size_bytes=0,
                        backup_type="unknown",
                    )
                )

        return backups

    def delete_backup(self, filename: str) -> bool:
        """Delete a specific backup archive.

        Args:
            filename: Name of the backup zip file.

        Returns:
            True if deleted, False if not found.
        """
        path = self._backup_dir / filename
        if not self._is_valid_backup_path(path):
            return False

        path.unlink()
        logger.info("backup_deleted", filename=filename)
        return True

    def get_backup_path(self, filename: str) -> Path | None:
        """Return the full path to a backup file, or None if invalid/missing."""
        path = self._backup_dir / filename
        if self._is_valid_backup_path(path):
            return path
        return None

    def restore_backup(self, filename: str) -> bool:
        """Restore the database from a backup archive.

        Extracts the database from the zip and replaces the current one.
        The application should be restarted after this operation.

        Args:
            filename: Name of the backup zip file.

        Returns:
            True if restored successfully, False if backup not found.
        """
        path = self._backup_dir / filename
        if not self._is_valid_backup_path(path):
            return False

        if self.restart_required:
            raise BackupError("Restart Pullbox to finish the previous restore.")
        if not self._db_path.is_file() or self._db_path.is_symlink():
            raise BackupError("The current database is unavailable for a safety copy.")
        try:
            with tempfile.TemporaryDirectory(dir=self._db_path.parent, prefix=".restore-") as work:
                candidate = Path(work) / DB_FILENAME
                prepare_restore(path, candidate)
                safety = self._safety_snapshot()
                install_restore(self._db_path, candidate, filename, safety)
        except (OSError, sqlite3.Error) as exc:
            if self.restart_required:
                raise BackupError(
                    "Restore interrupted. Restart Pullbox to verify the database."
                ) from exc
            raise BackupError("Restore could not finish. The current database was kept.") from exc
        logger.info("backup_restored", filename=filename)
        return True

    def _safety_snapshot(self) -> Path:
        stamp = datetime.now(get_timezone()).strftime("%Y%m%d_%H%M%S")
        name = f"{PRE_RESTORE_PREFIX}{stamp}{PRE_RESTORE_EXTENSION}"
        with (
            tempfile.TemporaryDirectory(dir=self._backup_dir, prefix=".safety-") as work,
            closing(sqlite3.connect(self._db_path.resolve().as_uri() + "?mode=rw", uri=True)) as db,
        ):
            version = db.execute("PRAGMA data_version").fetchone()
            staged = Path(work) / DB_FILENAME
            self._backup_database(staged)
            verify_snapshot(staged)
            safety = publish_snapshot(staged, self._backup_dir / name)
            logger.info("pre_restore_backup_created", filename=safety.name)
            # Let SQLite drain committed WAL writes, never unlink a live journal.
            busy, *_ = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            if busy or db.execute("PRAGMA data_version").fetchone() != version:
                raise BackupError("The current database is busy or changed. Retry restore later.")
            return safety

    def cleanup_old_backups(self, retention_days: int) -> int:
        """Delete scheduled backups older than the retention period.

        Manual backups are never automatically deleted.

        Args:
            retention_days: Maximum age in days for scheduled backups.

        Returns:
            Number of backups deleted.
        """
        if not self._backup_dir.is_dir():
            return 0

        cutoff = datetime.now(UTC).timestamp() - (retention_days * 86400)
        deleted = 0

        scheduled: list[tuple[float, Path]] = []
        for path in self._backup_dir.glob(f"{BACKUP_PREFIX}*{BACKUP_EXTENSION}"):
            if not self._is_valid_backup_path(path):
                continue
            info = self._read_backup_info(path)
            if info and info.backup_type == "scheduled":
                scheduled.append((self._backup_created_timestamp(path, info), path))
        if not any(created < cutoff for created, _ in scheduled):
            return 0

        # Never age out the last usable scheduled backup, even if a newer ZIP is corrupt.
        retained = False
        for created, path in sorted(scheduled, reverse=True):
            if not retained:
                try:
                    with tempfile.TemporaryDirectory(dir=self._backup_dir) as work:
                        extract_verified(path, Path(work) / DB_FILENAME)
                    retained = True
                except (BackupError, OSError):
                    logger.warning("backup_cleanup_skipped_unverified", filename=path.name)
                continue
            if created < cutoff:
                path.unlink()
                deleted += 1
                logger.info("backup_retention_cleanup", filename=path.name)

        if deleted:
            logger.info("backup_cleanup_complete", deleted=deleted, retention_days=retention_days)

        return deleted

    # ── Private helpers ────────────────────────────────────────────

    def _backup_database(self, dest: Path) -> None:
        """Use SQLite's backup API for a safe online copy."""
        last_error: sqlite3.Error | None = None

        for attempt in range(1, self._BACKUP_ATTEMPTS + 1):
            source_conn: sqlite3.Connection | None = None
            dest_conn: sqlite3.Connection | None = None
            try:
                source_uri = f"{self._db_path.resolve().as_uri()}?mode=ro"
                source_conn = sqlite3.connect(
                    source_uri,
                    uri=True,
                    timeout=self._BACKUP_BUSY_TIMEOUT_MS / 1000,
                )
                dest_conn = sqlite3.connect(
                    str(dest),
                    timeout=self._BACKUP_BUSY_TIMEOUT_MS / 1000,
                )
                source_conn.execute(_BACKUP_BUSY_TIMEOUT_PRAGMA)
                dest_conn.execute(_BACKUP_BUSY_TIMEOUT_PRAGMA)
                source_conn.backup(
                    dest_conn,
                    pages=self._BACKUP_RETRY_PAGE_COUNT,
                    sleep=0.05,
                )
                return
            except sqlite3.Error as exc:
                last_error = exc
                if dest.exists():
                    dest.unlink(missing_ok=True)
                if not self._is_transient_backup_error(exc) or attempt >= self._BACKUP_ATTEMPTS:
                    raise
                delay = self._BACKUP_RETRY_BASE_DELAY_SECONDS * attempt
                logger.warning(
                    "backup_database_retrying",
                    attempt=attempt,
                    max_attempts=self._BACKUP_ATTEMPTS,
                    delay_seconds=delay,
                    error=str(exc),
                )
                time.sleep(delay)
            finally:
                if dest_conn is not None:
                    dest_conn.close()
                if source_conn is not None:
                    source_conn.close()

        if last_error is not None:
            raise last_error

    @staticmethod
    def _is_transient_backup_error(exc: sqlite3.Error) -> bool:
        """Return True when a backup failure looks retryable."""
        message = str(exc).lower()
        return any(
            marker in message
            for marker in (
                "disk i/o error",
                "database is locked",
                "database table is locked",
                "locking protocol",
                "database busy",
            )
        )

    def _read_backup_info(self, path: Path) -> BackupInfo | None:
        """Read metadata from a backup zip archive."""
        if not path.is_file():
            return None

        try:
            with ZipFile(path, "r") as zf:
                if zf.getinfo(METADATA_FILENAME).file_size > 64 * 1024:
                    return None
                meta = json.loads(zf.read(METADATA_FILENAME))
                if not isinstance(meta, dict):
                    return None
        except Exception:
            return None

        return BackupInfo(
            filename=path.name,
            created_at=meta.get("created_at", ""),
            size_bytes=path.stat().st_size,
            pullbox_version=meta.get("pullbox_version", "unknown"),
            db_size_bytes=meta.get("db_size_bytes", 0),
            backup_type=meta.get("backup_type", "unknown"),
        )

    @staticmethod
    def _backup_created_timestamp(path: Path, info: BackupInfo | None) -> float:
        """Return the best-known creation timestamp for a backup archive."""
        if info is not None and info.created_at:
            try:
                created_at = datetime.fromisoformat(info.created_at)
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=UTC)
                return created_at.timestamp()
            except (TypeError, ValueError):
                pass
        return path.stat().st_mtime

    def _is_valid_backup_path(self, path: Path) -> bool:
        """Verify a path is a valid backup file inside the backup directory."""
        try:
            # Resolve to prevent path traversal
            resolved = path.resolve()
            backup_dir_resolved = self._backup_dir.resolve()
            return (
                not path.is_symlink()
                and path.parent == self._backup_dir
                and resolved.parent == backup_dir_resolved
                and resolved.name.startswith(BACKUP_PREFIX)
                and resolved.name.endswith(BACKUP_EXTENSION)
                and resolved.is_file()
            )
        except (OSError, ValueError):
            return False
