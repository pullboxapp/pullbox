"""Transaction and correlation guarantees on disposable library copies."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from pullbox.models import UtilityJob, UtilityJobLog
from pullbox.services.import_event_logging import log_import_event
from pullbox.utilities import logging_config
from pullbox.utilities.job_queue import JobQueueManager
from tests.integration.metadata_identity.test_library_disposal import _delete
from tests.integration.metadata_identity.test_library_disposal import library as library
from tests.unit.test_import_event_logging import _create_job_row
from tests.utilities.test_job_queue import StubExecutor


@pytest.mark.parametrize(
    "via,expected",
    [("issue", {"issue_file_deleted"}), ("bulk", {"series_deleted", "bulk_delete_series"})],
)
async def test_deletion_reports_only_confirmed_database_outcomes(library, via, expected):
    factory, _, _, _, _, path, _ = library
    with (
        structlog.testing.capture_logs() as logs,
        structlog.contextvars.bound_contextvars(request_id="request-17"),
    ):
        async with factory() as db:
            await _delete(db, library, via)
            assert not expected.intersection(line["event"] for line in logs)
            await db.rollback()
        assert path.read_bytes() == b"saved"
        assert not expected.intersection(line["event"] for line in logs)
        assert any(line.get("database_result") == "rolled_back" for line in logs)
        async with factory.begin() as db:
            await _delete(db, library, via)
        successes = [line for line in logs if line["event"] in expected]
        assert len(successes) == len(expected)
        assert {line["event"] for line in successes} == expected
        for line in successes:
            assert line["database_result"] == "committed"
            assert line["correlation_id"] == "request-17"


async def test_mirrors_follow_savepoints_and_survive_session_reuse(identity_probe_db, monkeypatch):
    _, factory, _ = identity_probe_db
    emitted = []
    monkeypatch.setattr(logging_config, "emit_utility_log_entry", lambda **kw: emitted.append(kw))
    async with factory() as db:
        db.add(UtilityJob(id="queued", job_type="file_metadata", display_name="sync"))
        await db.commit()

        def record(message):
            logging_config.persist_runtime_utility_log(
                db,
                configured_level="INFO",
                job_id="queued",
                level="INFO",
                message=message,
                extra={"issue_id": 11},
            )

        record("keep")
        await db.flush()
        async with db.begin_nested():
            record("promote")
        nested = await db.begin_nested()
        record("discard")
        await nested.rollback()
        assert emitted == []
        await db.commit()
        assert [e["message"] for e in emitted] == ["keep", "promote"]
        # SQLite's legacy driver only opens the outer transaction on DML.
        record("outer rollback")
        await db.flush()
        async with db.begin_nested():
            record("never release")
        await db.rollback()
        record("commit failed")
        db.add(UtilityJob(id="queued", job_type="file_metadata", display_name="duplicate"))
        with pytest.raises(IntegrityError):
            await db.commit()
        await db.rollback()
        record("next")
        await db.commit()
        assert [e["message"] for e in emitted] == ["keep", "promote", "next"]
        rows = (await db.scalars(select(UtilityJobLog).order_by(UtilityJobLog.id))).all()
        assert [row.message for row in rows] == [e["message"] for e in emitted]
        assert all(json.loads(row.extra)["operation_id"] == "queued" for row in rows)


async def test_logging_sink_failure_cannot_undo_commit(identity_probe_db, monkeypatch):
    _, factory, _ = identity_probe_db

    def fail(**kwargs):
        raise OSError("unavailable")

    monkeypatch.setattr(logging_config, "emit_utility_log_entry", fail)
    async with factory.begin() as db:
        db.add(UtilityJob(id="sink", job_type="file_metadata", display_name="sync"))
        await db.flush()
        logging_config.persist_runtime_utility_log(
            db, configured_level="INFO", job_id="sink", level="INFO", message="stored"
        )
    async with factory() as db:
        assert await db.scalar(select(UtilityJobLog.message)) == "stored"


async def test_import_mirror_drops_rollback_and_snapshots_context(identity_probe_db):
    _, factory, _ = identity_probe_db
    root, detail = MagicMock(), MagicMock()
    async with factory() as db:
        job = await _create_job_row(db)
        jid = job.id
        await db.commit()

        def record():
            return log_import_event(
                db,
                jid,
                "INFO",
                "import_completed",
                message="done",
                detail_logger=detail,
                root_logger=root,
            )

        record()
        await db.rollback()
        root.bind.assert_not_called()
        with structlog.contextvars.bound_contextvars(request_id="import-7"):
            entry = record()
            await db.flush()
        detail.bind.assert_not_called()
        await db.commit()
        assert root.bind.call_args.kwargs["correlation_id"] == "import-7"
        assert entry.data["operation_id"] == f"import-{jid}"
        assert detail.bind.call_args.kwargs["database_result"] == "committed"


async def test_interrupted_cancellation_is_not_a_completed_cancellation(identity_probe_db):
    _, factory, _ = identity_probe_db
    manager = JobQueueManager(session_factory=factory)
    with structlog.contextvars.bound_contextvars(request_id="origin"):
        async with factory.begin() as db:
            job = await manager.create_job(db, "file_convert", "Copy", {})
            job.state = "RUNNING"
            jid = job.id
    with structlog.testing.capture_logs() as logs:
        async with factory.begin() as db:
            await manager.cancel_job(db, jid)
        assert not any(line["event"] == "job_cancelled" for line in logs)
        assert any(line.get("outcome") == "cancelling" for line in logs)
        with structlog.contextvars.bound_contextvars(request_id="unrelated"):
            async with factory.begin() as db:
                assert await manager.recover_interrupted_jobs(db) == 1
        result = next(line for line in logs if line["event"] == "job_recovered")
        assert result["correlation_id"] == "origin"
        assert result["operation_id"] == jid
        assert result["outcome"] == "cancelled"
        async with factory() as db:
            assert (await db.get(UtilityJob, jid)).state == "CANCELLED"
            rows = (await db.scalars(select(UtilityJobLog).filter_by(job_id=jid))).all()
            assert {json.loads(item.extra)["correlation_id"] for item in rows} == {"origin"}


async def test_two_jobs_resume_under_original_request_not_dispatcher(identity_probe_db):
    _, factory, _ = identity_probe_db
    ids = {}
    async with factory.begin() as db:
        for request in ("first", "second"):
            with structlog.contextvars.bound_contextvars(request_id=request):
                job = await JobQueueManager.create_job(db, "file_convert", "Copy", {"count": 1})
                ids[job.id] = request
    manager = JobQueueManager(session_factory=factory)
    manager.register_executor("file_convert", StubExecutor)
    with structlog.contextvars.bound_contextvars(request_id="unrelated"):
        await manager.dispatch_next()
        assert structlog.contextvars.get_contextvars()["request_id"] == "unrelated"
        assert not structlog.contextvars.get_contextvars().get("job_id")
    async with factory() as db:
        for job_id, request in ids.items():
            job = await db.get(UtilityJob, job_id)
            assert job.state == "COMPLETED"
            assert json.loads(job.config) == {"count": 1}
            logs = (await db.scalars(select(UtilityJobLog).filter_by(job_id=job_id))).all()
            details = [json.loads(row.extra) for row in logs]
            assert details and {r["correlation_id"] for r in details} == {request}
            assert {r["operation_id"] for r in details} == {job_id}
            assert all(r.get("request_id") != "unrelated" for r in details)
            assert any(r.get("outcome") == "completed" for r in details)


async def test_refresh_to_files_preserves_origin_across_workers(library, monkeypatch):
    from unittest.mock import AsyncMock

    from pullbox.models.config import SystemConfig
    from pullbox.schemas.issue_metadata_links import IssueRefreshRead
    from pullbox.services import series_provider_sync as sync

    factory, _, series, issue, _, path, _ = library
    artwork = AsyncMock()
    artwork.queue_added.return_value = 0
    monkeypatch.setattr(
        sync,
        "refresh_issue_from_sources",
        AsyncMock(return_value=IssueRefreshRead(issue_id=issue.id, outcomes=[])),
    )
    with structlog.contextvars.bound_contextvars(request_id="origin"):
        async with factory.begin() as db:
            db.add(SystemConfig(key="metadata_sync_comics", value="true"))
            await db.flush()
            run = await sync.enqueue(
                db, series.id, "local", linked=False, before=await sync.before_sync(db, series.id)
            )
    manager = JobQueueManager(session_factory=factory)
    manager.register_executor("file_metadata", StubExecutor)
    with structlog.contextvars.bound_contextvars(request_id="dispatcher"):
        for _ in range(3):
            await sync.SeriesSyncQueue(factory, manager, artwork, None).step(series.id)
        assert structlog.contextvars.get_contextvars()["request_id"] == "dispatcher"
    async with factory() as db:
        result = await sync.status(db, series.id)
        assert result.phase == "finished" and result.files_queued
        child = await db.scalar(select(UtilityJob).where(UtilityJob.id != run.run_id))
        logs = (await db.scalars(select(UtilityJobLog))).all()
        assert {row.job_id for row in logs} == {child.id, run.run_id}
        for row in logs:
            fields = json.loads(row.extra)
            assert fields["correlation_id"] == "origin"
            assert fields["operation_id"] == row.job_id
            if row.job_id == child.id:
                assert fields["parent_operation_id"] == run.run_id
    assert path.read_bytes() == b"saved"
