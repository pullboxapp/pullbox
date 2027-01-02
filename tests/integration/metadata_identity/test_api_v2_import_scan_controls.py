"""Reviewed controls for API scans, with disposable archives and a local fixture provider."""

from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from pullbox.models import LibraryFile
from pullbox.models.import_job import ImportedFile, ImportJob, ImportJobStatus
from pullbox.services.import_workflow_state import sync_progress_snapshot_state
from pullbox.tasks import import_task
from tests.integration.metadata_identity.test_api_v2_import_controls import proposal
from tests.integration.metadata_identity.test_api_v2_import_controls import wake as wake
from tests.integration.metadata_identity.test_api_v2_import_execution import approve
from tests.integration.metadata_identity.test_api_v2_import_scans import configure, prepare, review
from tests.integration.metadata_identity.test_api_v2_import_scans import dispatch as dispatch
from tests.integration.metadata_identity.test_api_v2_imports import api as api
from tests.integration.metadata_identity.test_api_v2_imports import sec_db as sec_db

pytest_plugins = ["conftest_security"]
pytestmark = pytest.mark.usefixtures("paired_import_writer_setting")


async def start(api, sec_db, tmp_path, monkeypatch, *, in_place=False):
    body, files, destination, _, _ = await prepare(sec_db, tmp_path, monkeypatch, in_place=in_place)
    body["files"] = body["files"][:1]
    job = await api("/scan/confirm", await review(api, body), key="execution", status=202)
    assert not job["controls"]
    return job["id"], files, destination


@pytest.mark.parametrize("phase", ["scanning", "analyzing", "matching", "file_matching"])
async def test_reviewed_scan_pause_resume_to_review(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch, phase
):
    j, files, destination = await start(
        api, sec_db, tmp_path, monkeypatch, in_place=phase in {"analyzing", "file_matching"}
    )
    runner = import_task.ImportRunner(sec_db)
    pauses = []
    url = f"/{j}/control"

    async def pause_once(event):
        if event.phase == phase and not pauses:
            pauses.append(await api(url + "/preview", {"action": "pause"}, key="execution"))
            pauses.append(
                await api(
                    url,
                    {"action": "pause", "confirmation": pauses[0]["confirmation"], "confirm": True},
                    key="execution",
                )
            )

    with monkeypatch.context() as context:
        context.setattr(import_task, "_publish_progress_event", pause_once)
        await runner._run_job(j)
    assert len(pauses) == 2
    assert "scan" in pauses[0]["effect"].lower()
    if phase == "scanning":
        assert pauses[1]["control_request"] == "pause" and not pauses[1]["controls"]
    paused = await api(f"/{j}/activity", key="execution")
    assert paused["job"]["status"] == "paused" and paused["job"]["controls"] == ["resume"]
    assert paused["phase"] == phase
    await api(url + "/preview", {"action": "cancel"}, key="execution", status=409)
    resume = await api(url + "/preview", {"action": "resume"}, key="execution")
    assert "provider" in resume["effect"].lower() and "review" in resume["effect"].lower()
    approval = {"action": "resume", "confirmation": resume["confirmation"], "confirm": True}
    result = await api(url, approval, key="execution")
    assert result["status"] == phase and result["controls"] == ["pause"]
    await api(url, approval, key="execution", status=409)
    wake.assert_called_once_with(j)
    await runner._run_job(j)
    ready = await api(f"/{j}", key="execution")
    assert ready["status"] == "review" and not ready["controls"]
    assert ready["file_counts"] == {"matched": 1}
    async with sec_db() as s:
        assert await s.scalar(select(LibraryFile)) is None
    assert all(path.read_bytes() == original for path, original in files.items())
    assert not list(destination.iterdir())
    dispatch.assert_called_once_with(j)


async def checkpoint(sec_db, j, status):
    async with sec_db.begin() as s:
        job = await s.get(ImportJob, j)
        job.status = status
        job.scan_started_at = datetime.now(UTC)
        sync_progress_snapshot_state(job, mode="scan", phase="scanning", progress=2)


