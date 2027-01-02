"""Read-only bulk monitoring estimates and exact, short-lived confirmations."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from itertools import batched
from typing import TYPE_CHECKING

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select, update

from pullbox.core.config_resolver import get_application_secret
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.series import Series
from pullbox.schemas.series import SeriesMonitorPreview
from pullbox.services.issue_acquisition import available_for_monitoring, pending_review
from pullbox.services.search_targets import automatic_search_release_filter, monitored_arc_member

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.series import SeriesMonitorSelection


BATCH_SIZE = 450


class MonitoringChangedError(Exception):
    """The selection or its acquisition impact is no longer the one reviewed."""


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="series-monitoring-v1")


def _source_status(enabled: bool) -> IssueStatus:
    return IssueStatus.SKIPPED if enabled else IssueStatus.WANTED


async def transition_issues(
    session: AsyncSession, series_ids: list[int], *, enabled: bool
) -> list[tuple[int, int]]:
    """Keep manual skips, registered files and in-flight acquisitions out of both directions."""
    changed = await session.execute(
        update(Issue)
        .where(
            Issue.series_id.in_(series_ids),
            Issue.status == _source_status(enabled),
            available_for_monitoring(),
        )
        .values(status=IssueStatus.WANTED if enabled else IssueStatus.SKIPPED)
        .returning(Issue.id, Issue.series_id)
    )
    return [(iid, sid) for iid, sid in changed]


@dataclass(frozen=True)
class MonitoringPlan:
    preview: SeriesMonitorPreview
    series_changes: set[int]
    transitions: set[tuple[int, int]]


async def monitoring_plan(
    session: AsyncSession,
    selection: SeriesMonitorSelection,
    actor: int,
    *,
    confirm: str | None = None,
    signer: URLSafeTimedSerializer | None = None,
) -> MonitoringPlan:
    """Re-read the same rows on Apply; counts alone cannot identify replacements."""
    signer = signer or _signer()
    if confirm is not None:
        try:
            expected = signer.loads(confirm, max_age=900)
        except BadSignature as exc:
            raise MonitoringChangedError from exc

    enabled = selection.monitored
    source = _source_status(enabled)
    digest = hashlib.sha256()
    transitions: set[tuple[int, int]] = set()
    titles: list[str] = []
    series_changes: set[int] = set()
    reactivated = eligible = future = reviews = arcs = 0
    released = automatic_search_release_filter()
    for ids in batched(sorted(set(selection.series_ids)), BATCH_SIZE):
        series_query = (
            select(Series.id, Series.title, Series.year_start, Series.monitored, Series.created_at)
            .where(Series.id.in_(ids))
            .order_by(Series.id)
        )
        if confirm is not None:
            series_query = series_query.with_for_update()
        rows = (await session.execute(series_query)).all()
        if len(rows) != len(ids):
            raise MonitoringChangedError
        changing = []
        for row in rows:
            digest.update(json.dumps(tuple(row), default=str).encode())
            if row.monitored != enabled:
                changing.append(row.id)
            if len(titles) < 5:
                titles.append(f"{row.title} ({row.year_start})" if row.year_start else row.title)
        series_changes.update(changing)

        affected = Issue.status == source
        # A paused series may already have Wanted issues. Enabling it also
        # restores their eligibility, even when no status update is needed.
        if enabled and changing:
            affected = affected | (
                (Issue.status == IssueStatus.WANTED) & Issue.series_id.in_(changing)
            )
        issue_query = (
            select(
                Issue.id,
                Issue.series_id,
                Issue.issue_number,
                Issue.status,
                Issue.created_at,
                pending_review().label("held"),
                released.label("released"),
                monitored_arc_member().label("arc"),
            )
            .where(Issue.series_id.in_(ids), affected, available_for_monitoring())
            .order_by(Issue.id)
        )
        if confirm is not None:
            issue_query = issue_query.with_for_update()
        for issue in await session.execute(issue_query):
            digest.update(json.dumps(tuple(issue), default=str).encode())
            if issue.status == source:
                transitions.add((issue.id, issue.series_id))
            else:
                reactivated += 1
            if issue.arc:
                arcs += 1
            if issue.held:
                reviews += 1
            elif not issue.released:
                future += 1
            else:
                eligible += 1

    key = [actor, enabled, digest.hexdigest()]
    if confirm is not None and key != expected:
        raise MonitoringChangedError
    return MonitoringPlan(
        SeriesMonitorPreview(
            token=signer.dumps(key),
            series_changes=len(series_changes),
            issue_changes=len(transitions),
            reactivated=reactivated,
            eligible_now=eligible,
            waiting_release=future,
            waiting_review=reviews,
            arc_monitored=arcs,
            titles=titles,
        ),
        series_changes,
        transitions,
    )
