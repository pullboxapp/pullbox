"""Collect bounded, timestamped, structured Pullbox events only."""

from __future__ import annotations

import json
import os
import re
import stat
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from pullbox.core.metadata_identity import MetadataSource
from pullbox.services.diagnostic_sanitizer import sanitize_package

if TYPE_CHECKING:
    from pathlib import Path

MAX_LOG_FILE_BYTES = 10 * 1024 * 1024
MAX_LOG_BYTES = 30 * 1024 * 1024
LOG_DAYS = 5
_LOG_NAME = re.compile(r"(pullbox|imports|utilities)\.log(?:\.\d{1,4})?")
_FIELDS = frozenset(
    [
        "timestamp",
        "level",
        "event",
        "message",
        "logger",
        "component",
        "phase",
        "stage",
        "operation",
        "workflow",
        "inherited_fields",
        "publication_id",
        "catalog_count",
        "partial",
        "field_count",
        "journaled",
        "destination",
        "checksum_verified",
        "recovery_state",
        "verification_state",
        "evidence",
        "savepoint",
        "omitted",
        "discarded_events",
        "action",
        "status",
        "outcome",
        "job_id",
        "job_type",
        "item_id",
        "run_id",
        "request_id",
        "correlation_id",
        "operation_id",
        "parent_operation_id",
        "trigger_request_id",
        "trigger_type",
        "database_result",
        "related_job_id",
        "final_state",
        "task_id",
        "prior_run_id",
        "issue_id",
        "series_id",
        "story_arc_id",
        "file_id",
        "library_file_id",
        "artwork_id",
        "replans",
        "library_root_id",
        "identity_id",
        "issue_number",
        "provider",
        "source",
        "source_id",
        "external_id",
        "linked_id",
        "parent_id",
        "metadata_source",
        "error_code",
        "error_type",
        "exception_type",
        "reason_code",
        "reason",
        "retryable",
        "retry_at",
        "resume_at",
        "duration_ms",
        "elapsed_ms",
        "status_code",
        "http_status",
        "attempt",
        "count",
        "total",
        "completed",
        "failed",
        "skipped",
        "total_items",
        "completed_items",
        "failed_items",
        "skipped_items",
        "warning_count",
        "field",
        "domain",
        "revision",
        "worker_id",
        "expected",
        "actual",
        "updated",
        "current",
        "blocked",
        "cache_hit",
        "target_index",
        "library_saved",
    ]
)


def diagnostic_fields(data: object) -> dict[str, object]:
    """Only scalar fields from known events; never forward arbitrary context."""
    if not isinstance(data, dict):
        return {}
    fields: dict[str, object] = {
        k: v for k, v in data.items() if k in _FIELDS and isinstance(v, (str, int, bool, float))
    }
    sources = data.get("sources")
    if isinstance(sources, list):
        fields["sources"] = ",".join(
            s for s in sources[:10] if isinstance(s, str) and (s == "locg" or s in MetadataSource)
        )
    return fields


def _events(content: bytes, now: datetime, stats: Counter[str]) -> bytes:
    output = bytearray()
    cutoff = now - timedelta(days=LOG_DAYS)
    for line in content.splitlines():
        if len(line) > 65536:
            stats["oversized"] += 1
            continue
        try:
            event = json.loads(line)
            if not isinstance(event, dict) or not isinstance(event.get("timestamp"), str):
                raise ValueError
            stamp = datetime.fromisoformat(event["timestamp"])
            if stamp.tzinfo is None:
                raise ValueError
        except (ValueError, RecursionError, OverflowError):
            stats["unverified"] += 1
            continue
        if not cutoff <= stamp <= now:
            stats["outside_window"] += 1
            continue
        fields = diagnostic_fields(event)
        fields["timestamp"] = stamp.isoformat()
        if extra := diagnostic_fields(event.get("extra")):
            fields["extra"] = extra
        if event.get("exception"):
            fields["exception_present"] = True
        encoded = json.dumps(sanitize_package(fields), separators=(",", ":")).encode() + b"\n"
        if len(output) + len(encoded) > MAX_LOG_FILE_BYTES:
            stats["output_truncated"] += 1
            break
        output.extend(encoded)
        stats["included"] += 1
    return bytes(output)


def collect_log_files(
    logs_dir: Path, *, stats: Counter[str] | None = None
) -> list[tuple[str, bytes]]:
    """Scan the latest rotations first. Never copy raw bytes or follow log symlinks."""
    if not logs_dir.is_dir() or logs_dir.is_symlink():
        return []
    stats = stats if stats is not None else Counter()
    now = datetime.now(UTC)
    files: list[tuple[str, bytes]] = []
    candidates = []
    for path in logs_dir.glob("*.log*"):
        if not _LOG_NAME.fullmatch(path.name):
            stats["unsupported_files"] += 1
            continue
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode):
                candidates.append((info.st_mtime, path))
        except OSError:
            stats["read_errors"] += 1
    remaining = MAX_LOG_BYTES
    for _, path in sorted(candidates, reverse=True):
        if remaining <= 0:
            stats["files_over_budget"] += 1
            continue
        try:
            with open(
                path,
                "rb",
                opener=lambda name, flags: os.open(name, flags | getattr(os, "O_NOFOLLOW", 0)),
            ) as stream:
                size = os.fstat(stream.fileno()).st_size
                length = min(size, remaining, MAX_LOG_FILE_BYTES)
                if length < size:
                    stats["truncated_files"] += 1
                    stream.seek(size - length)
                raw = stream.read(length)
                remaining -= len(raw)
                if length < size:
                    raw = raw.partition(b"\n")[2]
            if data := _events(raw, now, stats):
                files.append((path.name, data))
        except OSError:
            stats["read_errors"] += 1
    return files
