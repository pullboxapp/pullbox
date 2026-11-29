"""Issue catalog outcomes on the import receipt and its Follow-up page."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import func, select

from pullbox.models.import_job import ImportedSeries, ImportSeriesStatus
from pullbox.models.series import IssueCatalogState, Series
from pullbox.services.import_catalog_outcomes import catalog_outcome

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement


_PAGE_SIZE = 25
MANUAL_CATALOG_OUTCOMES = ("partial", "failed")


def _imported_catalogs(job_id: int) -> ColumnElement[bool]:
    return Series.id.in_(
        select(ImportedSeries.series_id).where(
            ImportedSeries.import_job_id == job_id,
            ImportedSeries.status == ImportSeriesStatus.IMPORTED,
        )
    ) & (Series.issue_catalog_state != IssueCatalogState.COMPLETE)


async def catalog_outcome_counts(session: AsyncSession, job_id: int) -> dict[str, int]:
    outcome = catalog_outcome().label("catalog_outcome")
    rows = await session.execute(
        select(outcome, func.count()).where(_imported_catalogs(job_id)).group_by(outcome)
    )
    return {kind: count for kind, count in rows}


async def catalog_review_page(
    session: AsyncSession,
    job_id: int,
    *,
    page: int,
    total: int,
) -> dict[str, object]:
    pages = max(1, (total + _PAGE_SIZE - 1) // _PAGE_SIZE)
    page = min(max(1, page), pages)
    rows = await session.execute(
        select(Series.id, Series.title, Series.issue_catalog_state)
        .where(_imported_catalogs(job_id), catalog_outcome().in_(MANUAL_CATALOG_OUTCOMES))
        .order_by(Series.sort_title, Series.id)
        .offset((page - 1) * _PAGE_SIZE)
        .limit(_PAGE_SIZE)
    )
    return {"catalog_review_rows": rows.all(), "catalog_page": page, "catalog_pages": pages}
