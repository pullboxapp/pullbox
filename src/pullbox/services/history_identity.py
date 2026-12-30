"""Search-time identity snapshots and current download publication facts."""

from __future__ import annotations

from itertools import batched
from typing import TYPE_CHECKING

from pullbox.services.publication_classification import PublicationTarget, classifications

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.download import DownloadHistory
    from pullbox.schemas.publication import PublicationRead
    from pullbox.services.search_targets import IssueSearchTarget


def search_identity(target: IssueSearchTarget) -> dict[str, object]:
    """Keep the designation at search time even after a rename or metadata correction."""
    return {
        "issue_number_text": target.effective_issue_number_text,
        "publication": target.publication.model_dump(mode="json", exclude_defaults=True),
    }


async def download_publications(
    session: AsyncSession, downloads: Sequence[DownloadHistory]
) -> dict[int, PublicationRead]:
    targets = {}
    for row in downloads:
        issue = row.issue
        if issue and issue.series:
            series = issue.series
            targets[issue.id] = PublicationTarget(
                series.id, series.series_type, series.binding, issue.id, issue.issue_type
            )
    result: dict[int, PublicationRead] = {}
    for batch in batched(targets, 450):
        facts = await classifications(session, [targets[i] for i in batch], editor=True)
        result.update(zip(batch, facts, strict=True))
    return result
