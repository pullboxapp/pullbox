"""Job-grouped context for import follow-up work."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import func, select

from pullbox.core.exceptions import NotFoundError
from pullbox.models.import_job import ImportedSeries, ImportJob, ImportJobStatus, ImportSeriesStatus
from pullbox.services.import_history_scope import FOLLOW_UP_JOB_STATUSES, follow_up_job_filter
from pullbox.ui.import_catalog_follow_up import catalog_review_page
from pullbox.ui.import_orphaned_routes import load_import_orphaned_context
from pullbox.ui.import_results_context import load_import_results_context

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql import Select


_FOLLOW_UP_PAGE_SIZE = 25


def _follow_up_jobs_statement() -> Select[ImportJob]:
    return select(ImportJob).where(
        ImportJob.status.in_(FOLLOW_UP_JOB_STATUSES),
        ImportJob.archived_at.is_(None),
        follow_up_job_filter(),
    )


async def count_import_follow_up_jobs(session: AsyncSession) -> int:
    """Return the number of imports with actionable follow-up."""
    return int(
        (
            await session.scalar(
                select(func.count()).select_from(_follow_up_jobs_statement().subquery())
            )
        )
        or 0
    )


async def _count_dismissed_import_series(session: AsyncSession) -> int:
    return int(
        (
            await session.scalar(
                select(func.count())
                .select_from(ImportedSeries)
                .join(ImportJob, ImportedSeries.import_job_id == ImportJob.id)
                .where(
                    ImportedSeries.status == ImportSeriesStatus.SKIPPED,
                    ImportJob.status == ImportJobStatus.COMPLETED,
                )
            )
        )
        or 0
    )


async def load_import_follow_up_context(
    session: AsyncSession,
    *,
    view: str,
    requested_page: int,
    job_id: int | None,
) -> dict[str, object]:
    """Load either grouped import jobs or one job's actionable follow-up."""
    normalized_view = "dismissed" if view == "dismissed" else "all"
    follow_up_job_count = await count_import_follow_up_jobs(session)

    if normalized_view == "dismissed":
        orphaned = await load_import_orphaned_context(
            session,
            view="dismissed",
            requested_page=requested_page,
        )
        return {
            **orphaned,
            "selected_follow_up_job": None,
            "follow_up_jobs": [],
            "follow_up_job_count": follow_up_job_count,
        }

    if job_id is not None:
        job = await session.get(ImportJob, job_id)
        if job is None or job.status not in FOLLOW_UP_JOB_STATUSES or job.archived_at is not None:
            raise NotFoundError("ImportJob", job_id)
        orphaned = await load_import_orphaned_context(
            session,
            view="all",
            requested_page=requested_page,
            job_id=job_id,
        )
        results = await load_import_results_context(session, job, include_clean_library=False)
        total = results["catalog_review_total"]
        catalog_page = (
            await catalog_review_page(session, job.id, page=1, total=total)
            if isinstance(total, int) and total
            else {}
        )
        return {
            **orphaned,
            **results,
            **catalog_page,
            "selected_follow_up_job": job,
            "follow_up_jobs": [],
            "follow_up_job_count": follow_up_job_count,
        }

    total_pages = max(
        1,
        (follow_up_job_count + _FOLLOW_UP_PAGE_SIZE - 1) // _FOLLOW_UP_PAGE_SIZE,
    )
    page = min(max(1, requested_page), total_pages)
    jobs = list(
        (
            await session.scalars(
                _follow_up_jobs_statement()
                .order_by(ImportJob.created_at.desc(), ImportJob.id.desc())
                .offset((page - 1) * _FOLLOW_UP_PAGE_SIZE)
                .limit(_FOLLOW_UP_PAGE_SIZE)
            )
        ).all()
    )
    return {
        "items": [],
        "total": follow_up_job_count,
        "page": page,
        "page_size": _FOLLOW_UP_PAGE_SIZE,
        "view": "all",
        "orphaned_count": 0,
        "dismissed_count": await _count_dismissed_import_series(session),
        "total_pages": total_pages,
        "selected_follow_up_job": None,
        "follow_up_jobs": jobs,
        "follow_up_job_count": follow_up_job_count,
    }
