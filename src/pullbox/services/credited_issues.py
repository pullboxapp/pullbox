"""Page distinct library issues before collecting matching people and roles."""

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.issue_numbers import format_issue_number
from pullbox.models import Issue, Series
from pullbox.schemas.issue import CreditedIssue


async def issue_page(
    session: AsyncSession, matched: Select[int], limit: int, offset: int
) -> list[CreditedIssue]:
    page = (
        await session.execute(
            select(
                Issue.id,
                Issue.series_id,
                Series.title.label("series_title"),
                Series.year_start.label("series_year"),
                Issue.issue_number,
                Issue.issue_number_text,
                Issue.title,
                Issue.release_date,
                Issue.status,
                Issue.library_file.has().label("has_file"),
            )
            .join(Series, Series.id == Issue.series_id)
            .where(Issue.id.in_(matched))
            .order_by(
                Series.sort_title,
                Series.year_start.asc().nulls_last(),
                Series.id,
                Issue.issue_number,
                Issue.issue_number_text.asc().nulls_last(),
                Issue.id,
            )
            .limit(limit)
            .offset(offset)
        )
    ).all()

    return [
        CreditedIssue(
            id=row.id,
            series_id=row.series_id,
            series_title=row.series_title,
            series_year=row.series_year,
            issue_number_text=row.issue_number_text or format_issue_number(row.issue_number),
            title=row.title,
            release_date=row.release_date,
            status=row.status,
            has_file=row.has_file,
        )
        for row in page
    ]
