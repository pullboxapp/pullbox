"""Explicit, file-bound approval of legacy import checksums. Never rewrite an archive."""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import select

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import ConfigurationError
from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.services.manual_import_identity import ManualIssueIdentityConflictError
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.rescan_checksums import Enrichment, enrichment_records
from pullbox.services.series_rescan import inspect_rescan_file
from pullbox.services.series_rescan_identity import claims_still_valid
from pullbox.utilities.executors.series_rescan import SeriesRescanExecutor
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

BATCH_SIZE = 25


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="legacy-rescan-checksum-v1")


@dataclass(frozen=True)
class Change:
    receipt: Enrichment
    title: str
    number: str
    digest: str
    signature: dict[str, int | str]
    claims: list[tuple[str, str, str, bool]]

    def fingerprint(self) -> str:
        return hashlib.sha256(
            json.dumps(asdict(self), sort_keys=True, default=str).encode()
        ).hexdigest()

    def confirmation(self, user_id: int) -> str:
        return _signer().dumps([user_id, self.receipt.file_id, self.fingerprint()])


async def _eligible(session: AsyncSession, change: Change) -> bool:
    r = change.receipt
    issue = await session.get(Issue, r.issue_id, populate_existing=True)
    if not issue or issue.series_id != r.series_id or issue.issue_number_text != change.number:
        return False
    root = await session.get(LibraryRoot, r.root_id, populate_existing=True)
    if not root or not root.enabled or not root.allow_referenced_registrations:
        return False
    if not Path(r.path).is_relative_to(Path(root.path).resolve()):
        return False
    if (
        await session.scalar(
            select(DownloadHistory.id)
            .where(
                DownloadHistory.issue_id == issue.id,
                DownloadHistory.state.not_in([DownloadState.FAILED, DownloadState.IMPORTED]),
                DownloadHistory.imported_at.is_(None),
            )
            .limit(1)
        )
        is not None
    ):
        return False
    try:
        return await claims_still_valid(session, issue, {"identity_claims": change.claims})
    except ManualIssueIdentityConflictError:
        return False


async def preview(session: AsyncSession, file_ids: list[int] | None = None) -> tuple[Change, ...]:
    """Inspect only the registered files, never scan folders or run a rescan job."""
    receipts = await enrichment_records(session, file_ids)
    candidates = sorted(
        (r for r in receipts.values() if not r.digest), key=lambda r: (r.series_id, r.file_id)
    )
    executor = SeriesRescanExecutor()
    rows = []
    ctx: dict[str, Any] = {}
    for r in candidates:
        if not ctx or ctx["series"]["id"] != r.series_id:
            try:
                ctx = await executor.build_job_context(session, {"series_id": r.series_id})
            except ValueError:
                continue
        record = next((f for f in ctx["files"] if f["id"] == r.file_id), None)
        if not record or record["enrichment"] != r:
            continue
        item = await asyncio.to_thread(inspect_rescan_file, Path(r.path), ctx, record)
        if not item.get("checksum_review") or item["issue_id"] != r.issue_id:
            continue
        change = Change(
            r,
            ctx["series"]["title"],
            item["target_number"],
            item["proposed_digest"],
            item["signature"],
            item["identity_claims"],
        )
        if await _eligible(session, change):
            rows.append(change)
            if len(rows) == BATCH_SIZE:
                break
    return tuple(rows)


def _selection(user_id: int, tokens: list[str]) -> dict[int, str]:
    if not 1 <= len(tokens) <= BATCH_SIZE:
        raise ValueError("Invalid selection.")
    selected = {}
    signer = _signer()
    for token in tokens:
        if len(token) > 512:
            raise ValueError("Invalid checksum confirmation.")
        try:
            owner, lid, fingerprint = signer.loads(token, max_age=900)
        except BadData as exc:
            raise ValueError("Invalid or expired confirmation.") from exc
        if user_id != owner or lid in selected:
            raise ValueError("Invalid selection.")
        selected[lid] = fingerprint
    return selected


async def apply(session: AsyncSession, user_id: int, tokens: list[str]) -> int:
    selected = _selection(user_id, tokens)
    ids = sorted(selected)
    # Repeat the expensive archive and digest checks before acquiring writer locks.
    rows = await preview(session, ids)
    if {row.receipt.file_id: row.fingerprint() for row in rows} != selected:
        raise ValueError("The checksum review changed.")
    async with metadata_write_scope(session):
        files = {
            f.id: f
            for f in await session.scalars(
                select(LibraryFile)
                .where(LibraryFile.id.in_(ids))
                .order_by(LibraryFile.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        }
        await ensure_no_active_import_file_mutation(session)
        if await enrichment_records(session, ids) != {
            row.receipt.file_id: row.receipt for row in rows
        }:
            raise ValueError("The import evidence changed.")
        for row in rows:
            if not await _eligible(session, row):
                raise ValueError("The issue is no longer eligible.")
        for row in rows:
            path = Path(row.receipt.path)
            try:
                signature = await asyncio.to_thread(build_file_identity_signature, path)
            except (ConfigurationError, OSError) as exc:
                raise ValueError("The file is no longer available.") from exc
            if row.signature != signature or path.is_symlink():
                raise ValueError("The file changed during confirmation.")
            files[row.receipt.file_id].file_hash = row.digest
        await session.flush()
    return len(rows)
