"""Explicit, file-bound approval of legacy checksums. Never rewrite an archive."""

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
from pullbox.models.download import DownloadHistory, DownloadState
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryFile, LibraryRoot
from pullbox.services.archive_metadata_publication import _fingerprint
from pullbox.services.checksum_baselines import BaselineReceipt, baseline_records, checked_digest
from pullbox.services.conversion_history import ConversionReceipt, conversion_records
from pullbox.services.file_variants import follow_verified_conversion, placement
from pullbox.services.library_mutation_coordination import (
    lock_file_mutation_admission,
    require_no_archive_publication,
)
from pullbox.services.manual_import_identity import ManualIssueIdentityConflictError
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.rescan_checksums import Enrichment, enrichment_records
from pullbox.services.rescan_ownership import can_manage
from pullbox.services.series_rescan import inspect_rescan_file
from pullbox.services.series_rescan_identity import claims_still_valid
from pullbox.utilities.executors.series_rescan import SeriesRescanExecutor
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.archive_metadata_binding import FileFingerprint

BATCH_SIZE = 25
type Receipt = Enrichment | ConversionReceipt | BaselineReceipt


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="legacy-rescan-checksum-v1")


@dataclass(frozen=True)
class Change:
    receipt: Receipt
    title: str
    number: str
    digest: str
    signature: FileFingerprint
    claims: list[tuple[str, str, str, bool]]

    @property
    def converted(self) -> bool:
        return isinstance(self.receipt, ConversionReceipt)

    @property
    def air_dc(self) -> bool:
        return isinstance(self.receipt, BaselineReceipt) and self.receipt.tth is not None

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
    if not root or not root.enabled:
        return False
    if not (
        root.allow_referenced_registrations
        if isinstance(r, Enrichment)
        else root.allow_managed_writes
    ):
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


async def _receipts(
    session: AsyncSession, file_ids: list[int] | None, *, manual: bool
) -> dict[int, Receipt]:
    result: dict[int, Receipt] = {}
    result.update(await baseline_records(session, file_ids, manual=manual))
    if manual:
        return result
    imported = await enrichment_records(session, file_ids)
    result.update({fid: r for fid, r in imported.items() if not r.digest})
    result.update(await conversion_records(session, file_ids))
    return result


def _stamp(path: Path) -> FileFingerprint | None:
    # Pin ctime too: an in-place edit can preserve both size and modification time.
    try:
        return _fingerprint(path) if path.resolve(strict=True) == path else None
    except (OSError, RuntimeError):
        return None


async def preview(
    session: AsyncSession, file_ids: list[int] | None = None, *, manual: bool = False
) -> tuple[Change, ...]:
    """Inspect only the registered files, never scan folders or run a rescan job."""
    receipts = await _receipts(session, file_ids, manual=manual)
    candidates = sorted(receipts.values(), key=lambda r: (r.series_id, r.file_id))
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
        if not record or record["path"] != r.path:
            continue
        if isinstance(r, Enrichment) and record["enrichment"] != r:
            continue
        path = Path(r.path)
        stamp = await asyncio.to_thread(_stamp, path)
        if stamp is None:
            continue
        item = await asyncio.to_thread(inspect_rescan_file, path, ctx, record)
        if item.get("issue_id") != r.issue_id or item.get("root_id") != r.root_id:
            continue
        if isinstance(r, BaselineReceipt):
            root: dict[str, Any] = next(
                (entry for entry in ctx["roots"] if entry["id"] == r.root_id), {}
            )
            if (
                item["outcome"] != "register"
                or record["issue_id"] != r.issue_id
                or not record["managed"]
                or record["digest"]
                or stamp[2:4] != (r.size, r.mtime_ns)
                or not can_manage(path, ctx["folder"], r.root_id, root)
            ):
                continue
            checked = await checked_digest(r)
            if not checked:
                continue
            digest = checked
        elif isinstance(r, ConversionReceipt):
            if (
                item["outcome"] != "register"
                or item.get("registered_id") != r.file_id
                or item.get("registered_digest") != r.digest
            ):
                continue
            digest = r.digest
        elif item.get("checksum_review"):
            digest = item["proposed_digest"]
        else:
            continue
        if stamp != await asyncio.to_thread(_stamp, path):
            continue
        change = Change(
            r,
            ctx["series"]["title"],
            item["target_number"],
            digest,
            stamp,
            item.get("identity_claims", []),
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


async def apply(
    session: AsyncSession, user_id: int, tokens: list[str], *, manual: bool = False
) -> int:
    selected = _selection(user_id, tokens)
    ids = sorted(selected)
    # Repeat the expensive archive and digest checks before acquiring writer locks.
    rows = await preview(session, ids, manual=manual)
    if {row.receipt.file_id: row.fingerprint() for row in rows} != selected:
        raise ValueError("The checksum review changed.")
    await lock_file_mutation_admission(session)
    async with metadata_write_scope(session):
        await require_no_archive_publication(
            session, *(Path(row.receipt.path) for row in rows), include_descendants=False
        )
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
        if await _receipts(session, ids, manual=manual) != {
            row.receipt.file_id: row.receipt for row in rows
        }:
            raise ValueError("The checksum evidence changed.")
        for row in rows:
            if not await _eligible(session, row):
                raise ValueError("The issue is no longer eligible.")
        for row in rows:
            path = Path(row.receipt.path)
            if row.signature != await asyncio.to_thread(_stamp, path):
                raise ValueError("The file changed during confirmation.")
            file = files[row.receipt.file_id]
            previous = placement(file)
            file.file_hash = row.digest
            await follow_verified_conversion(session, file, previous)
        await session.flush()
    return len(rows)
