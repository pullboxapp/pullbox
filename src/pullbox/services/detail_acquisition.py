"""Read-only acquisition state for Series and Issue Details. Never repair status on view."""

from dataclasses import dataclass

import structlog
from sqlalchemy import ColumnElement, and_, case, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import Subquery

from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.services.issue_acquisition import (
    acquiring,
    intervention_lane_clause,
    pending_review,
    registered_file,
)


def detail_facts(*scope: ColumnElement[bool], search_log_id: int | None = None) -> Subquery:
    """Scope before aggregating so multiple copies, reviews or transfers count once."""
    raw = (
        select(
            Issue.id,
            Issue.series_id,
            Issue.status.label("saved"),
            Issue.manual_skip,
            Issue.release_date,
            registered_file().label("owned"),
            acquiring(search_log_id=search_log_id).label("active"),
            pending_review(search_log_id=search_log_id).label("pending"),
        )
        .where(*scope)
        .cte()
        .prefix_with("MATERIALIZED", dialect="sqlite")
    )
    c = raw.c
    missing = and_(~c.owned, ~c.active)
    wanted = and_(missing, ~c.manual_skip, c.saved == IssueStatus.WANTED)
    stale = and_(missing, c.saved.in_((IssueStatus.OWNED, IssueStatus.DOWNLOADING)))
    status = case(
        (c.owned, "owned"),
        (c.active, "downloading"),
        (wanted, "wanted"),
        (stale, "unknown"),
        (or_(c.manual_skip, c.saved == IssueStatus.SKIPPED), "skipped"),
        else_="unknown",
    )
    return select(
        raw,
        status.label("status"),
        wanted.label("wanted"),
        and_(wanted, ~c.pending).label("searchable"),
        or_(stale, c.pending).label("review"),
        stale.label("stale"),
    ).subquery()


def pending_lane(lane: str) -> ColumnElement[bool]:
    return (
        exists()
        .where(
            PendingMatch.issue_id == Issue.id,
            PendingMatch.status == PendingMatchStatus.PENDING,
            intervention_lane_clause(lane),
        )
        .correlate(Issue)
    )


@dataclass(frozen=True)
class DetailState:
    status: str
    active: bool
    pending: bool
    stale: bool
    match: bool
    recovery: bool

    @property
    def searchable(self) -> bool:
        return self.status == "wanted" and not self.pending

    @property
    def can_browse(self) -> bool:
        return not (self.active or self.pending or self.stale)

    @property
    def can_monitor(self) -> bool:
        # Review holds acquisition, not an explicit monitoring decision.
        return self.status != "owned" and not self.active and not self.stale

    @property
    def blocked(self) -> tuple[str, str] | None:
        if self.active:
            return (
                "already_downloading",
                "This issue already has an active download. Check Downloads.",
            )
        if self.pending:
            return (
                "pending_review",
                "This issue is awaiting review. Open Intervention before searching again.",
            )
        if self.stale:
            return (
                "needs_review",
                "Check this issue's file and download status before searching again.",
            )
        if self.status == "owned":
            return (
                "already_owned",
                "This issue already has a library file. Use Find alternative to replace it.",
            )
        if not self.searchable:
            return "not_wanted", "Mark this issue Wanted before starting an automatic search."
        return None


async def detail_state(
    session: AsyncSession, issue_id: int, *, search_log_id: int | None = None
) -> DetailState:
    facts = detail_facts(Issue.id == issue_id, search_log_id=search_log_id)
    f = facts.c
    row = (
        await session.execute(
            select(
                f.status,
                f.active,
                f.pending,
                f.stale,
                pending_lane("queue"),
                pending_lane("recovery"),
            ).join_from(Issue, facts, Issue.id == f.id)
        )
    ).one()
    return DetailState(*row)


async def set_monitoring(
    session: AsyncSession, issue: Issue, *, wanted: bool, expected: str | None = None
) -> bool:
    """Condition the write on the state the operator saw, not just the issue ID."""
    current = await detail_state(session, issue.id)
    if not current.can_monitor or (expected and current.status != expected):
        return False
    old_status = issue.status
    new_status = IssueStatus.WANTED if wanted else IssueStatus.SKIPPED
    changed = await session.scalar(
        update(Issue)
        .where(
            Issue.id == issue.id,
            Issue.status == issue.status,
            Issue.manual_skip == issue.manual_skip,
            ~registered_file(),
            ~acquiring(),
        )
        .values(status=new_status, manual_skip=not wanted)
        .returning(Issue.id)
        .execution_options(synchronize_session="fetch")
    )
    if changed is None:
        return False
    structlog.get_logger(__name__).info(
        "issue_status_changed", issue_id=issue.id, old_status=old_status, new_status=new_status
    )
    return True
