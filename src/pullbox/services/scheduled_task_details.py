"""Read-only System Tasks projection. Never run a provider or mutate a checkpoint."""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_int_setting, load_system_config_values, parse_bool
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.core.scheduler_history import run_history
from pullbox.models import Issue, Series
from pullbox.tasks.metadata_sweep_state import TASK_IDS, load_sweep


async def add_task_details(db: AsyncSession, tasks: list[dict[str, Any]]) -> None:
    by_id = {t["task_id"]: t for t in tasks if t.get("task_id")}
    if not by_id:
        return
    history = await run_history(db, list(by_id))
    for tid, rows in history.items():
        task = by_id[tid]
        task["recent_runs"] = [row.model_dump(mode="json") for row in rows]
        if rows and not task.get("summary") and task.get("last_status") == rows[0].status:
            task["summary"] = rows[0].summary

    if not by_id.keys() & set(TASK_IDS):
        return
    settings = await load_system_config_values(
        db, ("metadata_sync_unmonitored", "metadata_refresh_days", "metadata_scheduled_locg_live")
    )
    days = min(90, max(1, get_int_setting(settings, "metadata_refresh_days", 7)))
    access = (
        "cache first, then live"
        if parse_bool(settings["metadata_scheduled_locg_live"])
        else "cache only"
    )
    for tid in TASK_IDS:
        if tid not in by_id:
            continue
        task = by_id[tid]
        scope = "Monitored series"
        if tid == "refresh_metadata":
            scope += f" due after {days} day" + ("s" if days != 1 else "")
        elif parse_bool(settings["metadata_sync_unmonitored"]):
            scope = "Monitored and unmonitored catalogs"
        task["scope"] = f"{scope}. LOCG: {access if locg_enabled() else 'disabled'}."
        state = await load_sweep(db, tid)
        if not state.started_at:
            continue
        result = state.result()
        if (
            state.held
            or state.active
            or (
                result.completed_at
                and (
                    not task.get("last_execution")
                    or result.completed_at.timestamp()
                    >= datetime.fromisoformat(task["last_execution"]).timestamp()
                )
            )
        ):
            task["last_status"] = result.status
            if result.completed_at:
                task["last_execution"] = result.completed_at.isoformat()
                task["last_duration_seconds"] = result.duration_seconds
        task["summary"] = result.summary
        task["batches"] = state.batches
        task["wait_reason"] = state.wait_reason if state.active else ""
        if state.active:
            task["elapsed"] = result.duration_seconds
            if state.retry_at and not task.get("resume_at"):
                task["resume_at"] = datetime.fromtimestamp(state.retry_at, UTC).isoformat()
        if not state.exceptions:
            continue
        series = dict(
            (
                await db.execute(
                    select(Series.id, Series.title).where(
                        Series.id.in_({e.series_id for e in state.exceptions})
                    )
                )
            )
            .tuples()
            .all()
        )
        issues = {
            iid: (sid, number)
            for iid, sid, number in await db.execute(
                select(Issue.id, Issue.series_id, Issue.issue_number_text).where(
                    Issue.id.in_([e.issue_id for e in state.exceptions if e.issue_id])
                )
            )
        }
        exceptions = []
        for entry in state.exceptions:
            title = series.get(entry.series_id)
            if not title:
                continue
            url = f"/series/{entry.series_id}"
            issue = issues.get(entry.issue_id) if entry.issue_id else None
            if issue and issue[0] == entry.series_id:
                title += f" #{issue[1]}"
                url = f"/issues/{entry.issue_id}"
            exceptions.append({"title": title, "url": url, "reason": entry.reason})
        task["exceptions"] = exceptions
        task["omitted"] = state.omitted
