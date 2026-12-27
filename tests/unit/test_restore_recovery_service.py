"""Tests for post-restore recovery marker and aftercare execution."""

from __future__ import annotations

import json

import pytest


def test_mark_restore_recovery_pending_writes_marker_and_status(tmp_path):
    from pullbox.services.restore_recovery_service import (
        RESTORE_RECOVERY_MARKER_FILENAME,
        RESTORE_RECOVERY_STATUS_FILENAME,
        get_restore_recovery_status,
        mark_restore_recovery_pending,
    )

    status = mark_restore_recovery_pending(
        "pullbox_backup_20260620_120000.zip",
        data_dir=tmp_path,
    )

    marker_path = tmp_path / RESTORE_RECOVERY_MARKER_FILENAME
    status_path = tmp_path / RESTORE_RECOVERY_STATUS_FILENAME
    assert marker_path.is_file()
    assert status_path.is_file()
    assert status["status"] == "pending"
    assert status["restore_filename"] == "pullbox_backup_20260620_120000.zip"

    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    assert marker["restore_filename"] == "pullbox_backup_20260620_120000.zip"
    assert get_restore_recovery_status(data_dir=tmp_path)["status"] == "pending"


@pytest.mark.asyncio
async def test_restore_review_retries_incomplete_checks_without_leaking_details(
    tmp_path, monkeypatch
):
    from unittest.mock import AsyncMock

    from pullbox.services import (
        restore_holds,
        restore_reconciliation,
    )
    from pullbox.services import (
        restore_recovery_service as service,
    )

    monkeypatch.setattr("pullbox.database.get_session_factory", lambda: object())
    monkeypatch.setattr(
        restore_holds,
        "hold_restored_work",
        AsyncMock(return_value=restore_holds.RestoreHold({"utilities": 0}, already_applied=True)),
    )
    files = AsyncMock(
        side_effect=[
            OSError("/private/path"),
            dict(verified=2, missing=0, changed=0, unverified=0, unavailable=0, detached=0),
        ]
    )
    chapters = AsyncMock(return_value={"missing": 0, "exact": 0})
    monkeypatch.setattr(restore_reconciliation, "check_files", files)
    monkeypatch.setattr(restore_reconciliation, "check_chapters", chapters)
    service.mark_restore_recovery_pending("restore.zip", data_dir=tmp_path)
    result = await service.run_restore_recovery_if_pending(data_dir=tmp_path)
    assert result["status"] == "attention"
    assert result["steps"][1]["status"] == "failed"
    assert result["steps"][2]["status"] == "completed"
    assert "/private/path" not in json.dumps(result)
    assert service.has_pending_restore_recovery(data_dir=tmp_path)
    result = await service.run_restore_recovery_if_pending(data_dir=tmp_path)
    assert result["status"] == "completed"
    assert all(step["status"] == "completed" for step in result["steps"])
    assert not service.has_pending_restore_recovery(data_dir=tmp_path)
    assert service.get_restore_recovery_status(data_dir=tmp_path) == result


@pytest.mark.asyncio
async def test_invalid_marker_blocks_startup(tmp_path):
    from pullbox.services import restore_recovery_service as service

    (tmp_path / service.RESTORE_RECOVERY_MARKER_FILENAME).write_text("{")
    with pytest.raises(RuntimeError, match="Invalid restore marker"):
        await service.prepare_restore_recovery(None, data_dir=tmp_path)


@pytest.mark.asyncio
async def test_restore_recovery_noops_without_marker(tmp_path):
    from pullbox.services.restore_recovery_service import run_restore_recovery_if_pending

    assert await run_restore_recovery_if_pending(data_dir=tmp_path) is None
