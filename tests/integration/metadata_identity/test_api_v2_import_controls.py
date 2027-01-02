"""Exercise reviewed Import controls on real staged files with dispatch intercepted."""

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from itsdangerous import TimestampSigner
from sqlalchemy import select

from pullbox.core.exceptions import JobPausedError
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.import_job import (
    ImportedFile,
    ImportedSeries,
    ImportJob,
    ImportJobAction,
    ImportJobLog,
    ImportJobStatus,
    ImportSeriesStatus,
)
from pullbox.models.issue import IssueStatus
from pullbox.models.operation_progress import OperationProgress, OperationProgressType
from pullbox.models.user import APIKey
from tests.integration.metadata_identity.test_api_v2_import_execution import (
    approve,
    stage,
)
from tests.integration.metadata_identity.test_api_v2_import_execution import (
    dispatch as dispatch,
)
from tests.integration.metadata_identity.test_api_v2_imports import api as api
from tests.integration.metadata_identity.test_api_v2_imports import sec_db as sec_db

pytest_plugins = ["conftest_security"]
pytestmark = pytest.mark.usefixtures("paired_import_writer_setting")


@pytest.fixture
def wake(monkeypatch):
    resume = Mock()
    monkeypatch.setattr("pullbox.tasks.import_task.trigger_import_resume", resume)
    monkeypatch.setattr(
        "pullbox.tasks.import_task.trigger_import_rollback",
        Mock(side_effect=AssertionError("unexpected rollback")),
    )
    return resume


async def queued(api, sec_db, tmp_path, monkeypatch, *, search=False, in_place=False):
    j, files, destination, service, ids = await stage(
        sec_db, tmp_path, monkeypatch, search=search, in_place=in_place
    )
    key = "acquire" if search else "execution"
    review = await api(f"/{j}/execute/preview", {}, key=key)
    result = await api(f"/{j}/execute/confirm", approve(review), key=key, status=202)
    assert result["controls"] == ["pause"]
    return j, files, destination, service, ids


async def proposal(api, j, action, key="execution"):
    preview = await api(f"/{j}/control/preview", {"action": action}, key=key)
    assert preview["action"] == action and preview["effect"]
    assert preview["job"]["id"] == j and action in preview["job"]["controls"]
    return {"action": action, "confirmation": preview["confirmation"], "confirm": True}


async def apply(api, j, action, key="execution"):
    return await api(f"/{j}/control", await proposal(api, j, action, key), key=key)


async def test_cancel_retains_history_sources_and_rejects_late_dispatch(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch
):
    j, files, destination, service, ids = await queued(api, sec_db, tmp_path, monkeypatch)
    async with sec_db() as stale_worker:
        stale = await stale_worker.get(ImportJob, j)
        assert stale.status == ImportJobStatus.IMPORTING
        await stale_worker.commit()
        await api(f"/{j}/control/preview", {"action": "cancel"}, key="execution", status=409)
        paused = await apply(api, j, "pause")
        assert paused["status"] == "paused" and paused["controls"] == ["resume", "cancel"]
        approval = await proposal(api, j, "cancel")
        await api(f"/{j}/control", {**approval, "action": "resume"}, key="execution", status=409)
        result = await api(f"/{j}/control", approval, key="execution")
        assert result["status"] == "cancelled" and not result["controls"]
        await api(f"/{j}/control", approval, key="execution", status=409)
        await service.run_import(stale_worker, j)
        await stale_worker.commit()
    assert (await api("/history", key="execution"))["items"][0]["status"] == "cancelled"
    async with sec_db() as s:
        job = await s.get(ImportJob, j)
        assert job.import_started_at is None and not await s.scalar(select(LibraryFile))
        assert not await s.scalar(select(ImportJobAction))
        assert list(await s.scalars(select(ImportedFile.id).order_by(ImportedFile.id))) == ids
        events = set(await s.scalars(select(ImportJobLog.event)))
        assert {"import_confirmed", "import_paused", "import_cancelled"} <= events
        op = await s.scalar(
            select(OperationProgress).where(
                OperationProgress.operation_type == OperationProgressType.IMPORT,
                OperationProgress.operation_key == str(j),
            )
        )
        assert op.state.value == "cancelled"
    assert all(path.read_bytes() == data for path, data in files.items())
    assert not list(destination.iterdir())
    dispatch.assert_called_once_with(j)
    wake.assert_not_called()


