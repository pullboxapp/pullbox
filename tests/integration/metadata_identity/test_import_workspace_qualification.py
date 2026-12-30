"""Qualify Import Collection, Follow-up and History across session boundaries."""

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select

from pullbox.api.v1.import_job_control_actions import (
    archive_history_response,
    clear_import_history_response,
    preview_history_cleanup,
    verified_history_selection,
)
from pullbox.core.events import EventBus
from pullbox.core.exceptions import ValidationError
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportJobLog,
    ImportJobStatus,
    ImportSourceType,
)
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile
from pullbox.models.series import Series
from pullbox.schemas.import_job_archive import (
    ArchiveHistoryRequest,
    ClearHistoryRequest,
    HistorySelection,
)
from pullbox.services.import_job_actions import build_series_created_action_payload
from pullbox.services.import_job_archive import set_import_job_archived
from pullbox.services.import_rollback_preview import preview_import_rollback
from pullbox.services.import_service import ImportService
from pullbox.services.series_service import SeriesService
from pullbox.ui.import_follow_up import count_import_follow_up_jobs
from pullbox.ui.import_history import _load_import_history_context
from tests.integration.metadata_identity.test_import_edition_qualification import _import
from tests.integration.metadata_identity.test_import_history_scope import add_file, finished
from tests.integration.test_metron_folder_import import _archive, _service, _setup


@pytest.fixture(autouse=True)
def isolated_previews(monkeypatch):
    monkeypatch.setattr(
        "pullbox.services.import_history_scope.get_application_secret",
        lambda: "isolated-import-history-qualification",
    )


async def test_archived_folder_import_preserves_ownership_and_rollback(identity_probe_db, tmp_path):
    engine, factory, _ = identity_probe_db
    source = tmp_path / "source" / "Harbor Lights (2024) #1.cbz"
    original = _archive(source, number="1")
    service = _service()
    async with factory() as session:
        root, _, issue = await _setup(session, tmp_path, number="1")
        issue.status = IssueStatus.WANTED
        await session.commit()
        job_id, saved = await _import(session, service, root, source.parent, issue)
        target = Path(saved.file_path)
        managed = target.read_bytes()
        assert (await preview_import_rollback(session, job_id)).managed == 1
        actions = set(await session.scalars(select(ImportJobAction.id)))
        assert actions
        await set_import_job_archived(session, job_id, archived=True)
        await session.commit()

    await engine.dispose()
    async with factory.begin() as session:
        assert not (await _load_import_history_context(session))["jobs"]
        archived = await _load_import_history_context(session, show_archived=True)
        assert [job.id for job in archived["jobs"]] == [job_id]
        assert not archived["job_control_states"][job_id]["can_rollback"]
        assert not (await preview_import_rollback(session, job_id)).can_rollback
        assert (await session.get(LibraryFile, saved.id)).issue_id == issue.id
        assert (await session.get(Issue, issue.id)).status == IssueStatus.OWNED
        assert target.read_bytes() == managed
        await set_import_job_archived(session, job_id, archived=False)

    async with factory() as session:
        current = await _load_import_history_context(session, search_query=source.name)
        assert current["job_control_states"][job_id]["can_rollback"]
        assert (await preview_import_rollback(session, job_id)).can_rollback
        assert await service.rollback_import(session, job_id)
        await session.commit()

    async with factory() as session:
        assert (await session.get(ImportJob, job_id)).status == ImportJobStatus.ROLLED_BACK
        assert (await session.get(Issue, issue.id)).status == IssueStatus.WANTED
        assert await session.get(LibraryFile, saved.id) is None
        assert set(await session.scalars(select(ImportJobAction.id))) == actions
        assert not target.exists()
        assert source.read_bytes() == original
    service._metadata_service._provider.search_series.assert_not_awaited()


@pytest.mark.parametrize("outcome", ["success", "changed", "flush_failure"])
async def test_created_series_rollback_isolated_from_ordinary_deletion(
    identity_probe_db, tmp_path, monkeypatch, outcome
):
    engine, factory, _ = identity_probe_db
    metadata, events = AsyncMock(), EventBus()
    service = ImportService(SeriesService(metadata, events), metadata, events)
    purge = AsyncMock()
    monkeypatch.setattr("pullbox.services.series_service.purge_series_cover_cache", purge)
    async with factory() as session:
        _, series, issue = await _setup(session, tmp_path)
        job, item = await finished(session, series.title, import_started_at=datetime.now(UTC))
        item.series_id = series.id
        action = ImportJobAction(
            import_job_id=job.id,
            sequence_no=1,
            action_type="series_created",
            phase="import",
            payload=await build_series_created_action_payload(
                session, series_id=series.id, import_series_id=item.id
            ),
        )
        session.add(action)
        if outcome == "changed":
            series.monitored = not series.monitored
        await session.commit()

    async with factory() as session:
        with pytest.raises(ValidationError, match="separate library transaction"):
            async with session.begin_nested():
                await SeriesService.delete(session, series.id)

        if outcome == "flush_failure":

            @event.listens_for(session.sync_session, "after_flush")
            def fail_after_delete(db, context):
                if any(isinstance(row, Series) for row in db.deleted):
                    raise RuntimeError("simulated series delete failure")

        assert await service.rollback_import(session, job.id)
        await session.commit()

    await engine.dispose()
    async with factory() as session:
        receipt = await session.get(ImportJob, job.id)
        journal = await session.get(ImportJobAction, action.id)
        if outcome == "success":
            assert receipt.status == ImportJobStatus.ROLLED_BACK, journal.error_message
            assert journal.status == ImportJobActionStatus.ROLLED_BACK
            assert await session.get(Series, series.id) is None
            assert await session.get(Issue, issue.id) is None
        else:
            assert receipt.status == ImportJobStatus.FAILED
            assert receipt.progress_snapshot["phase"] == "rollback_incomplete"
            assert journal.status == ImportJobActionStatus.ROLLBACK_FAILED
            expected = (
                "changed after import"
                if outcome == "changed"
                else "simulated series delete failure"
            )
            assert expected in journal.error_message
            assert (await session.get(Series, series.id)).monitored == series.monitored
            assert (await session.get(Issue, issue.id)).series_id == series.id
    purge.assert_not_awaited()


