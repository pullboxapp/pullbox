"""Recognize pre-registration pack reviews written before they had a distinct code."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    DirectArtifactFailureClass,
)
from pullbox.services.direct_artifact_pack import RECOVERABLE_PACK_FAILURES

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.pending_match import PendingMatch

_LEGACY_PACK_DIAGNOSTIC = (
    "Pack metadata needs review. No pack issues were imported. "
    "Check the member's ComicInfo.xml / MetronInfo.xml against its selected issue, "
    "correct the source if needed, then retry."
)


def is_legacy_pack_review(attempt: DirectAcquisitionAttempt) -> bool:
    plan = attempt.plan_snapshot or {}
    coverage = plan.get("coverage")
    numbers = coverage.get("selected_content_issue_numbers") if isinstance(coverage, dict) else None
    return (
        attempt.state is DirectAcquisitionState.INTERVENTION
        and attempt.failure_class is DirectArtifactFailureClass.POST_PROCESS
        and attempt.failure_code == "direct_metadata_review_required"
        and attempt.error_message == _LEGACY_PACK_DIAGNOSTIC
        and plan.get("paired_metadata_copy") is None
        and isinstance(numbers, list)
        and len({n.strip() for n in numbers if isinstance(n, str) and n.strip()}) > 1
    )


def requires_retained_pack(attempt: DirectAcquisitionAttempt) -> bool:
    return attempt.failure_code in RECOVERABLE_PACK_FAILURES or is_legacy_pack_review(attempt)


async def legacy_pack_review_rows(session: AsyncSession, rows: list[PendingMatch]) -> set[int]:
    """One bounded lookup on a visible recovery page, only for ambiguous old rows."""
    owners = {}
    for row in rows:
        details = row.match_details or {}
        attempt_id = details.get("direct_attempt_id")
        if (
            details.get("source_kind") == "direct"
            and details.get("failure_code") == "direct_metadata_review_required"
            and type(attempt_id) is int
            and attempt_id > 0
            and row.download_url == f"pullbox-direct://attempt/{attempt_id}"
        ):
            owners[attempt_id, row.issue_id] = row.id
    if not owners:
        return set()
    attempts = await session.scalars(
        select(DirectAcquisitionAttempt).where(
            DirectAcquisitionAttempt.id.in_([aid for aid, _ in owners])
        )
    )
    return {
        owners[a.id, a.issue_id]
        for a in attempts
        if (a.id, a.issue_id) in owners and is_legacy_pack_review(a)
    }
