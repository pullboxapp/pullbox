"""Plan and verify an isolated SQLite schema upgrade for an offline rehearsal."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import URL, create_engine, select

from alembic import command
from pullbox.models import Base
from pullbox.services.migration_backup_input import BackupInputError

if TYPE_CHECKING:
    import sqlite3
    from collections.abc import Iterator


@dataclass(frozen=True)
class UpgradePlan:
    source_sha256: str
    revisions: list[str]
    descriptions: dict[str, str]
    required_bytes: int
    available_bytes: int
    confirmation: str


def _config() -> Config:
    root = Path(__file__).resolve().parents[3]
    location = root / "alembic" if root.joinpath("src").is_dir() else Path("/app/alembic")
    config = Config()
    config.set_main_option("script_location", str(location).replace("%", "%%"))
    return config


def _digest(snapshot: Path) -> str:
    with snapshot.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def plan_upgrade(snapshot: Path, source: str, target: str) -> UpgradePlan:
    # Copy, table rebuild and rollback journal, plus headroom. Recheck on
    # the rehearsal host; free space is not part of the operator's approval.
    required = 3 * snapshot.stat().st_size + 256 * 1024 * 1024
    available = shutil.disk_usage(tempfile.gettempdir()).free
    if available < required:
        raise BackupInputError("upgrade_space")
    try:
        scripts = ScriptDirectory.from_config(_config())
        pending = list(reversed(list(scripts.iterate_revisions(target, source))))
        revisions = [step.revision for step in pending]
        descriptions = {step.revision: step.doc for step in pending}
        script_hashes = [_digest(Path(step.path)) for step in pending]
    except Exception as exc:
        raise BackupInputError("upgrade_unavailable") from exc
    digest = _digest(snapshot)
    binding = ["rehearsal-v1", digest, source, target, revisions, script_hashes]
    confirmation = hashlib.sha256(json.dumps(binding).encode()).hexdigest()
    return UpgradePlan(digest, revisions, descriptions, required, available, confirmation)


def _upgrade(path: Path, target: str) -> None:
    # The deployment URL (including PULLBOX_DB_URL) must never select the engine.
    engine = create_engine(URL.create("sqlite", database=str(path)), hide_parameters=True)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA trusted_schema=OFF")
            conn.exec_driver_sql("PRAGMA journal_mode=DELETE")
            config = _config()
            config.attributes["connection"] = conn
            command.upgrade(config, target)
    finally:
        engine.dispose()


def upgrade_restore_copy(path: Path, target: str) -> None:
    """Run migrations only against the private, disposable restore candidate."""
    try:
        _upgrade(path, target)
    except Exception as exc:
        raise BackupInputError("upgrade_failed") from exc


@contextmanager
def upgraded_copy(snapshot: Path, plan: UpgradePlan, confirmation: str) -> Iterator[Path]:
    if confirmation != plan.confirmation:
        raise BackupInputError("upgrade_confirmation_mismatch")
    with tempfile.TemporaryDirectory(prefix="pullbox-upgrade-") as scratch:
        copy = Path(scratch) / "rehearsal.db"
        copy.touch(mode=0o600, exist_ok=False)
        shutil.copyfile(snapshot, copy)
        if _digest(copy) != plan.source_sha256:
            raise BackupInputError("backup_changed")
        upgrade_restore_copy(copy, plan.revisions[-1])
        yield copy


def _rating_update(before: dict[str, object], after: dict[str, object]) -> bool:
    """s6 copies an accepted age rating and its protection into the new field."""
    original = json.loads(str(before["snapshot_json"]))
    origins = original["origins"]
    ratings = [item for item in origins if item["field"] == "age_rating"]
    if len(ratings) != 1 or not (
        ratings[0].get("user_override") is True or ratings[0].get("provider_managed") is True
    ):
        return False
    label = original["values"].get("age_rating")
    if label is not None:
        original["values"]["content_rating"] = {"label": label}
    origins.append({**ratings[0], "field": "content_rating"})
    revision = before["revision"]
    return (
        isinstance(revision, int)
        and after["revision"] == revision + 1
        and json.loads(str(after["snapshot_json"])) == original
        and all(
            after[key] == value
            for key, value in before.items()
            if key not in ("revision", "updated_at", "snapshot_json")
        )
    )


def verify_upgrade(
    source: sqlite3.Connection,
    upgraded: sqlite3.Connection,
    original_counts: dict[str, int],
    upgraded_counts: dict[str, int],
    plan: UpgradePlan,
) -> dict[str, int]:
    """Compare original columns in primary-key order, one row pair at a time."""
    changes = {
        "original_tables_verified": len(original_counts),
        "normalized_issue_types": 0,
        "normalized_suggestion_statuses": 0,
        "updated_rating_baselines": 0,
    }
    for name, count in original_counts.items():
        if upgraded_counts.get(name) != count:
            raise BackupInputError("upgrade_data_mismatch")
        table = Base.metadata.tables[name]
        fields = [
            row[0] for row in source.execute("SELECT name FROM pragma_table_info(?)", (name,))
        ]
        # Identifiers come only from application metadata, never arbitrary input SQL.
        columns = {column.name: column for column in table.columns}
        query = str(select(*(columns[key] for key in fields)).order_by(*table.primary_key))
        for old, new in zip(source.execute(query), upgraded.execute(query), strict=True):
            if old == new:
                continue
            before = dict(zip(fields, old, strict=True))
            after = dict(zip(fields, new, strict=True))
            if name == "issues" and "p3d456789abc" in plan.revisions:
                before["issue_type"] = before["issue_type"].upper()
                changes["normalized_issue_types"] += 1
            elif name == "matching_suggestions" and "n1b23456789a" in plan.revisions:
                before["status"] = before["status"].lower()
                changes["normalized_suggestion_statuses"] += 1
            elif (
                name == "issue_metadata_baselines"
                and "s6a78901cdef" in plan.revisions
                and _rating_update(before, after)
            ):
                changes["updated_rating_baselines"] += 1
                continue
            if before != after:
                raise BackupInputError("upgrade_data_mismatch")
    # A retired ID may be higher than the largest remaining Story Arc ID.
    if source.execute("SELECT 1 FROM sqlite_schema WHERE name='sqlite_sequence'").fetchone():
        sequence = "SELECT name,seq FROM sqlite_sequence ORDER BY name,seq"
        expected = source.execute(sequence).fetchall()
        actual = upgraded.execute(sequence).fetchall()
        # g6 rebuilds the empty character table, creating a new zero counter.
        # Never discard an existing sequence, including IDs retired by deletes.
        if (
            "g6c534fa5678" in plan.revisions
            and "library_characters" not in original_counts
            and upgraded_counts.get("library_characters") == 0
            and ("library_characters", 0) in actual
        ):
            actual.remove(("library_characters", 0))
        if (
            "b71645cd6789" in plan.revisions
            and "intervention_decisions" not in original_counts
            and "pending_matches" in original_counts
        ):
            # SQLite advances AUTOINCREMENT even when a duplicate title is ignored.
            attempted = source.execute(
                "SELECT count(*) FROM pending_matches WHERE status='rejected' "
                "AND json_extract(match_details,'$.resolution_reason')='match_rejected'"
            ).fetchone()[0]
            if attempted:
                expected.append(("intervention_decisions", attempted))
                expected.sort()
        if expected != actual:
            raise BackupInputError("upgrade_data_mismatch")
    return changes