async def test_controls_key_scope_checkpoint_and_resume(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch
):
    j, files, _, service, _ = await queued(api, sec_db, tmp_path, monkeypatch)
    url = f"/{j}/control"
    assert (await api("/collection", key="execution"))["items"][0]["controls"] == ["pause"]
    for name in ("both", "acquire"):
        assert (await api(f"/{j}", key=name))["controls"] == []
        await api(
            url + "/preview", {"action": "pause"}, key=name, status=403 if name == "both" else 404
        )
    body = await proposal(api, j, "pause")
    await api(url, body, key="acquire", status=404)
    await api(url, {"action": "pause"}, key="execution", status=422)
    await api(url, {**body, "confirm": False}, key="execution", status=422)
    await api(url, {**body, "rollback": True}, key="execution", status=422)
    with monkeypatch.context() as clock:
        clock.setattr(TimestampSigner, "get_timestamp", lambda self: 10000)
        expired = await proposal(api, j, "pause")
        clock.setattr(TimestampSigner, "get_timestamp", lambda self: 10601)
        await api(url, expired, key="execution", status=409)
    async with sec_db.begin() as s:
        (await s.get(ImportJob, j)).progress_revision += 1
    await api(url, body, key="execution", status=409)
    await apply(api, j, "pause")
    resume = await proposal(api, j, "resume")
    result = await api(url, resume, key="execution")
    assert result["status"] == "importing" and result["controls"] == ["pause"]
    await api(url, resume, key="execution", status=409)
    await apply(api, j, "pause")
    await api(url, resume, key="execution", status=409)
    await apply(api, j, "resume")
    assert wake.call_count == 2
    wake.assert_called_with(j)
    dispatch.assert_called_once_with(j)
    async with sec_db() as s:
        await service.run_import(s, j)
        await s.commit()
    assert (await api(f"/{j}", key="execution"))["status"] == "completed"
    assert all(path.read_bytes() == data for path, data in files.items())


@pytest.mark.parametrize("in_place", [False, True])
async def test_started_execution_cannot_cancel_even_if_paused(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch, in_place
):
    j, files, _, service, ids = await queued(
        api, sec_db, tmp_path, monkeypatch, search=True, in_place=in_place
    )

    async def pause_at_preparation(event):
        if event.phase == "queued" and event.status == ImportJobStatus.IMPORTING:
            result = await apply(api, j, "pause", key="acquire")
            assert result["controls"] == ["resume"]

    async with sec_db() as s:
        with pytest.raises(JobPausedError):
            await service.run_import(s, j, progress_callback=pause_at_preparation)
        await s.rollback()
        assert (await s.get(ImportJob, j)).import_started_at
        assert not await s.scalar(select(LibraryFile))
    await api(f"/{j}/control/preview", {"action": "cancel"}, key="acquire", status=409)
    await apply(api, j, "resume", key="acquire")
    wake.assert_called_once_with(j)
    async with sec_db() as s:
        await service.run_import(s, j)
        await s.commit()
        assert (await s.get(ImportJob, j)).status == ImportJobStatus.COMPLETED
        assert len(list(await s.scalars(select(LibraryFile.id)))) == len(ids)
    assert all(path.read_bytes() == data for path, data in files.items())


async def test_resume_requires_evidence_this_job_created_the_partial_series(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch
):
    j, *_ = await queued(api, sec_db, tmp_path, monkeypatch)
    await apply(api, j, "pause")
    async with sec_db.begin() as s:
        (await s.get(ImportJob, j)).import_started_at = datetime.now(UTC)
        group = await s.scalar(select(ImportedSeries))
        series = Series(title="Example", sort_title="example", comicvine_id=123)
        s.add(series)
        await s.flush()
        group.series_id = series.id
        payload = {"series_id": series.id, "import_series_id": group.id}
    await api(f"/{j}/control/preview", {"action": "resume"}, key="execution", status=409)
    async with sec_db.begin() as s:
        s.add(
            ImportJobAction(
                import_job_id=j,
                sequence_no=1,
                phase="import",
                action_type="series_created",
                payload=payload,
            )
        )
    await apply(api, j, "resume")
    wake.assert_called_once_with(j)


