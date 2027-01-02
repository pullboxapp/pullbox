"""Sanitized Blocklist views and one-time removal of the exact reviewed entry."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import timedelta
from time import monotonic

import structlog
from sqlalchemy import false, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError, PullboxError
from pullbox.core.log_sanitizer import sanitize_log_string
from pullbox.core.operation_logging import committed_event
from pullbox.models.blocklist import BlocklistEntry, BlocklistReason
from pullbox.schemas.api_blocklist import (
    BlockRecord,
    BlockType,
    ConfirmUnblock,
    UnblockPreview,
    UnblockResult,
)
from pullbox.services.api_acquisition import ReviewStore
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.blocklist_service import BlocklistService
from pullbox.services.history_identity import issue_publications
from pullbox.services.intervention_retention import failure_block_days

logger = structlog.get_logger(__name__)
_LOCATOR = re.compile(
    r"://|\b(?:magnet:\?|route:|direct-artifact:)|(?:^|\s)(?:/\S|[A-Z]:[\\/]|\\\\)", re.I
)


def _label(value: str) -> str:
    # A legacy/manual entry may itself have a locator in place of a title.
    return "[hidden]" if _LOCATOR.search(value) else sanitize_log_string(value)


async def records(db: AsyncSession, entries: list[BlocklistEntry]) -> list[BlockRecord]:
    publications = await issue_publications(db, [row.issue for row in entries])
    days = (
        await failure_block_days(db)
        if any(row.reason == BlocklistReason.FAILED for row in entries)
        else 0
    )
    result = []
    for row in entries:
        issue = row.issue
        series = issue.series if issue else row.series
        group = _label(row.release_group) if row.release_group else None
        deadline = (
            row.created_at + timedelta(days=days)
            if days > 0 and row.reason == BlocklistReason.FAILED
            else None
        )
        result.append(
            BlockRecord(
                id=row.id,
                block_type="direct_route" if row.route_only else "title",
                release_title=_label(row.release_title),
                reason=row.reason,
                release_group=None if row.route_only else group,
                route_host=group if row.route_only else None,
                series_id=series.id if series else None,
                series_title=series.title if series else None,
                issue_id=row.issue_id,
                issue_number_text=issue.effective_issue_number_text if issue else None,
                publication=publications.get(issue.id) if issue else None,
                download_history_id=row.download_history_id,
                created_at=row.created_at,
                updated_at=row.updated_at,
                cleanup_eligible_at=deadline,
            )
        )
    return result


def _changed() -> PullboxError:
    return PullboxError(
        "This block changed or the approval expired. Review the Blocklist again.",
        "BLOCKLIST_CHANGED",
        409,
    )


async def entry(db: AsyncSession, entry_id: int, *, applying: bool = False) -> BlocklistEntry:
    if applying and db.get_bind().dialect.name == "sqlite":
        # Reserve the SQLite writer before checking evidence; FOR UPDATE is ignored.
        await db.execute(update(BlocklistEntry).where(false()).values(reason=BlocklistEntry.reason))
    row = await BlocklistService.get_entry(db, entry_id, for_update=applying)
    if row is None:
        if applying:
            raise _changed()
        raise NotFoundError("BlocklistEntry", entry_id)
    return row


@dataclass(frozen=True)
class Removal:
    key: ApiPrincipal
    entry_id: int
    block_type: BlockType
    evidence: bytes = field(repr=False)
    created: float = field(default_factory=monotonic)


def _evidence(row: BlocklistEntry, record: BlockRecord) -> bytes:
    # Bind the public presentation and private matching evidence, retaining only a digest.
    data = (
        record.model_dump(mode="json"),
        row.release_title,
        row.release_title_normalized,
        row.release_group,
        row.download_url,
        row.error_message,
        row.indexer_id,
        row.series_id,
    )
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).digest()


async def preview(
    db: AsyncSession, entry_id: int, key: ApiPrincipal, store: ReviewStore[Removal]
) -> UnblockPreview:
    row = await entry(db, entry_id)
    (record,) = await records(db, [row])
    token = store.offer(Removal(key, row.id, record.block_type, _evidence(row, record)))
    return UnblockPreview(
        entry=record,
        confirmation=token,
        effect="remove_direct_route_block" if row.route_only else "remove_title_block",
    )


async def confirm(
    db: AsyncSession,
    entry_id: int,
    key: ApiPrincipal,
    store: ReviewStore[Removal],
    body: ConfirmUnblock,
) -> UnblockResult:
    decision = store.consume(
        body.confirmation,
        lambda item: (
            item.key == key and item.entry_id == entry_id and item.block_type == body.block_type
        ),
    )
    if decision is None:
        raise _changed()
    row = await entry(db, entry_id, applying=True)
    (record,) = await records(db, [row])
    if decision.evidence != _evidence(row, record):
        raise _changed()
    if not await BlocklistService.remove_entry(db, entry_id):
        raise _changed()
    committed_event(
        db,
        logger,
        "blocklist_unblock_confirmed",
        entry_id=entry_id,
        block_type=record.block_type,
        issue_id=record.issue_id,
        series_id=record.series_id,
    )
    await db.commit()
    return UnblockResult(entry_id=entry_id, block_type=record.block_type)
