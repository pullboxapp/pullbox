"""Read-only Dashboard projections of Pull List and Intervention decisions."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import and_, exists, func, or_, select

from pullbox.models.issue import Issue
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.models.series import Series
from pullbox.services.dashboard_types import LibrarySummary, ReleaseRiskSummary, ReviewLane
from pullbox.services.issue_acquisition import intervention_lane_clause
from pullbox.services.pull_list import issue_flags

if TYPE_CHECKING:
    from datetime import date

    from sqlalchemy.ext.asyncio import AsyncSession


async def acquisition_summary(
    session: AsyncSession, today: date, reference: float | None = None
) -> tuple[LibrarySummary, ReleaseRiskSummary]:
    """Use the same two-day lead as automatic searches, counting today just once."""
    flags = issue_flags(today=today)
    c = flags.c
    monitored = Series.monitored.is_(True)
    series_demand = monitored & c.searchable
    day = func.coalesce(Issue.store_date, Issue.release_date)
    week = and_(
        or_(series_demand, c.arc & ~c.review),
        day >= today,
        day < today + timedelta(days=7),
    )
    soon = week & c.due
    intervention = exists().where(
        PendingMatch.issue_id == c.id, PendingMatch.status == PendingMatchStatus.PENDING
    )
    row = (
        await session.execute(
            select(
                func.count().label("total"),
                func.count().filter(c.owned).label("owned"),
                func.count().filter(monitored).label("monitored"),
                func.count().filter(monitored & c.owned).label("monitored_owned"),
                func.count().filter(monitored & c.wanted).label("wanted"),
                func.count().filter(c.active).label("active"),
                func.count().filter(c.review & ~intervention).label("checks"),
                func.count().filter(soon).label("soon"),
                func.count().filter(week).label("week"),
                func.min(day).filter(soon).label("nearest"),
                func.min(c.id).filter(soon).label("issue_id"),
                func.count().filter(soon & Issue.store_date.is_(None)).label("estimated"),
                func.count().filter(soon & ~series_demand).label("arc_only"),
            )
            .select_from(flags)
            .join(Issue, Issue.id == c.id)
            .join(Series, Series.id == c.series_id)
        )
    ).one()
    return (
        LibrarySummary(
            total=row.total,
            owned=row.owned,
            monitored=row.monitored,
            monitored_owned=row.monitored_owned,
            wanted=row.wanted,
            active=row.active,
            checks=row.checks,
        ),
        ReleaseRiskSummary(
            next_72h_count=row.soon,
            next_7d_count=row.week,
            nearest_release_date=row.nearest,
            reference_count=reference,
            today=today,
            estimated=row.estimated,
            single_issue_id=row.issue_id if row.soon == 1 else None,
            arc_only=row.arc_only,
        ),
    )


async def intervention_summary(session: AsyncSession) -> tuple[int, tuple[ReviewLane, ...]]:
    """Count issues once overall, while keeping both destinations for overlapping work."""
    recovery = intervention_lane_clause("recovery")
    rows = await session.execute(
        select(
            recovery.label("recovery"),
            func.count(PendingMatch.issue_id.distinct()).label("issues"),
            func.min(Series.id).label("first_id"),
            func.max(Series.id).label("last_id"),
            func.min(Series.title).label("series_title"),
            func.min(PendingMatch.created_at).label("oldest"),
        )
        .select_from(PendingMatch)
        .join(Issue, Issue.id == PendingMatch.issue_id)
        .join(Series, Series.id == Issue.series_id)
        .where(PendingMatch.status == PendingMatchStatus.PENDING)
        .group_by("recovery")
        .order_by("recovery")
    )
    lanes = tuple(
        ReviewLane(
            recovery=row.recovery,
            issues=row.issues,
            oldest_at=row.oldest,
            series_id=row.first_id if row.first_id == row.last_id else None,
            series_title=row.series_title if row.first_id == row.last_id else None,
        )
        for row in rows
    )
    if len(lanes) < 2:
        return (lanes[0].issues if lanes else 0), lanes
    count = await session.scalar(
        select(func.count(PendingMatch.issue_id.distinct())).where(
            PendingMatch.status == PendingMatchStatus.PENDING
        )
    )
    return int(count or 0), lanes