async def test_resume_rechecks_ownership_before_merging_into_an_existing_series(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch
):
    j, _, _, service, ids = await stage(sec_db, tmp_path, monkeypatch)
    async with sec_db.begin() as s:
        series = Series(title="Example", sort_title="example", comicvine_id=123)
        s.add(series)
        await s.flush()
        issue = Issue(
            series_id=series.id, issue_number=1, comicvine_id=457, status=IssueStatus.WANTED
        )
        s.add(issue)
        await s.flush()
        target = issue.id
        group = await s.scalar(select(ImportedSeries))
        group.status = ImportSeriesStatus.DUPLICATE
        group.series_id = series.id
        group.selected_for_import = False
        (await s.get(ImportedFile, ids[0])).matched_issue_id = target
        await service.update_file_selection(s, j, ids[0], include_in_import=True)
        await service.update_file_selection(s, j, ids[1], include_in_import=False)
    review = await api(f"/{j}/execute/preview", {}, key="execution")
    await api(f"/{j}/execute/confirm", approve(review), key="execution", status=202)
    await apply(api, j, "pause")
    body = await proposal(api, j, "resume")
    async with sec_db.begin() as s:
        (await s.get(Issue, target)).status = IssueStatus.OWNED
    await api(f"/{j}/control", body, key="execution", status=409)
    await api(f"/{j}/control/preview", {"action": "resume"}, key="execution", status=409)
    wake.assert_not_called()


async def test_original_acquisition_scope_required_even_after_preview(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch
):
    j, *_ = await queued(api, sec_db, tmp_path, monkeypatch, search=True)
    body = await proposal(api, j, "pause", key="acquire")
    async with sec_db.begin() as s:
        key = await s.scalar(select(APIKey).where(APIKey.name == "acquire"))
        key.scopes = [scope for scope in key.scopes if scope != "acquisition:write"]
    assert (await api(f"/{j}", key="acquire"))["controls"] == []
    await api(f"/{j}/control/preview", {"action": "pause"}, key="acquire", status=403)
    await api(f"/{j}/control", body, key="acquire", status=403)
    wake.assert_not_called()


@pytest.mark.parametrize("change", ["source", "target", "exception", "unstamped", "new_merge"])
async def test_resume_checks_original_approval_and_sources(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch, change
):
    j, files, _, _, ids = await queued(api, sec_db, tmp_path, monkeypatch)
    await apply(api, j, "pause")
    approved = await proposal(api, j, "resume")
    async with sec_db.begin() as s:
        file = await s.get(ImportedFile, ids[0])
        if change == "source":
            next(iter(files)).unlink()
        elif change == "target":
            file.matched_issue_cv_id = (file.matched_issue_cv_id or 0) + 1
        elif change == "exception":
            file.diagnostics = {**file.diagnostics, "safety_exception": True}
        elif change == "new_merge":
            s.add(Series(title="Example", sort_title="example", comicvine_id=123))
        else:
            job = await s.get(ImportJob, j)
            policy = dict(job.ingest_policy_snapshot)
            policy.pop("api_v2_execution")
            job.ingest_policy_snapshot = policy
    code = 404 if change == "unstamped" else 409
    await api(f"/{j}/control/preview", {"action": "resume"}, key="execution", status=code)
    await api(f"/{j}/control", approved, key="execution", status=code)
    assert (await api(f"/{j}", key="execution"))["status"] == "paused"
    wake.assert_not_called()


@pytest.mark.parametrize(
    "change", ["restore", "rollback", "placement", "recovery", "action", "policy", "started"]
)
async def test_paused_interlocks_invalidate_confirmation(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch, change
):
    j, *_ = await queued(api, sec_db, tmp_path, monkeypatch)
    await apply(api, j, "pause")
    body = await proposal(api, j, "cancel")
    async with sec_db.begin() as s:
        job = await s.get(ImportJob, j)
        if change == "action":
            s.add(
                ImportJobAction(
                    import_job_id=j,
                    sequence_no=1,
                    phase="import",
                    action_type="series_created",
                    payload={},
                )
            )
        elif change == "policy":
            job.search_on_add = True
        elif change == "started":
            s.add(
                ImportJobLog(
                    import_job_id=j,
                    level="INFO",
                    event="import_execution_started",
                    message="Started",
                )
            )
        else:
            patch = {
                "restore": {"pause_reason": "restored_backup"},
                "rollback": {"mode": "rollback"},
                "placement": {"phase": "story_arc_placements"},
                "recovery": {"deferred_recovery": {"state": "queued"}},
            }[change]
            job.progress_snapshot = {**job.progress_snapshot, **patch}
    info = await api(f"/{j}", key="execution")
    assert not info["controls"]
    await api(f"/{j}/control", body, key="execution", status=409)
    await api(f"/{j}/control/preview", {"action": "cancel"}, key="execution", status=409)
    wake.assert_not_called()
