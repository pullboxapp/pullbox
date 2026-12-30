"""Import History uses recorded outcomes and never broadens a reviewed selection."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportFileHandlingMode,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.ui.import_history import _load_import_history_context
from pullbox.ui.import_results_context import load_import_results_context


@pytest.fixture
async def session(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        yield session


async def finished(session, title="Star/Rise", **kw):
    job = ImportJob(
        source_type=ImportSourceType.FILESYSTEM,
        source_path="/incoming",
        status=ImportJobStatus.COMPLETED,
        **kw,
    )
    session.add(job)
    await session.flush()
    item = ImportedSeries(
        import_job_id=job.id,
        raw_series_name=title,
        cv_title="The Sky",
        status=ImportSeriesStatus.IMPORTED,
    )
    session.add(item)
    await session.flush()
    return job, item


async def add_file(session, item, name, status=ImportedFileStatus.IMPORTED):
    session.add(
        ImportedFile(
            import_job_id=item.import_job_id,
            import_series_id=item.id,
            file_name=name,
            file_path=f"/incoming/{name}",
            file_format="cbz",
            file_size=500,
            status=status,
        )
    )
    await session.flush()


async def test_history_search_literal_job_series_file_and_mode(session):
    job, item = await finished(session, file_handling_mode=ImportFileHandlingMode.IN_PLACE)
    other, other_item = await finished(session, "Other")
    other_item.cv_title = "Elsewhere"
    await add_file(session, item, "100%_Day.cbz")
    await add_file(session, item, "100%_Day 2.cbz")
    await add_file(session, other_item, "100XYDay.cbz")
    for query in ("100%_day", "Star/Rise", "THE SKY", f"#{job.id}", f"Import #{job.id}"):
        result = await _load_import_history_context(session, search_query=query)
        assert result["jobs"] == [job]
        assert result["total_jobs"] == 1
    result = await _load_import_history_context(
        session, status="completed", handling="managed_copy"
    )
    assert result["jobs"] == [other]


async def test_history_order_and_receipt_use_actual_rows_including_zero(session):
    job, item = await finished(session, series_no_match=88, total_files_failed=77)
    await add_file(session, item, "recovered.cbz")
    other, remaining = await finished(session)
    remaining.status = ImportSeriesStatus.NO_MATCH
    await add_file(session, remaining, "outstanding.cbz", ImportedFileStatus.FAILED)
    for i in range(25):
        await finished(session, str(i))
    await session.commit()
    series = await _load_import_history_context(session, sort="-series_no_match")
    assert series["jobs"][0] == other
    files = await _load_import_history_context(session, sort="-series_failed", counts="files")
    assert files["jobs"][0] == other
    scope = await _load_import_history_context(session, status="follow_up")
    assert scope["jobs"] == [other]
    receipt = await load_import_results_context(session, job)
    assert receipt["files_failed"] == receipt["no_match_count"] == 0
    assert receipt["files_imported"] == receipt["files_total"] == 1
    assert receipt["follow_up_group_count"] == 0
    assert job.total_files_failed == 77


async def test_history_cleanup_excludes_recovery_and_preserves_rollback(session):
    from pullbox.models.series import IssueCatalogState, Series
    from pullbox.services.import_history_scope import history_cleanup_scope

    eligible, _ = await finished(session)
    blocked, item = await finished(session)
    await add_file(session, item, "unknown.cbz", ImportedFileStatus.CONFLICT)
    await finished(session, archived_at=datetime.now(UTC))
    pending, item = await finished(session)
    await add_file(session, item, "pending.cbz")
    row = await session.scalar(select(ImportedFile).where(ImportedFile.import_job_id == pending.id))
    row.diagnostics = {"comicinfo_enrichment": {"status": "pending"}}
    journal, _ = await finished(session)
    catalog = Series(
        title="Updating", sort_title="updating", issue_catalog_state=IssueCatalogState.HYDRATING
    )
    session.add(catalog)
    _, updating = await finished(session)
    updating.series_id = catalog.id
    rolled, old_item = await finished(session)
    old_item.status = ImportSeriesStatus.SKIPPED
    rolled.status = ImportJobStatus.ROLLED_BACK
    broken, _ = await finished(session)
    for job, state in [
        (journal, ImportJobActionStatus.COMPLETED),
        (rolled, ImportJobActionStatus.ROLLED_BACK),
        (broken, ImportJobActionStatus.ROLLBACK_FAILED),
    ]:
        session.add(
            ImportJobAction(
                import_job_id=job.id,
                sequence_no=1,
                action_type="library_file_registered",
                phase="import",
                status=state,
                payload={},
            )
        )
    await session.commit()
    scope = await history_cleanup_scope(session, lock=True)
    assert scope.archive_ids == (eligible.id, journal.id, rolled.id)
    assert not scope.clear_ids
    assert scope.total == 7
    assert blocked.id not in scope.archive_ids
