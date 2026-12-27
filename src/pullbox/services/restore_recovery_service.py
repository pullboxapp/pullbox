"""Post-restore aftercare for database restore-point recovery.

Database restore points intentionally contain only the SQLite database. This
service uses a durable marker to hold historical work before startup, then
checks current files and chapter links without changing them.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from pullbox.config import get_settings
from pullbox.core.backup_storage import sqlite_backup_path

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from pullbox.services.restore_holds import RestoreHold

logger = structlog.get_logger(__name__)

RESTORE_RECOVERY_MARKER_FILENAME = "restore_recovery_pending.json"
RESTORE_RECOVERY_STATUS_FILENAME = "restore_recovery_status.json"

_STEP_DEFINITIONS = (
    ("held", "Historical work"),
    ("files", "Library files"),
    ("chapters", "Story Arc chapters"),
)

_DB_CHECK_RECOMMENDATION = {
    "key": "db_check",
    "label": "Utilities > Database Check",
    "message": "Review library registrations and file paths before making repairs.",
}


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _data_dir(data_dir: Path | None = None) -> Path:
    return data_dir or get_settings().data_dir


def _marker_path(data_dir: Path | None = None) -> Path:
    return _data_dir(data_dir) / RESTORE_RECOVERY_MARKER_FILENAME


def _status_path(data_dir: Path | None = None) -> Path:
    return _data_dir(data_dir) / RESTORE_RECOVERY_STATUS_FILENAME


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8") as stream:
        json.dump(payload, stream, indent=2, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    tmp_path.replace(path)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _empty_step_status(status: str = "pending") -> list[dict[str, str]]:
    return [
        {
            "key": key,
            "label": label,
            "status": status,
            "message": "",
        }
        for key, label in _STEP_DEFINITIONS
    ]


def _idle_status() -> dict[str, Any]:
    return {
        "status": "idle",
        "restore_filename": None,
        "requested_at": None,
        "started_at": None,
        "completed_at": None,
        "current_step": None,
        "message": "No restore recovery is pending.",
        "steps": [],
        "recommendations": [_DB_CHECK_RECOMMENDATION],
    }


def has_pending_restore_recovery(*, data_dir: Path | None = None) -> bool:
    """Return True when startup should run post-restore aftercare."""
    return (
        sqlite_backup_path(get_settings().db_url) is not None and _marker_path(data_dir).is_file()
    )


def mark_restore_recovery_pending(
    restore_filename: str,
    *,
    data_dir: Path | None = None,
) -> dict[str, Any]:
    """Record that post-restore recovery should run after the next restart."""
    requested_at = _utc_now()
    marker = {
        "restore_filename": restore_filename,
        "requested_at": requested_at,
    }
    status: dict[str, Any] = {
        "status": "pending",
        "restore_filename": restore_filename,
        "requested_at": requested_at,
        "started_at": None,
        "completed_at": None,
        "current_step": None,
        "message": "Post-restore recovery will run after Pullbox restarts.",
        "steps": _empty_step_status(),
        "recommendations": [_DB_CHECK_RECOMMENDATION],
    }
    _write_json(_marker_path(data_dir), marker)
    _write_json(_status_path(data_dir), status)
    logger.info("restore_recovery_marked_pending", restore_filename=restore_filename)
    return status


def get_restore_recovery_status(*, data_dir: Path | None = None) -> dict[str, Any]:
    """Return the latest post-restore recovery status."""
    status = _read_json(_status_path(data_dir))
    if status is None:
        return _idle_status()
    status.setdefault("recommendations", [_DB_CHECK_RECOMMENDATION])
    return status


def _pending(data_dir: Path | None) -> dict[str, Any] | None:
    path = _marker_path(data_dir)
    if sqlite_backup_path(get_settings().db_url) is None or not path.exists():
        return None
    marker = _read_json(path)
    if not marker or not marker.get("requested_at") or not marker.get("restore_filename"):
        raise RuntimeError("Invalid restore marker. Cannot safely resume historical work.")
    return marker


async def prepare_restore_recovery(
    factory: async_sessionmaker[AsyncSession], *, data_dir: Path | None = None
) -> RestoreHold | None:
    """Fence historical work synchronously, before any startup recovery or scheduling."""
    from pullbox.services.restore_holds import hold_restored_work

    marker = _pending(data_dir)
    if not marker:
        return None
    hold = await hold_restored_work(factory, marker["requested_at"])
    logger.info("restore_work_held", already_applied=hold.already_applied, **hold.counts)
    return hold


def _describe(key: str, result: dict[str, Any]) -> tuple[bool, str]:
    if key == "held":
        if not any(result.values()):
            return False, "No unfinished work found."
        counts = ", ".join(f"{k.replace('_', ' ')}: {n}" for k, n in result.items() if n)
        return True, f"Held for review: {counts}. Check Queue and History before resuming."
    if key == "files":
        message = (
            f"{result['verified']} verified, {result['changed']} changed, "
            f"{result['missing']} missing, "
            f"{result['unverified']} without a checksum, {result['unavailable']} inaccessible. "
            f"Registrations without an issue: {result['detached']}."
        )
        return any(
            result[k] for k in ("changed", "missing", "unverified", "unavailable", "detached")
        ), message
    return bool(result["missing"]), (
        f"{result['missing']} missing chapter links. "
        f"Exact matches available for review: {result['exact']}."
    )


async def run_restore_recovery_if_pending(*, data_dir: Path | None = None) -> dict[str, Any] | None:
    """Report differences only. A restart may repeat the read, never the queue hold."""
    from pullbox.database import get_session_factory
    from pullbox.services.restore_holds import hold_restored_work
    from pullbox.services.restore_reconciliation import check_chapters, check_files

    marker = _pending(data_dir)
    if not marker:
        return None
    factory = get_session_factory()
    token = marker["requested_at"]
    status = {
        **_idle_status(),
        **marker,
        "status": "running",
        "started_at": _utc_now(),
        "message": "Checking restored records against your library. No repairs will be made.",
        "steps": _empty_step_status(),
        "recommendations": [],
    }

    def save() -> bool:
        # A new restore supersedes an unfinished report.
        if _pending(data_dir) != marker:
            return False
        _write_json(_status_path(data_dir), status)
        return True

    held = (await hold_restored_work(factory, token)).counts
    checks = {"files": check_files, "chapters": check_chapters}
    for step in status["steps"]:
        key = step["key"]
        step["status"] = "running"
        status["current_step"] = key
        if not save():
            return None
        try:
            result = held if key == "held" else await checks[key](factory)
            attention, step["message"] = _describe(key, result)
            status[key] = result
            step["status"] = "attention" if attention else "completed"
            if key == "files" and attention:
                status["recommendations"].append(_DB_CHECK_RECOMMENDATION)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("restore_review_step_failed", step=key)
            step.update(
                status="failed",
                message="Check incomplete. See the application log and restart to retry.",
            )
    failed = any(s["status"] == "failed" for s in status["steps"])
    review = any(s["status"] == "attention" for s in status["steps"])
    status.update(
        status="attention" if failed or review else "completed",
        current_step=None,
        completed_at=None if failed else _utc_now(),
        message=(
            "Some checks did not finish."
            if failed
            else "Review the differences below."
            if review
            else "Post-restore checks complete."
        )
        + " No files, checksums or chapter links were changed.",
    )
    if save() and not failed:
        _marker_path(data_dir).unlink(missing_ok=True)
    logger.info("restore_review_finished", status=status["status"])
    return status
