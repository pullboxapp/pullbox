"""Export library executor — CSV and JSON export with field selection.

Exports library metadata to CSV (UTF-8 with BOM, comma-delimited) or
JSON (with optional pretty-printing). Supports field subset selection,
native lists, and scope filtering.
"""

from __future__ import annotations

import asyncio
import csv
import json
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import update

from pullbox.utilities.base_executor import ExecutionMode, ItemResult, JobExecutor, ProcessedItem
from pullbox.utilities.export_catalog import export_records, export_scope
from pullbox.utilities.export_output import discard_stage, plan_export, publish_export, undo_export
from pullbox.utilities.models import ItemState, UtilityJobItem
from pullbox.utilities.settings import resolve_export_directory

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

logger = structlog.get_logger(__name__)

_VALID_FORMATS = frozenset({"csv", "json"})


# ── Standalone Export Functions ────────────────────────────────


def export_records_csv(
    records: list[dict[str, Any]],
    fields: list[str],
    output_path: Path,
) -> None:
    """Export records to CSV with UTF-8 BOM header.

    Args:
        records: List of record dicts to export.
        fields: Ordered list of field names to include as columns.
        output_path: Path to write the CSV file.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with output_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f, quoting=csv.QUOTE_MINIMAL)
        writer.writerow(fields)

        for record in records:
            row = []
            for field in fields:
                value = record.get(field)
                if value is None:
                    row.append("")
                elif isinstance(value, (list, dict)):
                    row.append(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
                else:
                    row.append(str(value))
            writer.writerow(row)


def export_records_json(
    records: list[dict[str, Any]],
    fields: list[str],
    output_path: Path,
    pretty: bool = False,
    multi_value_fields: set[str] | None = None,
) -> None:
    """Export records to JSON.

    Args:
        records: List of record dicts to export.
        fields: List of field names to include.
        output_path: Path to write the JSON file.
        pretty: If True, indent with 2 spaces.
        multi_value_fields: Set of field names whose pipe-separated
            values should be split into arrays.
    """
    output_path.parent.mkdir(parents=True, exist_ok=True)
    mv_fields = multi_value_fields or set()

    exported: list[dict[str, Any]] = []
    for record in records:
        entry: dict[str, Any] = {}
        for field in fields:
            value = record.get(field)
            if field in mv_fields and isinstance(value, str) and "|" in value:
                entry[field] = [v.strip() for v in value.split("|")]
            else:
                entry[field] = value
        exported.append(entry)

    indent = 2 if pretty else None
    with output_path.open("w", encoding="utf-8") as f:
        json.dump(exported, f, ensure_ascii=False, indent=indent)


# ── Executor ───────────────────────────────────────────────────


class ExportLibraryExecutor(JobExecutor):
    """Executor for library data export to CSV or JSON."""

    execution_mode = ExecutionMode.ASYNC

    def __init__(self, factory: async_sessionmaker[AsyncSession] | None = None) -> None:
        self._factory = factory

    def validate_config(self, job_config: dict[str, Any]) -> list[str]:
        errors: list[str] = []
        fmt = job_config.get("format")
        if not fmt:
            errors.append("format is required ('csv' or 'json')")
        elif not isinstance(fmt, str) or fmt not in _VALID_FORMATS:
            errors.append(f"Invalid format: {fmt}. Supported: {', '.join(sorted(_VALID_FORMATS))}")
        try:
            export_scope(job_config.get("fields", []), job_config.get("scope"))
        except ValueError as exc:
            errors.append(str(exc))
        return errors

    async def build_job_context(
        self,
        session: Any,
        job_config: dict[str, Any],
    ) -> dict[str, Any]:
        # Queued work must inspect the leased item's checkpoint before reading
        # the catalog. A resumed snapshot may predate the current library.
        if self._factory is not None:
            return {}
        return {"records": await self._records(session, job_config)}

    async def _records(
        self, session: AsyncSession, job_config: dict[str, Any]
    ) -> list[dict[str, Any]]:
        records = await self._fetch_export_records(
            session, job_config.get("fields", []), job_config.get("scope")
        )
        # The original page always sent this option, even for CSV. Replay
        # those jobs with their original delimiter and optional JSON splitting.
        if "multi_value_fields" in job_config:
            for row in records:
                for key in ("prices", "cover_brands", "distribution", "publication_edition"):
                    if isinstance(items := row.get(key), list):
                        row[key] = " | ".join(items) or None
        return records

    async def generate_items(
        self,
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Generate a single export item."""
        return [
            {
                "operation": "export",
                "file_path": None,
            }
        ]

    @staticmethod
    def _stage(records: list[dict[str, Any]], config: dict[str, Any]) -> dict[str, Any]:
        fmt = config.get("format", "csv")
        fields = config.get("fields", [])
        if fmt not in _VALID_FORMATS:
            raise ValueError("Choose CSV or JSON.")
        folder = resolve_export_directory(config.get("export_folder"))
        folder.mkdir(parents=True, exist_ok=True)
        # Once journaled, a complete stage belongs to the item across restarts.
        stage = (
            Path(tempfile.mkdtemp(dir=folder.resolve(strict=True), prefix=".pullbox-export-"))
            / "output"
        )
        try:
            if fmt == "csv":
                export_records_csv(records, fields, stage)
            else:
                export_records_json(
                    records,
                    fields,
                    stage,
                    pretty=config.get("pretty", False),
                    multi_value_fields=set(config.get("multi_value_fields", [])),
                )
            return {
                **plan_export(stage, datetime.now(UTC).strftime("%Y%m%d_%H%M%S"), fmt),
                "format": fmt,
                "record_count": len(records),
                "field_count": len(fields),
            }
        except Exception:
            stage.unlink(missing_ok=True)
            stage.parent.rmdir()
            raise

    async def _checkpoint(self, item: dict[str, Any], output: dict[str, Any]) -> None:
        assert self._factory is not None
        async with self._factory.begin() as db:
            saved = await db.scalar(
                update(UtilityJobItem)
                .where(
                    UtilityJobItem.id == item["id"], UtilityJobItem.state == ItemState.IN_PROGRESS
                )
                .values(before_state=json.dumps({**item, "export": output}))
                .returning(UtilityJobItem.id)
            )
            if saved is None:
                raise ValueError("Export is no longer active. Review the export folder.")

    async def process_item_async(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        start = time.monotonic()
        item_id = item_data["id"]
        staged = None
        try:
            assert self._factory is not None
            recovering = "export" in item_data
            if recovering:
                plan = item_data["export"]
            else:
                async with self._factory() as db:
                    records = await self._records(db, job_config)
                staged = await asyncio.to_thread(self._stage, records, job_config)
                await self._checkpoint(item_data, staged)
                plan = staged
            output = await asyncio.to_thread(publish_export, plan, recovering=recovering)
            # Retain the post-rename change time even if the queue is interrupted
            # before committing its normal completed-item receipt.
            await self._checkpoint(item_data, output)
            return self._completed(item_id, start, output)
        except Exception as exc:
            if staged is not None:
                await asyncio.to_thread(discard_stage, staged)
            return self._failure(item_id, start, exc)

    def process_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        """Standalone export without a queue lease."""
        start = time.monotonic()
        item_id = item_data.get("id", "unknown")
        plan = None
        try:
            records = (job_context or {}).get("records", item_data.get("records", []))
            plan = self._stage(records, job_config)
            return self._completed(item_id, start, publish_export(plan, recovering=False))
        except Exception as exc:
            if plan is not None:
                discard_stage(plan)
            return self._failure(item_id, start, exc)

    @staticmethod
    def _completed(item_id: str, start: float, output: dict[str, Any]) -> ProcessedItem:
        message = f"Exported {output['record_count']} records to {Path(output['path']).name}"
        return ProcessedItem(
            item_id=item_id,
            result=ItemResult.COMPLETED,
            after_state=output,
            duration_ms=int((time.monotonic() - start) * 1000),
            log_entries=[
                ("INFO", message, {"format": output["format"], "fields": output["field_count"]})
            ],
        )

    @staticmethod
    def _failure(item_id: str, start: float, exc: Exception) -> ProcessedItem:
        return ProcessedItem(
            item_id=item_id,
            result=ItemResult.FAILED,
            duration_ms=int((time.monotonic() - start) * 1000),
            error_message=str(exc),
            log_entries=[("ERROR", f"Export failed: {exc}", {})],
        )

    def rollback_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        """Remove only the original, unchanged export."""
        start = time.monotonic()
        item_id = item_data.get("id", "unknown")

        try:
            after_state = item_data.get("after_state", {})
            if isinstance(after_state, str):
                after_state = json.loads(after_state)
            deleted = undo_export(after_state)
            message = "Deleted export file" if deleted else "Export file was already absent"

            duration_ms = int((time.monotonic() - start) * 1000)
            return ProcessedItem(
                item_id=item_id,
                result=ItemResult.COMPLETED,
                duration_ms=duration_ms,
                log_entries=[("INFO", message, {})],
            )
        except Exception as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            return ProcessedItem(
                item_id=item_id,
                result=ItemResult.FAILED,
                duration_ms=duration_ms,
                error_message=f"Rollback failed: {exc}",
                log_entries=[("ERROR", f"Rollback failed: {exc}", {})],
            )

    _fetch_export_records = staticmethod(export_records)
