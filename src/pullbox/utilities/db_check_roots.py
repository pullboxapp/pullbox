"""Isolated root corrections must not implicitly refresh registration details."""

import asyncio
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import ValidationError
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.models import LibraryFile, Series
from pullbox.models.library import LibraryFileStorageMode
from pullbox.services import db_check_continuity as continuity
from pullbox.services.db_check_files import Scope, proof, scan_scope
from pullbox.services.library_mutation_coordination import (
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.services.rescan_checksums import current_digest
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation


async def root_evidence(
    db: AsyncSession, scope: Scope, record_id: int | None, context: dict[str, Any]
) -> dict[str, Any] | None:
    if (
        not record_id
        or context["target_root_id"] != scope.root["id"]
        or context["target_root_path"] != scope.root["path"]
    ):
        return None
    if context["repair_kind"] == "series_root_id":
        series = await db.get(Series, record_id)
        if not series or not series.path or not Path(series.path).is_dir():
            return None
        folder = Path(series.path).stat()
        return dict(
            previous_root_id=series.library_root_id,
            review=continuity.fingerprint(
                (
                    scope.root,
                    series.created_at,
                    series.path,
                    series.comicvine_id,
                    folder.st_dev,
                    folder.st_ino,
                )
            ),
        )
    file = await db.get(LibraryFile, record_id)
    if not file:
        return None
    managed = file.storage_mode == LibraryFileStorageMode.MANAGED
    owner = file.issue_id or file.copy_issue_id
    if not owner or not scope.root["manage" if managed else "reference"]:
        return None
    digest = await current_digest(db, file)
    if not digest:
        return None
    proofs = await continuity.bindings(db, [owner], correcting_root=True)
    if owner not in proofs:
        return None
    return dict(
        previous_root_id=file.library_root_id,
        digest=digest,
        review=continuity.fingerprint((scope.root, proofs[owner])),
    )


async def repair_root(db: AsyncSession, scope: Scope, item: dict[str, Any]) -> None:
    context = item["context"]
    path = Path(item["file_path"])
    directory = context["repair_kind"] == "series_root_id"
    changed = "The root or registration changed. Preview Database Check again."
    signature = None
    if not directory:
        signature = await asyncio.to_thread(proof, path) if scope.safe(path) else None
        if not signature or signature["content_digest"] != context["digest"]:
            raise ValidationError(changed)
    await lock_file_mutation_admission(db)
    await ensure_no_active_import_file_mutation(db)
    await require_no_archive_publication(db, path, include_descendants=directory)
    if await scan_scope(db, str(scope.folder)) != scope or not scope.safe(path):
        raise ValidationError(changed)
    record_id = item["record_id"]
    record: Series | LibraryFile | None
    if directory:
        record = await db.get(Series, record_id, with_for_update=True, populate_existing=True)
        if not record or record.path != str(path):
            raise ValidationError(changed)
    else:
        record = await db.get(LibraryFile, record_id, with_for_update=True, populate_existing=True)
        if (
            not record
            or record.file_path != str(path)
            or not signature
            or any(signature.get(k) != v for k, v in build_file_identity_signature(path).items())
        ):
            raise ValidationError(changed)
    evidence = await root_evidence(db, scope, record_id, context)
    if not evidence or any(context.get(k) != v for k, v in evidence.items()):
        raise ValidationError(changed)
    record.library_root_id = scope.root["id"]
