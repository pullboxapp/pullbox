"""A replacement import must not inherit a different file's metadata write."""

from datetime import UTC, datetime

import pytest

from pullbox.models.import_job import ImportJob
from pullbox.services.import_metadata_follow_up import outstanding_metadata_write_counts
from tests.unit.test_import_deferred_recovery import add_file, seed


@pytest.fixture
async def db_session(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        yield session


async def test_only_verified_newer_import_retires_old_metadata_failure(db_session):
    from pullbox.models.import_job import ImportedFileStatus, ImportedSeries, ImportJobStatus
    from pullbox.models.issue import IssueStatus
    from pullbox.models.metadata_identity import IssueExternalIdentity
    from pullbox.ui.import_follow_up import count_import_follow_up_jobs
    from tests.unit.test_import_deferred_recovery import register

    job, item, series, issue, root = await seed(db_session)
    issue.status = IssueStatus.OWNED
    old = await add_file(
        db_session,
        job,
        item,
        matched_issue_cv_id=issue.comicvine_id,
        created_at=datetime(2020, 1, 1, tzinfo=UTC),
        status=ImportedFileStatus.IMPORTED,
        diagnostics={"comicinfo_enrichment": {"status": "failed"}},
    )
    new_job = ImportJob(
        source_path="/new", source_type=job.source_type, status=ImportJobStatus.COMPLETED
    )
    db_session.add(new_job)
    await db_session.flush()
    new_item = ImportedSeries(
        import_job_id=new_job.id, raw_series_name="Batman", series_id=series.id
    )
    db_session.add(new_item)
    await db_session.flush()
    library = await register(db_session, old, issue, root)
    await add_file(
        db_session,
        new_job,
        new_item,
        matched_issue_id=issue.id,
        library_file_id=library.id,
        status=ImportedFileStatus.IMPORTED,
        matched_issue_cv_id=issue.comicvine_id,
    )
    assert await count_import_follow_up_jobs(db_session) == 1
    db_session.add(
        IssueExternalIdentity(
            issue_id=issue.id,
            identity_namespace="comicvine",
            external_id=str(issue.comicvine_id),
            verification_state="verified",
            evidence_kind="user_selection",
            revision=1,
        )
    )
    await db_session.flush()
    assert await count_import_follow_up_jobs(db_session) == 0
    assert await outstanding_metadata_write_counts(db_session, job.id) == {"superseded": 1}
    assert (
        old.library_file_id is None
        and old.diagnostics["comicinfo_enrichment"]["status"] == "failed"
    )
    issue.comicvine_id = 99999
    await db_session.flush()
    assert await count_import_follow_up_jobs(db_session) == 1