async def test_scan_owner_scopes_and_fresh_review(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch
):
    j, *_ = await start(api, sec_db, tmp_path, monkeypatch)
    await checkpoint(sec_db, j, ImportJobStatus.SCANNING)
    url = f"/{j}/control"
    for key, status in (("acquire", 404), ("both", 403), ("read", 403)):
        assert not (await api(f"/{j}", key=key))["controls"]
        await api(url + "/preview", {"action": "pause"}, key=key, status=status)
    assert (await api("/collection", key="execution"))["items"][0]["controls"] == ["pause"]
    pause = await proposal(api, j, "pause")
    await api(url, pause, key="acquire", status=404)
    await api(url, {**pause, "confirm": False}, key="execution", status=422)
    await api(url, {**pause, "action": "cancel"}, key="execution", status=409)
    async with sec_db.begin() as s:
        (await s.get(ImportJob, j)).progress_revision += 1
    await api(url, pause, key="execution", status=409)
    async with sec_db.begin() as s:
        job = await s.get(ImportJob, j)
        stamp = dict(job.ingest_policy_snapshot["api_v2_scan"])
        stamp.pop("owner")
        job.ingest_policy_snapshot = {"api_v2_scan": stamp}
    assert not (await api(f"/{j}", key="execution"))["controls"]
    await api(url + "/preview", {"action": "pause"}, key="execution", status=404)
    wake.assert_not_called()


@pytest.mark.parametrize("change", ["file", "alias", "selection", "recovery", "phase", "execution"])
async def test_scan_resume_revalidates_at_both_steps(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch, change
):
    j, files, _ = await start(api, sec_db, tmp_path, monkeypatch)
    await checkpoint(sec_db, j, ImportJobStatus.PAUSED)
    url = f"/{j}/control"
    resume = await proposal(api, j, "resume")
    if change == "file":
        next(iter(files)).write_bytes(b"replaced")
    elif change == "alias":
        configure(monkeypatch, {})
    else:
        async with sec_db.begin() as s:
            job = await s.get(ImportJob, j)
            if change == "selection":
                job.selected_file_paths = [str(path) for path in files]
            elif change == "execution":
                job.import_started_at = datetime.now(UTC)
            else:
                hold = (
                    {"pause_reason": "restored_backup"}
                    if change == "recovery"
                    else {"phase": "rollback"}
                )
                job.progress_snapshot = {**job.progress_snapshot, **hold}
    await api(url, resume, key="execution", status=409)
    await api(url + "/preview", {"action": "resume"}, key="execution", status=409)
    assert (await api(f"/{j}"))["status"] == "paused"
    wake.assert_not_called()


async def test_resume_requires_the_reviewed_staged_files(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch
):
    j, files, _ = await start(api, sec_db, tmp_path, monkeypatch)
    await import_task.ImportRunner(sec_db)._run_job(j)
    async with sec_db.begin() as s:
        job = await s.get(ImportJob, j)
        assert job.status == ImportJobStatus.REVIEW
        job.status = ImportJobStatus.PAUSED
        sync_progress_snapshot_state(job, mode="scan", phase="file_matching", progress=70)
    resume = await proposal(api, j, "resume")
    async with sec_db.begin() as s:
        staged = await s.scalar(select(ImportedFile))
        assert staged.file_path == str(next(iter(files)).resolve())
        staged.file_path = str(list(files)[1].resolve())
    await api(f"/{j}/control", resume, key="execution", status=409)
    await api(f"/{j}/control/preview", {"action": "resume"}, key="execution", status=409)
    wake.assert_not_called()


async def test_execution_approval_changes_controller(
    api, sec_db, dispatch, wake, tmp_path, monkeypatch
):
    j, *_ = await start(api, sec_db, tmp_path, monkeypatch)
    await import_task.ImportRunner(sec_db)._run_job(j)
    group = (await api(f"/{j}/series"))["items"][0]
    choice = {"action": "select_series", "series_id": group["id"], "selected": True}
    review = await api(f"/{j}/preview", choice)
    await api(f"/{j}/confirm", {**choice, "confirmation": review["confirmation"], "confirm": True})
    plan = await api(f"/{j}/execute/preview", {}, key="acquire")
    launch = Mock()
    monkeypatch.setattr(import_task, "trigger_import_execute", launch)
    job = await api(f"/{j}/execute/confirm", approve(plan), key="acquire", status=202)
    assert job["mode"] == "import" and job["controls"] == ["pause"]
    assert not (await api(f"/{j}", key="execution"))["controls"]
    await api(f"/{j}/control/preview", {"action": "pause"}, key="execution", status=404)
    launch.assert_called_once_with(j)
    wake.assert_not_called()
