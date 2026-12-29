"""Transactional cleanup common to direct, browser and Story Arc series removal."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from sqlalchemy import delete, select, update

from pullbox.models.blocklist import BlocklistEntry
from pullbox.models.issue import Issue
from pullbox.models.issue_variant import LibraryFileVariant
from pullbox.models.library import LibraryFile, MatchConfidence
from pullbox.models.series import Series
from pullbox.services.character_lifecycle import removing_links, series_links
from pullbox.services.metadata_sync_exemption import KEY as SIZE_RECEIPT

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from sqlalchemy.ext.asyncio import AsyncSession

MATCH_RECEIPTS = (SIZE_RECEIPT, "direct_pack_output", "download_registration")


@asynccontextmanager
async def removing_series_records(db: AsyncSession, ids: list[int]) -> AsyncIterator[None]:
    """Forget the match, not the retained archive or operator's release decisions."""
    await db.flush()
    issues = select(Issue.id).where(Issue.series_id.in_(ids))
    retained = LibraryFile.issue_id.in_(issues)
    await db.execute(
        delete(LibraryFileVariant).where(
            LibraryFileVariant.library_file_id.in_(select(LibraryFile.id).where(retained))
        )
    )
    for file in await db.scalars(select(LibraryFile).where(retained)):
        file.issue_id = None
        file.match_confidence = MatchConfidence.UNMATCHED
        if isinstance(file.naming_snapshot, dict) and any(
            key in file.naming_snapshot for key in MATCH_RECEIPTS
        ):
            file.naming_snapshot = {
                key: value
                for key, value in file.naming_snapshot.items()
                if key not in MATCH_RECEIPTS
            }

    # Older migrated databases and fresh schemas differ in their FK delete actions.
    await db.execute(
        update(Series).where(Series.parent_series_id.in_(ids)).values(parent_series_id=None)
    )
    await db.execute(
        update(BlocklistEntry).where(BlocklistEntry.issue_id.in_(issues)).values(issue_id=None)
    )
    await db.execute(
        update(BlocklistEntry).where(BlocklistEntry.series_id.in_(ids)).values(series_id=None)
    )
    await db.flush()
    async with removing_links(db, series_links(ids)):
        yield
