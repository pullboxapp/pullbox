"""Import results offer manual refresh only for catalogs the worker will not retry."""

import pytest

from pullbox.models.import_job import (
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.series import IssueCatalogState, Series
from pullbox.ui.import_follow_up import count_import_follow_up_jobs
from pullbox.ui.import_results_context import load_import_results_context


@pytest.fixture
async def catalog_session(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        yield session


@pytest.mark.parametrize(
    ("state", "error", "cv_id", "expected"),
    [
        ("partial", None, None, "partial"),
        ("partial", None, 100, "partial"),
        ("hydrating", None, 100, "pending"),
        ("hydrating", "Retryable ComicVine hydration failure: HTTP 429", 100, "retry"),
        ("failed", "HTTP 429", 100, "retry"),
        ("failed", "rate limited", None, "failed"),
        ("failed", None, 100, "failed"),
        ("complete", None, 100, None),
    ],
)
async def test_catalog_receipt_agrees_with_follow_up(
    catalog_session, state, error, cv_id, expected
):
    db_session = catalog_session
    job = ImportJob(
        source_path="/imports",
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.COMPLETED,
    )
    series = Series(
        title="Catalog test",
        sort_title="Catalog test",
        comicvine_id=cv_id,
        issue_catalog_state=IssueCatalogState(state),
        issue_catalog_error=error,
    )
    db_session.add_all([job, series])
    await db_session.flush()
    for _ in range(2):
        db_session.add(
            ImportedSeries(
                import_job_id=job.id,
                raw_series_name=series.title,
                status=ImportSeriesStatus.IMPORTED,
                series_id=series.id,
            )
        )
    await db_session.flush()
    result = await load_import_results_context(db_session, job, include_clean_library=False)
    assert result["catalog_sync_pending_count"] == int(expected == "pending")
    assert result["catalog_sync_failed_count"] == int(expected == "failed")
    assert result.get("catalog_sync_partial_count", 0) == int(expected == "partial")
    assert result.get("catalog_sync_retry_count", 0) == int(expected == "retry")
    actionable = int(expected in ("failed", "partial"))
    assert result["follow_up_group_count"] == actionable
    assert await count_import_follow_up_jobs(db_session) == actionable
