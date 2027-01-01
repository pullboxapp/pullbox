"""Read-only v2 observations; the scheduler and all probes stay stopped."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

from pullbox.core import scheduler
from pullbox.core.scheduler_history import save_run
from pullbox.core.scheduler_stats import TaskStats
from pullbox.models.health import (
    HealthCheckResult,
    HealthCurrentStatus,
    HealthIncident,
    HealthStatus,
)
from pullbox.models.scheduler_task_stat import ScheduledTaskStat
from pullbox.services.wanted_search_sweep import WantedSearchSweepState, save_wanted_search_sweep
from pullbox.tasks.metadata_sweep_state import MetadataSweep, save_sweep
from tests.integration.metadata_identity.test_api_v2_metadata import access as access
from tests.integration.metadata_identity.test_api_v2_metadata import sec_db as sec_db

pytest_plugins = ["conftest_security"]
PRIVATE = "private-value"
TASK = "run_locg_health_check"
ART = "run_locg_artwork_health_check"


@pytest.fixture
def stopped(monkeypatch):
    local = scheduler.PullboxScheduler()
    monkeypatch.setattr(scheduler, "_scheduler_instance", local)
    monkeypatch.setattr(local, "load_persisted_stats", AsyncMock(side_effect=AssertionError))
    work = AsyncMock(side_effect=AssertionError)
    for tid, hours in ((TASK, 9), (ART, 8), ("search_wanted", 2), ("unknown_task", 1)):
        local.add_job(work, "interval", task_id=tid, display_name=PRIVATE, hours=hours)
    local.add_job(work, "cron", task_id="refresh_metadata", hour=3, minute=20)
    yield local
    assert not local.running
    work.assert_not_called()
    local.load_persisted_stats.assert_not_awaited()


async def test_registered_tasks_only_with_runtime_schedules(access, sec_db, stopped):
    call, _ = access
    now = datetime.now(UTC)
    stats = TaskStats(
        last_execution=now.isoformat(),
        last_status="review",
        missed_count=2,
        last_duration_seconds=1.5,
        summary=PRIVATE,
    )
    stopped._task_stats[TASK] = stats
    async with sec_db.begin() as db:
        await save_run(db, TASK, stats)
    data = await call("/system/tasks?limit=2", key="read")
    assert not data["running"] and data["total"] == 4 and data["has_more"]
    more = await call("/system/tasks?limit=2&offset=2")
    tasks = {row["task_id"]: row for row in data["items"] + more["items"]}
    assert tasks.keys() == {TASK, ART, "refresh_metadata", "search_wanted"}
    task = await call("/system/tasks/" + TASK)
    assert tasks[TASK] == task
    assert task["last_status"] == "partial" and task["missed_count"] == 2
    assert task["schedule"]["interval_seconds"] == 9 * 3600
    assert tasks[ART]["schedule"]["interval_seconds"] == 8 * 3600
    assert task["provider"] == "locg" and tasks[ART]["provider"] == "locg_artwork"
    assert tasks["refresh_metadata"]["schedule"]["cron"]["hour"] == "3"
    assert not {"summary", "name", "message", "exceptions"} & task.keys()
    history = await call("/system/tasks/" + TASK + "/history", key="read")
    assert history["total"] == 1
    (run,) = history["items"]
    assert run["outcome"] == "partial" and run["duration_seconds"] == 1.5
    assert not (await call("/system/tasks/" + ART + "/history"))["items"]
    await call("/system/tasks/unknown_task", status=404)
    await call("/system/tasks/unknown_task/history", status=404)
    await call("/system/tasks?limit=201", status=422)


async def test_saved_stats_are_merged_without_mutation_or_pruning(access, sec_db, stopped):
    call, _ = access
    now = datetime.now(UTC)
    stopped._task_stats[ART] = TaskStats(last_execution=now.isoformat(), last_status="failed")
    async with sec_db.begin() as db:
        db.add_all(
            [
                ScheduledTaskStat(
                    task_id=TASK, last_execution=now, last_status="completed", missed_count=7
                ),
                ScheduledTaskStat(
                    task_id=ART, last_execution=now - timedelta(days=1), last_status="completed"
                ),
                ScheduledTaskStat(task_id="retired", last_execution=now, last_status=PRIVATE),
            ]
        )
    data = await call("/system/tasks", key="read")
    tasks = {r["task_id"]: r for r in data["items"]}
    assert tasks[TASK]["last_status"] == "completed" and tasks[TASK]["missed_count"] == 7
    assert tasks[ART]["last_status"] == "failed" and "retired" not in tasks
    assert stopped._task_stats[TASK].last_execution is None
    async with sec_db() as db:
        assert (await db.get(ScheduledTaskStat, "retired")).last_status == PRIVATE


async def test_scheduled_waits_do_not_expose_targets_or_restart(access, sec_db, stopped):
    call, _ = access
    now = datetime.now(UTC)
    due = now + timedelta(hours=2)
    async with sec_db.begin() as db:
        await save_sweep(
            db,
            "refresh_metadata",
            MetadataSweep(
                started_at=now.timestamp(),
                active=True,
                checked=2,
                total=5,
                retry_at=due.timestamp(),
                wait_reason=PRIVATE,
            ),
        )
        await save_wanted_search_sweep(
            db,
            WantedSearchSweepState(
                "waiting",
                "scheduled",
                now,
                3,
                [101, 102],
                attempted_count=1,
                next_batch_at=due,
                message=PRIVATE,
            ),
        )
    for tid, checked in (("search_wanted", 1), ("refresh_metadata", 2)):
        task = await call("/system/tasks/" + tid)
        assert task["last_status"] == "waiting" and task["processed"] == checked
        assert datetime.fromisoformat(task["resume_at"]) == due
        assert not task["is_running"] and "pending_issue_ids" not in task


def observation(
    component, name, *, summary=False, subject=None, details=None, state=HealthStatus.HEALTHY
):
    return dict(
        component=component,
        check_name=name,
        subject_key=subject,
        subject_label=PRIVATE,
        status=state,
        is_summary=summary,
        message=PRIVATE,
        details_json=json.dumps({"private": PRIVATE, **(details or {})}),
        checked_at=datetime.now(UTC),
        response_time_ms=154.2,
    )


def current(component, name, **kwargs):
    data = observation(component, name, **kwargs)
    return HealthCurrentStatus(
        current_key="summary" if data["is_summary"] else name,
        subject_key_norm=data["subject_key"] or "",
        **data,
    )


async def test_health_snapshots_are_allowlisted_and_keep_live_sources_distinct(access, sec_db):
    call, _ = access
    assert (await call("/health", key="read"))["status"] == "unknown"
    assert (await call("/health/system"))["status"] == "unknown"
    async with sec_db.begin() as db:
        db.add_all(
            [
                current("metadata", "sources", summary=True),
                current(
                    "metadata",
                    "locg",
                    details={"state": "waiting", "resume_at": "2027-01-02T03:00:00Z"},
                    state=HealthStatus.UNKNOWN,
                ),
                current("metadata", "locg_artwork", details={"state": PRIVATE}),
                current("filesystem", "accessibility", summary=True),
                current("filesystem", "Library Root: " + PRIVATE),
                current(
                    "indexers",
                    "indexer_summary",
                    subject="15",
                    summary=True,
                    state=HealthStatus.UNHEALTHY,
                ),
                current(
                    "indexers",
                    "connectivity",
                    summary=True,
                    state=HealthStatus.UNKNOWN,
                    details={"state": "disabled"},
                ),
                current(PRIVATE, PRIVATE, summary=True),
            ]
        )
    result = await call("/health", key="read")
    assert result["status"] == "healthy" and len(result["components"]) == 3
    assert result["summary"]["healthy"] == 2 and result["summary"]["unknown"] == 1
    rows = await call("/health/metadata")
    sources = {item["check"]: item for item in rows["items"]}
    assert sources.keys() == {"locg", "locg_artwork"}
    assert sources["locg"]["signal"] == "waiting" and sources["locg"]["resume_at"]
    assert sources["locg_artwork"]["signal"] is None
    assert sources["locg_artwork"]["response_time_ms"] == 154.2
    assert (await call("/health/filesystem"))["items"][0]["check"] is None
    assert (await call("/health/indexers"))["items"][0]["subject_key"] == "15"
    await call("/health/unknown", status=404)
    await call("/health/metadata?refresh=true", status=422)


async def test_direct_client_history_uses_only_registered_subject_formats(access, sec_db):
    call, _ = access
    keys = {"direct-provider:23", "artifact-host:generic_https", "artifact-host:mega"}
    async with sec_db.begin() as db:
        for key in (*sorted(keys), "artifact-host:" + PRIVATE):
            db.add(current("download_clients", "connectivity", subject=key, summary=True))
            db.add(HealthCheckResult(**observation("download_clients", "latency", subject=key)))
    checks = await call("/health/download_clients", key="read")
    assert {item["subject_key"] for item in checks["items"]} == keys | {None}
    for key in keys:
        result = await call("/health/download_clients/history?subject_key=" + key)
        assert result["total"] == 1 and result["items"][0]["subject_key"] == key
        result = await call("/health/download_clients?subject_key=" + key)
        assert result["summary"]["subject_key"] == key
    for key in ("artifact-host:custom.example", "direct-provider:abc", "direct-provider:0"):
        await call("/health/download_clients/history?subject_key=" + key, status=422)
    await call("/health/indexers?subject_key=direct-provider:23", status=422)


async def test_current_health_reuses_stale_observation_policy(access, sec_db):
    call, _ = access
    async with sec_db.begin() as db:
        db.add(
            current(
                "download_clients",
                "connectivity",
                summary=True,
                details={
                    "checks": [
                        {
                            "client_type": "direct_provider",
                            "status": "healthy",
                            "observed_at": "2020-01-01T00:00:00Z",
                        }
                    ]
                },
            )
        )
    assert (await call("/health"))["status"] == "unknown"
    assert (await call("/health/download_clients"))["status"] == "unknown"
    async with sec_db.begin() as db:
        db.add(current("database", "connectivity", summary=True, state=HealthStatus.UNHEALTHY))
    assert (await call("/health"))["status"] == "unhealthy"


async def test_history_deduplicates_per_subject_and_per_run_only(access, sec_db):
    call, _ = access
    async with sec_db.begin() as db:
        for run, subject, summary in (
            ("a", None, True),
            ("a", None, False),
            ("b", None, True),
            ("b", "5", False),
            (None, None, True),
        ):
            db.add(
                HealthCheckResult(
                    run_id=run,
                    **observation(
                        "indexers",
                        "indexer_summary" if summary else "latency",
                        subject=subject,
                        summary=summary,
                    ),
                )
            )
    first = await call("/health/indexers/history?limit=1", key="read")
    assert first["total"] == 3 and first["has_more"]
    rest = await call("/health/indexers/history?offset=1")
    rows = first["items"] + rest["items"]
    assert len({r["id"] for r in rows}) == 3
    assert sum(r["is_summary"] for r in rows) == 2
    assert (await call("/health/indexers/history?subject_key=5"))["total"] == 1
    await call("/health/indexers/history?subject_key=unknown", status=422)
    await call("/health/indexers/history?limit=0", status=422)
    await call("/health/other/history", status=404)


async def test_incidents_filter_and_capabilities_are_read_only(access, sec_db):
    call, _ = access
    now = datetime.now(UTC)
    async with sec_db.begin() as db:
        for i, component in enumerate(["system", "system", "metadata", PRIVATE]):
            db.add(
                HealthIncident(
                    component=component,
                    current_key=str(i),
                    check_name=PRIVATE,
                    status=HealthStatus.DEGRADED,
                    first_seen_at=now,
                    last_seen_at=now,
                    resolved_at=now if i == 1 else None,
                    last_message=PRIVATE,
                    last_details_json=PRIVATE,
                    subject_label=PRIVATE,
                )
            )
    result = await call("/health/incidents", key="read")
    assert result["total"] == 3 and result["items"][0]["check"] is None
    assert (await call("/health/incidents?component=system&include_resolved=false"))["total"] == 1
    await call("/health/incidents?component=unknown", status=404)
    ops = (await call("/capabilities", key="read"))["operations"]
    assert len([op for op in ops if "/v2/health" in op or "/v2/system/tasks" in op]) == 7
    await call("/health/refresh", {}, status=405)
    await call("/system/tasks/search_wanted/run", {}, status=404)
    await call("/health/system/history", method="DELETE", status=405)
