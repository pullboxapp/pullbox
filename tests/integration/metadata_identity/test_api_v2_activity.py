"""Sanitized activity projections and reviewed controls on disposable queues."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from pullbox.core.scheduler_stats import TaskExecutionResult
from pullbox.models.operation_progress import (
    OperationProgressState,
    OperationProgressType,
)
from pullbox.schemas.series_metadata_links import SeriesSyncStatus
from pullbox.services.operation_progress import OperationProgressUpdate, publish_operation_progress
from pullbox.services.scheduled_activity import project_sweep
from pullbox.services.series_sync_jobs import project_sync
from pullbox.services.utility_operation_progress import project_utility_operation_progress
from pullbox.utilities.models import JobState, JobType, UtilityJob
from tests.integration.metadata_identity.test_api_v2_metadata import access as access
from tests.integration.metadata_identity.test_api_v2_metadata import sec_db as sec_db
from tests.integration.metadata_identity.test_library_sync import library

pytest_plugins = ["conftest_security"]
SECRET = "private-value"


async def test_activity_sanitizes_all_families_and_keeps_totals(access, sec_db):
    call, _ = access
    async with sec_db.begin() as db:
        for family in OperationProgressType:
            await publish_operation_progress(
                db,
                OperationProgressUpdate(
                    operation_type=family,
                    operation_key=SECRET if family == OperationProgressType.UTILITY else "42",
                    revision=None,
                    state=OperationProgressState.RUNNING,
                    phase=SECRET,
                    title=SECRET,
                    message=SECRET,
                    detail_url="/" + SECRET,
                    source_label=SECRET,
                    attention_required=family == OperationProgressType.DOWNLOAD,
                    detail_snapshot={
                        "controls": ["cancel"],
                        "resume_at": SECRET,
                        "private": SECRET,
                    },
                ),
            )
    page = await call("/activity?limit=1", key="read")
    assert (
        page["active_count"] == page["spinner_count"] == page["total"] == len(OperationProgressType)
    )
    assert page["attention_count"] == 1 and page["has_more"]
    (row,) = page["items"]
    assert row["operation_type"] == "download" and row["record_id"] == 42
    assert row["attention_required"] and row["job"] is None
    assert "detail_snapshot" not in row and "detail_url" not in row
    empty = await call("/activity?offset=100")
    assert empty["items"] == [] and empty["total"] == page["total"]
    await call("/activity?limit=101", status=422)
    await call("/activity?include_private=true", status=422)
    await call("/activity", key="read")


async def test_history_filters_and_detail_are_projection_only(access, sec_db):
    call, _ = access
    async with sec_db.begin() as db:
        for i, state in enumerate(
            (
                JobState.FAILED,
                JobState.COMPLETED,
                JobState.CANCELLED,
                JobState.ROLLED_BACK,
                JobState.COMPLETED,
            )
        ):
            job = UtilityJob(
                id=f"{i:032x}",
                display_name=SECRET,
                created_by=SECRET,
                config=json.dumps({"secret": SECRET}),
                job_type=JobType.FILE_METADATA,
                completed_at="2026-01-01T00:00:00Z",
                state=state,
                error_message=SECRET,
                total_items=4,
                completed_items=2,
                skipped_items=1,
                warning_count=int(i == 4),
            )
            db.add(job)
            await db.flush()
            await project_utility_operation_progress(db, job)
    rows = await call("/utilities/history?limit=2", key="read")
    assert rows["total"] == 5 and rows["has_more"]
    assert [r["outcome"] for r in rows["items"]] == ["partial", "rolled_back"]
    row = rows["items"][0]
    assert row["controls"] == [] and row["processed_items"] == 3 and row["progress_pct"] == 75
    assert row == await call("/utilities/jobs/" + row["id"])
    assert set(("config", "display_name", "created_by", "error_message")).isdisjoint(row)
    assert (await call("/utilities/queue"))["total"] == 0
    for outcome in ("partial", "completed", "rolled_back", "cancelled", "failed"):
        result = await call("/utilities/history?status=" + outcome)
        assert result["total"] == 1 and result["items"][0]["outcome"] == outcome
    assert (await call("/utilities/history?job_type=export_library"))["total"] == 0
    await call("/utilities/history?status=paused", status=422)
    await call("/utilities/jobs/" + "f" * 32, status=404)
    await call("/utilities/jobs/bad", status=422)


async def test_sync_wait_scheduled_sweep_and_live_spacing(access, sec_db, sec_app, monkeypatch):
    call, _ = access
    now = datetime.now(UTC)
    due = now + timedelta(hours=1)
    run = SeriesSyncStatus(run_id="c" * 32, phase="issues", done=1, total=4, waiting=True)
    run.wait_reason = "Metron rate limit"
    async with sec_db.begin() as db:
        await project_sync(db, 7, run, SECRET, started=True, resume_at=due, wait_provider="Metron")
        await project_sweep(
            db,
            "search_wanted",
            started=now,
            current=2,
            total=3,
            result=TaskExecutionResult(status="waiting", summary=SECRET),
            resume=due,
        )
    queue = await call("/utilities/queue", key="read")
    (job,) = queue["items"]
    assert queue["stats"]["running"] == 2 and queue["total"] == 1
    assert job["id"] == run.run_id and job["series_id"] == 7 and job["controls"] == []
    assert job["wait_provider"] == "Metron" and job["progress_pct"] == 25
    assert datetime.fromisoformat(job["resume_at"]) == due
    assert queue["scheduled"][0]["task_id"] == "search_wanted"
    assert not (await call("/utilities/queue?offset=1"))["scheduled"]
    activity = await call("/activity")
    assert activity["total"] == 2 and activity["spinner_count"] == 1
    assert next(a for a in activity["items"] if a["job"])["job"] == job
    assert next(a for a in activity["items"] if not a["job"])["task_id"] == "search_wanted"
    async with sec_db.begin() as db:
        await project_sync(db, 7, run, SECRET, started=True, resume_at=None, wait_provider=None)
        await project_sweep(
            db,
            "search_wanted",
            started=now,
            current=3,
            total=3,
            result=TaskExecutionResult(status="review", completed_at=now, summary=SECRET),
        )
    monkeypatch.setattr(
        sec_app.state, "series_sync", SimpleNamespace(spacing_until=lambda rid: due), raising=False
    )
    live = await call("/utilities/jobs/" + run.run_id)
    assert live["wait_provider"] == "LOCG" and datetime.fromisoformat(live["resume_at"]) == due
    assert (await call("/utilities/queue"))["items"] == [live]
    assert next(a for a in (await call("/activity"))["items"] if a["job"])["job"] == live
    assert (await call("/utilities/history?status=partial"))["scheduled"][0]["outcome"] == "partial"
    assert not (await call("/utilities/history?status=completed"))["scheduled"]
    async with sec_db() as db:
        assert json.loads((await db.get(UtilityJob, run.run_id)).config)["resume_at"] is None


async def make_job(call, factory, tmp_path, *, key="edit"):
    _, sid, _ = await library(factory, tmp_path)
    task = await call("/metadata/refresh/preview", {"series_id": sid}, key=key, status=202)
    rid = task["id"]
    return rid, "/metadata/refresh/" + rid + "/control"


def approval(plan):
    return {"action": plan["action"], "confirmation": plan["confirmation"], "confirm": True}


async def test_own_key_control_only_and_explicit_approval(access, sec_db, tmp_path):
    call, _ = access
    rid, url = await make_job(call, sec_db, tmp_path)
    job_url = "/utilities/jobs/" + rid
    job = await call(job_url, key="edit")
    assert job["controls"] == ["cancel"] and job["workflow"] == "refresh"
    assert (await call("/utilities/queue", key="edit"))["items"] == [job]
    assert (await call("/activity", key="edit"))["items"][0]["job"] == job
    for key in ("read", "other", "full"):
        assert (await call(job_url, key=key))["controls"] == []
        assert (await call("/activity", key=key))["items"][0]["job"]["controls"] == []
    body = {"action": "cancel"}
    await call(url, body, key="edit", status=422)
    await call(url + "/preview", body, key="read", status=403)
    await call(url + "/preview", body, key="other", status=404)
    await call(url + "/preview", {"action": "rollback"}, key="edit", status=422)
    plan = await call(url + "/preview", body, key="edit")
    assert plan["job"]["id"] == rid and plan["effect"]
    confirm = approval(plan)
    for bad in ({"confirm": False}, {"confirm": 1}, {"rollback": True}):
        await call(url, {**confirm, **bad}, key="edit", status=422)
    await call(url, confirm, key="other", status=404)
    await call(url, {**confirm, "confirmation": "invalid"}, key="edit", status=409)
    assert await call(job_url, key="edit") == job
    assert (await call(url, confirm, key="edit"))["state"] == "CANCELLED"
    await call(url, confirm, key="edit", status=409)
    assert not (await call("/utilities/queue"))["items"]
    assert (await call("/utilities/history?status=cancelled"))["items"][0]["id"] == rid


@pytest.mark.parametrize(
    "change", ["revision", "config", "progress", "restore", "expiry", "owner", "state"]
)
async def test_changed_review_cannot_control_work(access, sec_db, tmp_path, monkeypatch, change):
    call, _ = access
    rid, url = await make_job(call, sec_db, tmp_path)
    plan = await call(url + "/preview", {"action": "cancel"}, key="edit")
    async with sec_db.begin() as db:
        job = await db.get(UtilityJob, rid)
        if change == "revision":
            await project_utility_operation_progress(db, job)
        elif change == "config":
            job.config = json.dumps({**json.loads(job.config), "changed": True})
        elif change == "progress":
            job.completed_items = 2
        elif change == "restore":
            job.error_message = "Held after database restore. Review."
        elif change == "expiry":
            monkeypatch.setattr(
                "itsdangerous.TimestampSigner.get_timestamp", lambda self: 9999999999
            )
        elif change == "owner":
            job.created_by = "browser"
        elif change == "state":
            job.state = JobState.RUNNING
    await call(url, approval(plan), key="edit", status=404 if change == "owner" else 409)
    async with sec_db() as db:
        assert (await db.get(UtilityJob, rid)).state == job.state
    if change in ("owner", "restore"):
        assert (await call("/utilities/jobs/" + rid, key="edit"))["controls"] == []


async def test_pause_resume_and_cancel_bind_the_action(access, sec_db, tmp_path):
    call, _ = access
    rid, url = await make_job(call, sec_db, tmp_path)

    async def checkpoint(state):
        async with sec_db.begin() as db:
            job = await db.get(UtilityJob, rid)
            job.state = state
            job.started_at = datetime.now(UTC).isoformat()
            await project_utility_operation_progress(db, job)

    await checkpoint(JobState.RUNNING)
    pause = await call(url + "/preview", {"action": "pause"}, key="edit")
    await call(url, {**approval(pause), "action": "cancel"}, key="edit", status=409)
    assert (await call(url, approval(pause), key="edit"))["state"] == "PAUSING"
    await checkpoint(JobState.PAUSED)
    resume = await call(url + "/preview", {"action": "resume"}, key="edit")
    assert (await call(url, approval(resume), key="edit"))["state"] == "QUEUED"
    assert (await call("/utilities/jobs/" + rid, key="edit"))["controls"] == ["cancel"]


@pytest.mark.parametrize("workflow", ["synchronize", "reconcile"])
async def test_controls_reuse_workflow_scopes(access, sec_db, tmp_path, workflow):
    call, _ = access
    await library(sec_db, tmp_path)
    rid = (await call(f"/metadata/{workflow}/preview", {}, status=202))["id"]
    url = f"/metadata/{workflow}/{rid}/control"
    if workflow == "synchronize":
        await call(url + "/preview", {"action": "cancel"}, key="edit", status=403)
    await call(url, {"action": "cancel"}, status=422)
    plan = await call(url + "/preview", {"action": "cancel"})
    assert (await call(url, approval(plan)))["state"] == "CANCELLED"