async def test_changed_follow_up_rejects_cleanup_until_repreviewed(identity_probe_db):
    engine, factory, _ = identity_probe_db
    selection = HistorySelection(search="Star/Rise")
    async with factory.begin() as session:
        job, item = await finished(session)
        await add_file(session, item, "matched.cbz")
        row = await session.scalar(select(ImportedFile))
        empty = ImportJob(
            source_type=ImportSourceType.MYLAR3,
            source_path="/Star/Rise/legacy",
            status=ImportJobStatus.CANCELLED,
        )
        other, _ = await finished(session, "Different series")
        session.add(empty)
        await session.flush()
        session.add(ImportJobLog(import_job_id=job.id, level="INFO", event="import_finished"))
        preview = await preview_history_cleanup(session, 7, selection)
        assert (preview["total"], preview["archive_count"], preview["clear_count"]) == (2, 2, 1)
        request = ClearHistoryRequest(
            search=selection.search, preview_token=preview["preview_token"], confirmation="CLEAR"
        )

    async with factory.begin() as session:
        for actor, body in [(8, request), (7, request.model_copy(update={"search": "legacy"}))]:
            with pytest.raises(HTTPException) as exc:
                await verified_history_selection(session, actor, body)
            assert exc.value.status_code == 409
        (await session.get(ImportedFile, row.id)).status = ImportedFileStatus.CONFLICT

    await engine.dispose()
    async with factory.begin() as session:
        with pytest.raises(HTTPException) as exc:
            await verified_history_selection(session, 7, request)
        assert exc.value.status_code == 409
        assert await count_import_follow_up_jobs(session) == 1
        new = await preview_history_cleanup(session, 7, selection)
        request = request.model_copy(update={"preview_token": new["preview_token"]})
        scope = await verified_history_selection(session, 7, request)
        assert scope.archive_ids == scope.clear_ids == (empty.id,)
        assert await clear_import_history_response(session, job_ids=scope.clear_ids) == {
            "deleted": 1
        }

    async with factory() as session:
        assert set(await session.scalars(select(ImportJob.id))) == {job.id, other.id}
        assert await session.scalar(select(ImportJobLog.import_job_id)) == job.id
        follow_up = await _load_import_history_context(session, status="follow_up")
        assert [j.id for j in follow_up["jobs"]] == [job.id]
        assert await session.get(ImportedFile, row.id) is not None


async def test_filtered_archive_is_atomic_across_batches(identity_probe_db):
    engine, factory, _ = identity_probe_db
    async with factory.begin() as session:
        jobs = [
            ImportJob(
                source_type=ImportSourceType.FILESYSTEM,
                source_path=f"/selected/{i}",
                status=ImportJobStatus.CANCELLED,
            )
            for i in range(501)
        ]
        session.add_all(jobs)
        other, _ = await finished(session)
        preview = await preview_history_cleanup(session, 1, HistorySelection(search="selected"))
        body = ArchiveHistoryRequest(search="selected", preview_token=preview["preview_token"])
        expected = {job.id for job in jobs}

    async with factory() as session:
        scope = await verified_history_selection(session, 1, body)
        assert set(scope.archive_ids) == expected
        # Simulate loss of eligibility in the second batch after verification.
        (await session.get(ImportJob, scope.archive_ids[-1])).status = ImportJobStatus.REVIEW
        await session.flush()
        with pytest.raises(HTTPException) as exc:
            await archive_history_response(session, scope)
        assert exc.value.status_code == 409
        await session.rollback()

    await engine.dispose()
    archived = select(ImportJob.id).where(ImportJob.archived_at.is_not(None))
    async with factory.begin() as session:
        assert await session.scalar(archived) is None
        scope = await verified_history_selection(session, 1, body)
        assert await archive_history_response(session, scope) == {"archived": 501}

    async with factory() as session:
        assert set(await session.scalars(archived)) == expected
        assert (await session.get(ImportJob, other.id)).archived_at is None
        with pytest.raises(HTTPException) as exc:
            await verified_history_selection(session, 1, body)
        assert exc.value.status_code == 409
