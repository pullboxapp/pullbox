"""Run independent Intervention decisions for both HTTP surfaces."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

import structlog

from pullbox.schemas.intervention import BulkActionResponse, BulkActionResult
from pullbox.services.direct_acquisition_planner_service import DirectAcquisitionPlanningError
from pullbox.services.direct_artifact_quarantine import DirectArtifactValidationError
from pullbox.services.intervention_policy import (
    InterventionConflictError,
    InterventionSubmissionError,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.intervention_service import InterventionService

logger = structlog.get_logger(__name__)
BulkAction = Literal["approve", "reject"]


def _exception_result(item_id: int, action: BulkAction, error: Exception) -> BulkActionResult:
    skipped = False
    if isinstance(error, InterventionConflictError):
        skipped = True
        message = str(error)
    elif isinstance(error, InterventionSubmissionError):
        message = str(error)
    elif isinstance(error, DirectAcquisitionPlanningError):
        skipped = error.code in {"candidate_not_found", "artifact_coverage_unverified"}
        message = {
            "candidate_not_found": "Release no longer available. Find another result.",
            "artifact_coverage_unverified": (
                "Issue coverage could not be verified. Review this match individually."
            ),
            "source_quota_limited": "Provider quota reached. Try again later.",
            "source_authentication_required": "Check the provider credentials in Settings.",
        }.get(error.code, "Check the direct provider and review this match individually.")
    elif isinstance(error, DirectArtifactValidationError):
        message = "File safety checks failed. Review this match individually."
    elif action == "approve":
        message = "Approval could not be confirmed. Check Downloads before retrying."
    else:
        message = "Rejection could not be confirmed. Refresh the queue before retrying."
    return BulkActionResult(id=item_id, success=False, skipped=skipped, error=message)


async def run_bulk_intervention(
    session: AsyncSession,
    service: InterventionService,
    ids: list[int],
    *,
    action: BulkAction,
    username: str,
    reason: str | None = None,
) -> BulkActionResponse:
    """Own one transaction per decision; direct approval can itself commit before dispatch."""
    results: list[BulkActionResult] = []
    for item_id in dict.fromkeys(ids):
        try:
            if action == "approve":
                await service.approve_match(session, item_id, bulk=True)
            else:
                await service.reject_match(session, item_id, reason=reason, bulk=True)
            await session.commit()
        except Exception as exc:
            await session.rollback()
            result = _exception_result(item_id, action, exc)
            if not result.skipped:
                logger.warning(
                    "intervention_bulk_item_failed",
                    action=action,
                    pending_id=item_id,
                    error_type=type(exc).__name__,
                    failure_code=exc.code
                    if isinstance(
                        exc, (DirectAcquisitionPlanningError, DirectArtifactValidationError)
                    )
                    else None,
                )
            results.append(result)
        else:
            results.append(BulkActionResult(id=item_id, success=True))

    succeeded = sum(item.success for item in results)
    skipped = sum(item.skipped for item in results)
    logger.info(
        "intervention_bulk_completed",
        user=username,
        action=action,
        succeeded=succeeded,
        skipped=skipped,
        failed=len(results) - succeeded - skipped,
    )
    return BulkActionResponse(
        processed=len(results),
        succeeded=succeeded,
        skipped=skipped,
        failed=len(results) - succeeded,
        results=results,
    )
