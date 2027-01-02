"""Shared Pull List totals, filtering and ordering. No monitoring or watch actions."""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple
from typing import cast as typing_cast

from sqlalchemy import ColumnElement, String, asc, case, cast, desc, func, or_, select
from sqlalchemy.orm import joinedload

from pullbox.models.series import Series
from pullbox.services.pull_list import issue_counts

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

PULL_LIST_FILTERS = {"wanted", "complete", "paused", "review", "arcs"}
PULL_LIST_SORTS = {
    "title",
    "-title",
    "owned",
    "-owned",
    "wanted",
    "-wanted",
    "downloading",
    "-downloading",
    "total",
    "-total",
    "progress",
    "-progress",
    "status",
    "-status",
}


def completion(owned: int, total: int) -> int:
    return round(owned / total * 100) if total else 0


class PullSummary(NamedTuple):
    monitored_series: int
    paused_series: int
    wanted_series: int
    total_wanted: int
    downloading_series: int
    owned_issues: int
    monitored_issues: int
    review_total: int
    arc_total: int
    review_arc_total: int

    @property
    def completion_pct(self) -> int:
        return completion(self.owned_issues, self.monitored_issues)


class PullRow(NamedTuple):
    series: Series
    owned_count: int
    wanted_count: int
    downloading_count: int
    searchable_count: int
    due_count: int
    review_count: int
    arc_count: int
    total_issues: int

    @property
    def completion_pct(self) -> int:
        return completion(self.owned_count, self.total_issues)


async def load_pull_list(
    session: AsyncSession,
    *,
    filter_value: str,
    search_query: str,
    sort_value: str,
    offset: int,
    per_page: int,
    clamp_page: bool = False,
    literal_search: bool = True,
) -> tuple[PullSummary, int, list[PullRow]]:
    """Always report library-wide totals; only the rows and their count are filtered."""
    issue_counts_sq = issue_counts()
    c = issue_counts_sq.c
    counts_join = Series.__table__.outerjoin(issue_counts_sq, c.series_id == Series.id)
    monitored = Series.monitored.is_(True)
    totals = (
        await session.execute(
            select(
                func.count().filter(monitored),
                func.count().filter(Series.monitored.is_(False)),
                func.count().filter(monitored, c.wanted_count > 0),
                func.coalesce(func.sum(c.wanted_count).filter(monitored), 0),
                func.count().filter(c.downloading_count > 0),
                func.coalesce(func.sum(c.owned_count).filter(monitored), 0),
                func.coalesce(func.sum(c.total_issues).filter(monitored), 0),
                func.coalesce(func.sum(c.review_count), 0),
                func.coalesce(func.sum(c.arc_count), 0),
                func.coalesce(func.sum(c.review_arc_count), 0),
            ).select_from(counts_join)
        )
    ).one()

    # Pending work and monitored arcs remain visible even if the series is paused.
    filters: list[ColumnElement[bool]] = []
    if filter_value == "review":
        filters.append(c.review_count > 0)
    elif filter_value == "arcs":
        filters.append(c.arc_count > 0)
    else:
        filters.append(Series.monitored.is_(filter_value != "paused"))
    if search_query:
        term = search_query
        escape = None
        if literal_search:
            escape = "/"
            term = term.replace("/", "//").replace("%", "/%").replace("_", "/_")
        search_term = f"%{term}%"
        filters.append(
            or_(
                Series.title.ilike(search_term, escape=escape),
                Series.sort_title.ilike(search_term, escape=escape),
                cast(Series.year_start, String).ilike(search_term, escape=escape),
            )
        )
    if filter_value == "wanted":
        filters.append(func.coalesce(c.wanted_count, 0) > 0)
    elif filter_value == "complete":
        filters.extend(
            [
                func.coalesce(c.total_issues, 0) > 0,
                func.coalesce(c.owned_count, 0) >= func.coalesce(c.total_issues, 0),
            ]
        )

    total = (
        await session.execute(
            select(func.count(Series.id)).select_from(counts_join).where(*filters)
        )
    ).scalar_one()
    if clamp_page:
        offset = min(offset, max(0, (total - 1) // per_page) * per_page)
    progress_sort = case(
        (
            func.coalesce(c.total_issues, 0) > 0,
            (func.coalesce(c.owned_count, 0) * 1.0) / func.coalesce(c.total_issues, 1),
        ),
        else_=0.0,
    )
    status_sort = case((Series.monitored.is_(True), 0), else_=1)
    sort_map = {
        "title": typing_cast("ColumnElement[object]", Series.sort_title),
        "owned": typing_cast(
            "ColumnElement[object]",
            func.coalesce(c.owned_count, 0),
        ),
        "wanted": typing_cast(
            "ColumnElement[object]",
            func.coalesce(c.wanted_count, 0),
        ),
        "downloading": typing_cast(
            "ColumnElement[object]",
            func.coalesce(c.downloading_count, 0),
        ),
        "total": typing_cast(
            "ColumnElement[object]",
            func.coalesce(c.total_issues, 0),
        ),
        "progress": typing_cast("ColumnElement[object]", progress_sort),
        "status": typing_cast("ColumnElement[object]", status_sort),
    }
    sort_field = sort_value.lstrip("-")
    primary_sort = sort_map.get(sort_field, typing_cast("ColumnElement[object]", Series.sort_title))
    order_clause = desc(primary_sort) if sort_value.startswith("-") else asc(primary_sort)

    result = await session.execute(
        select(
            Series,
            func.coalesce(c.owned_count, 0).label("owned_count"),
            func.coalesce(c.wanted_count, 0).label("wanted_count"),
            func.coalesce(c.downloading_count, 0).label("downloading_count"),
            func.coalesce(c.searchable_count, 0).label("searchable_count"),
            func.coalesce(c.due_count, 0).label("due_count"),
            func.coalesce(c.review_count, 0).label("review_count"),
            func.coalesce(c.arc_count, 0).label("arc_count"),
            func.coalesce(c.total_issues, 0).label("total_issues"),
        )
        .options(joinedload(Series.publisher))
        .outerjoin(issue_counts_sq, c.series_id == Series.id)
        .where(*filters)
        .order_by(order_clause, Series.sort_title.asc(), Series.id.asc())
        .limit(per_page)
        .offset(offset)
    )

    # PostgreSQL returns Decimal for sums of bigint counts; the UI expects integer totals.
    summary = PullSummary._make(map(int, totals))
    return summary, total, [PullRow(*row) for row in result]
