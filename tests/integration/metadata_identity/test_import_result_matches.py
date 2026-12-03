"""Results count completed placements and the same outstanding groups as Follow-up."""

import pytest

from pullbox.models import Series
from pullbox.models.import_job import (
    ImportedFile,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSourceType,
)
from pullbox.models.import_job import (
    ImportedFileStatus as FileStatus,
)
from pullbox.models.import_job import (
    ImportSeriesStatus as SeriesStatus,
)
from pullbox.services.import_orphans import get_orphaned_count
from pullbox.ui.import_results_context import load_import_results_context


@pytest.mark.parametrize("native", ["metron", "gcd", "library_review", "mylar3_cv_id"])
async def test_existing_series_results_agree_with_actionable_rows(identity_probe_db, native):
    _, factory, _ = identity_probe_db
    async with factory.begin() as session:
        mylar = native == "mylar3_cv_id"
        method = native + "_id" if native in {"metron", "gcd"} else native
        owner = Series(title="Existing", sort_title="existing")
        job = ImportJob(
            source_path="/unmounted/source",
            source_type=ImportSourceType.MYLAR3 if mylar else ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.COMPLETED,
        )
        session.add_all([job, owner])
        await session.flush()
        group = ImportedSeries(
            import_job_id=job.id,
            raw_series_name="Existing",
            series_id=owner.id,
            cv_match_method=method,
            status=SeriesStatus.DUPLICATE,
        )
        session.add(group)
        await session.flush()
        files = []
        for i in range(2):
            file = ImportedFile(
                import_job_id=job.id,
                import_series_id=group.id,
                file_name=f"{i}.cbz",
                file_path=f"/unmounted/source/{i}.cbz",
                file_format="cbz",
                status=FileStatus.NO_MATCH,
                diagnostics={"conflict_type": "mylar_native_identity_conflict"} if mylar else {},
            )
            session.add(file)
            files.append(file)
        await session.flush()
        for expected in (1, 0):
            follow_up = await get_orphaned_count(session, job_id=job.id)
            assert follow_up == expected
            summary = await load_import_results_context(session, job, include_clean_library=False)
            assert summary["unmatched_queue_count"] == follow_up
            for file in files:
                file.status = FileStatus.SKIPPED
            await session.flush()


async def test_imported_provider_breakdown_ignores_other_statuses_and_jobs(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as session:
        jobs = []
        for number in range(2):
            job = ImportJob(
                source_path="/unmounted/source",
                source_type=ImportSourceType.FILESYSTEM,
                status=ImportJobStatus.COMPLETED,
            )
            session.add(job)
            await session.flush()
            group = ImportedSeries(import_job_id=job.id, raw_series_name="Test series")
            session.add(group)
            await session.flush()
            rows = (
                [
                    (FileStatus.IMPORTED, "metron_id"),
                    (FileStatus.IMPORTED, "metron_id"),
                    (FileStatus.IMPORTED, "gcd_id"),
                    (FileStatus.IMPORTED, "library_review"),
                    (FileStatus.IMPORTED, None),
                    (FileStatus.ALREADY_OWNED, "gcd_id"),
                    (FileStatus.MATCHED, "metron_id"),
                    (FileStatus.FAILED, "metron_id"),
                    (FileStatus.SKIPPED, "gcd_id"),
                ]
                if number == 0
                else [(FileStatus.IMPORTED, "gcd_id")]
            )
            for i, (status, method) in enumerate(rows):
                session.add(
                    ImportedFile(
                        import_job_id=job.id,
                        import_series_id=group.id,
                        file_name=f"{i}.cbz",
                        file_path=f"/unmounted/source/{i}.cbz",
                        file_format="cbz",
                        status=status,
                        match_method=method,
                    )
                )
            jobs.append(job)
        await session.flush()
        for job, total, expected in [
            (jobs[0], 5, {"Metron": 2, "GCD": 1}),
            (jobs[1], 1, {"GCD": 1}),
        ]:
            summary = await load_import_results_context(session, job, include_clean_library=False)
            assert summary["files_imported"] == total
            assert summary["imported_by_provider_id"] == expected
