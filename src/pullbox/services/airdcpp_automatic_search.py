"""Attach bounded, opted-in AirDC++ results before shared acquisition routing."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from pullbox.composition.airdcpp import (
    get_airdcpp_search_coordinator,
    get_airdcpp_supervisor_registry,
    load_airdcpp_search_clients,
)
from pullbox.services.blocklist_service import BlocklistService
from pullbox.services.search_issue_runner import review_combined_runs

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.airdcpp_search_types import DcSearchOutcome
    from pullbox.services.search_targets import IssueSearchOutcome
    from pullbox.services.search_types import ValidatorKwargs


async def filter_dc_results(
    session: AsyncSession, issue_id: int, outcome: DcSearchOutcome
) -> DcSearchOutcome:
    """Apply the same exclusions before automatic ranking and before issuing manual routes."""
    releases = [item.release for item in (*outcome.matched, *outcome.rejected)]
    kept = await BlocklistService.filter_results(session, releases, issue_id=issue_id)
    if len(kept) == len(releases):
        return outcome
    allowed = {id(release) for release in kept}
    return replace(
        outcome,
        matched=tuple(item for item in outcome.matched if id(item.release) in allowed),
        rejected=tuple(item for item in outcome.rejected if id(item.release) in allowed),
    )


async def attach_automatic_airdcpp_search(
    session: AsyncSession,
    outcome: IssueSearchOutcome,
    *,
    validator_kwargs: ValidatorKwargs | None = None,
) -> IssueSearchOutcome:
    """Evaluate opted-in exact clients once; cooldown deferrals never queue."""
    if outcome.dc_outcome is not None:
        return outcome
    registry = get_airdcpp_supervisor_registry()
    coordinator = get_airdcpp_search_coordinator()
    if registry is None or coordinator is None:
        return outcome

    clients = await load_airdcpp_search_clients(
        session,
        registry,
        automatic=True,
    )
    # Never retain the configuration read transaction across remote search.
    await session.commit()
    if not clients:
        return outcome

    dc_outcome = await coordinator.search(
        clients,
        outcome.target,
        manual=False,
        validator_kwargs=validator_kwargs,
    )
    dc_outcome = await filter_dc_results(session, outcome.target.issue_id, dc_outcome)
    details = dict(outcome.search_details)
    details.update(
        {
            "dc_results_count": len(dc_outcome.matched) + len(dc_outcome.rejected),
            "dc_raw_count": dc_outcome.raw_count,
            "dc_dropped_count": dc_outcome.dropped_count,
            "dc_elapsed_ms": dc_outcome.elapsed_ms,
            "dc_partial": dc_outcome.partial,
        }
    )
    return review_combined_runs(replace(outcome, dc_outcome=dc_outcome, search_details=details))
