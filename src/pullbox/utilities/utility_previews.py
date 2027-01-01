"""Saved previews for planners that must inspect a selection as a whole."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from fastapi.responses import JSONResponse

from pullbox.utilities.base_executor import ItemResult, ProcessedItem
from pullbox.utilities.models import JobState, JobType
from pullbox.utilities.saved_previews import UNAVAILABLE, Analysis, PreviewExecutor, read_page

if TYPE_CHECKING:
    from collections.abc import Iterable

    from pydantic import BaseModel
    from sqlalchemy.ext.asyncio import AsyncSession

PAGE_SIZE = 100
_ROW_FIELDS = {
    "convert": ("files", "blocked"),
    "mass-convert": ("items",),
    "rename": ("items",),
    "permissions": ("items",),
    "db-check": ("findings",),
}


async def build(kind: str, options: dict[str, Any], db: AsyncSession) -> BaseModel:
    from pullbox.utilities import preview_builders, schemas
    from pullbox.utilities import router as api

    if kind == "convert":
        return await api._build_file_preview(schemas.ConvertPreviewRequest(**options), db)
    if kind == "mass-convert":
        return await preview_builders.build_mass_convert_preview(
            schemas.MassConvertPreviewRequest(**options),
            session=db,
            load_trash_context=api._resolve_utility_trash_context,
        )
    if kind == "rename":
        return await preview_builders.build_mass_rename_preview(
            schemas.MassRenamePreviewRequest(**options), session=db
        )
    if kind == "permissions":
        return await preview_builders.build_library_permissions_preview(
            schemas.LibraryPermissionsPreviewRequest(**options), session=db, all_pages=True
        )
    if kind == "db-check":
        return await api._build_db_preview(schemas.DBCheckPreviewRequest(**options), db)
    raise ValueError(UNAVAILABLE)


class SnapshotExecutor(PreviewExecutor):
    async def generate_items(
        self,
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> Iterable[dict[str, Any]]:
        assert job_context is not None
        async with job_context["sessions"]() as db:
            response = await build(job_config["preview_kind"], job_config["options"], db)
        # Cross-file collisions and confirmation tokens require one complete plan.
        # Persist all pages atomically during preparation, including empty selections.
        data = response.model_dump(mode="json")
        columns = {key: data.pop(key) for key in _ROW_FIELDS[job_config["preview_kind"]]}
        longest = max(len(rows) for rows in columns.values())
        return (
            {
                "operation": "preview",
                "page": {
                    **data,
                    **{key: rows[i : i + PAGE_SIZE] for key, rows in columns.items()},
                },
            }
            for i in range(0, max(1, longest), PAGE_SIZE)
        )

    async def process_item_async(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        return ProcessedItem(
            item_data["id"],
            ItemResult.COMPLETED,
            before_state={"operation": "preview"},
            after_state=item_data["page"],
        )


PLANS = {
    kind: Analysis(
        kind,
        job_type,
        f"{title} preview",
        SnapshotExecutor,
        f"/utilities/{path}?preview_run={{job_id}}",
        unit="pages",
    )
    for kind, job_type, title, path in (
        ("convert", JobType.FILE_CONVERT, "File Converter", "converter"),
        ("mass-convert", JobType.MASS_CONVERT_PIPELINE, "Mass Convert", "mass-convert"),
        ("rename", JobType.MASS_RENAME, "Mass Rename", "mass-rename"),
        ("permissions", JobType.LIBRARY_PERMISSIONS, "Library Permissions", "permissions"),
        ("db-check", JobType.DB_CHECK_CLEANUP, "DB Check & Cleanup", "db-check"),
    )
}


def _error(message: str = UNAVAILABLE, status: int = 409) -> JSONResponse:
    return JSONResponse({"error": {"message": message}}, status_code=status)


async def open_snapshot(
    db: AsyncSession, owner: int, kind: str, key: str, offset: int = 0
) -> JSONResponse:
    plan = PLANS.get(kind)
    if not plan or not (job := await plan.find(db, owner, key)):
        return _error(status=404)
    if not job.is_terminal:
        return JSONResponse({"state": job.state}, status_code=202)
    if job.state != JobState.COMPLETED or not job.total_items or offset < 0 or offset % PAGE_SIZE:
        return _error(job.error_message or UNAVAILABLE)
    # Only permissions currently has server-side paging. Keep the other contracts
    # intact: rename needs the entire selection for exact approval and collision checks.
    paged = kind == "permissions"
    try:
        result = await read_page(
            db, job, offset // PAGE_SIZE + 1, 1 if paged else job.total_items, "all", "asc"
        )
        if not result.rows:
            return _error()
        pages = [json.loads(row.after_state or "{}") for row in result.rows]
        preview = pages[0].copy()
        for field in _ROW_FIELDS[kind]:
            preview[field] = [item for page in pages for item in page[field]]
        options = json.loads(job.config)["options"]
    except (ValueError, KeyError, TypeError):
        return _error()
    return JSONResponse(
        {"options": options, "preview": preview}, headers={"Cache-Control": "no-store"}
    )
