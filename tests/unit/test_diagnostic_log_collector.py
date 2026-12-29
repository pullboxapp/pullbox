"""Tests for diagnostic log file collection helpers."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from pullbox.services.diagnostic_log_collector import MAX_LOG_FILE_BYTES, collect_log_files


def test_collect_log_files_returns_empty_for_missing_or_empty_dirs(tmp_path) -> None:
    assert collect_log_files(tmp_path / "missing") == []

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    assert collect_log_files(logs_dir) == []


def test_collect_log_files_reads_recent_log_files_and_truncates_large_files(tmp_path) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    now = datetime.now(UTC)
    recent = json.dumps(
        {
            "timestamp": now.isoformat(),
            "event": "sync",
            "issue_id": 42,
            "csrf_token": "unsafe",
            "payload": {"value": "unsafe"},
        }
    )
    stale = json.dumps({"timestamp": (now - timedelta(days=6)).isoformat(), "event": "old"})
    (logs_dir / "pullbox.log").write_text(f"bad line unsafe\n{recent}\n{stale}\n")
    (logs_dir / "utilities.log").symlink_to(logs_dir / "pullbox.log")
    (logs_dir / "readme.txt").write_text("skip me\n")
    (logs_dir / "imports.log").write_bytes(
        b"x" * (MAX_LOG_FILE_BYTES + 1000) + b"\n" + recent.encode()
    )

    collected = collect_log_files(logs_dir)

    names = [name for name, _content in collected]
    assert sorted(names) == ["imports.log", "pullbox.log"]
    for _, content in collected:
        assert b"unsafe" not in content
        assert json.loads(content)["issue_id"] == 42
