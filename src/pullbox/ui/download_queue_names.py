"""Downloads queue display-name helpers."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from pullbox.core.library_naming import compute_target_filename
from pullbox.core.library_policy import load_library_ingest_policy
from pullbox.services.naming_context import for_copy, issue_contexts

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.download import DownloadHistory


async def build_queue_names(
    session: AsyncSession,
    downloads: Sequence[DownloadHistory],
) -> dict[int, str]:
    """Build renamed display names for queue items."""
    items = [(dl, dl.issue) for dl in downloads if dl.issue and dl.issue.series]
    if not items:
        return {}
    policy = await load_library_ingest_policy(session)
    data = await issue_contexts(
        session, [(issue, issue.series) for _, issue in items], policy.file_templates
    )
    renamed = {}
    for dl, issue in items:
        kind, context = for_copy(issue, data[issue.id], None)
        try:
            name = compute_target_filename(
                issue,
                issue.series,
                Path("queued.cbz"),
                policy,
                issue_type_override=kind,
                metadata=context,
            )
        except ValueError:
            # Keep showing the original download title for an unusable template.
            continue
        renamed[dl.id] = name.rsplit(".", 1)[0]
    return renamed
