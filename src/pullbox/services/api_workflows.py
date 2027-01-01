"""Key-bound access to the existing metadata utilities and their signed receipts."""

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import NotFoundError
from pullbox.schemas.api_metadata import (
    MetadataPage,
    MetadataRun,
    ReconciliationRow,
    RefreshPreview,
    RefreshReport,
    RefreshRow,
    ReviewPage,
    SynchronizationRow,
    Workflow,
)
from pullbox.services import enrichment_jobs as refresh
from pullbox.services import library_sync as sync
from pullbox.services import metadata_conflicts as reconcile
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.metadata_enrichment import PAGE_SIZE, EnrichmentFields
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobState, JobType, UtilityJob


def actor(key: ApiPrincipal) -> str:
    return f"API v2: user {key.user_id}, key {key.key_id}"


def bind(job: UtilityJob, key: ApiPrincipal) -> UtilityJob:
    """Bind new previews only. Refresh apply inherits its preview's configuration."""
    config = json.loads(job.config)
    config["api_v2_key_id"] = key.key_id
    job.config = json.dumps(config)
    return job


def _workflow(job: UtilityJob, config: dict[str, Any]) -> Workflow | None:
    if job.job_type == JobType.FILE_METADATA and config.get("library_sync"):
        return "synchronize"
    if job.job_type == JobType.METADATA_ENRICHMENT:
        if config.get("preview_kind") == sync.SYNC.kind:
            return "synchronize"
        if config.get("preview_kind") == reconcile.CONFLICTS.kind:
            return "reconcile"
        if config.get("refresh_mode") and config.get("mode") in {"preview", "apply"}:
            return "refresh"
    return None


def _bound(config: dict[str, Any], key: ApiPrincipal) -> bool:
    owner = config.get("owner", config.get("preview_owner"))
    issuer = config.get("api_v2_key_id")
    return (
        type(issuer) is int and issuer == key.key_id and type(owner) is int and owner == key.user_id
    )


async def owned_workflows(
    db: AsyncSession, key: ApiPrincipal, jobs: list[UtilityJob], *, lock: bool = False
) -> dict[str, Workflow]:
    """Use the same ownership checks for a page of controls and a single result."""
    result: dict[str, Workflow] = {}
    writers: dict[str, str] = {}
    for job in jobs:
        if job.created_by != actor(key):
            continue
        try:
            config = json.loads(job.config)
        except ValueError:
            continue
        if not isinstance(config, dict) or not (workflow := _workflow(job, config)):
            continue
        if job.job_type == JobType.FILE_METADATA:
            # File writers inherit the key from the approved preview, not a
            # client-supplied field in the executor's restricted configuration.
            source = config.get("preview_id")
            owner = config.get("owner")
            if type(owner) is int and owner == key.user_id and isinstance(source, str):
                writers[job.id] = source
        elif _bound(config, key):
            result[job.id] = workflow
    if writers:
        query = sync.SYNC.owned_query(key.user_id).where(
            UtilityJob.id.in_(set(writers.values())), UtilityJob.created_by == actor(key)
        )
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        valid = {p.id for p in await db.scalars(query) if _bound(json.loads(p.config), key)}
        for job_id, source in writers.items():
            if source in valid:
                result[job_id] = "synchronize"
    return result


async def owned(
    db: AsyncSession, key: ApiPrincipal, workflow: Workflow, run: str, *, lock: bool = False
) -> UtilityJob:
    job = await db.get(UtilityJob, run, with_for_update=lock, populate_existing=lock)
    if job and (await owned_workflows(db, key, [job], lock=lock)).get(run) == workflow:
        return job
    raise NotFoundError("MetadataRun", run)


def summary(job: UtilityJob, workflow: Workflow) -> MetadataRun:
    config = json.loads(job.config)
    return MetadataRun(
        id=job.id,
        workflow=workflow,
        operation="apply"
        if job.job_type == JobType.FILE_METADATA or config.get("mode") == "apply"
        else "preview",
        state=JobState(job.state),
        total=job.total_items or len(config.get("targets", config.get("library_sync", ()))),
        completed=job.completed_items or 0,
        failed=job.failed_items or 0,
        skipped=job.skipped_items or 0,
        progress_pct=job.progress_pct,
        created_at=job.created_at,
        started_at=job.started_at,
        completed_at=job.completed_at,
    )


async def start_refresh(
    db: AsyncSession, mgr: JobQueueManager, key: ApiPrincipal, body: RefreshPreview
) -> UtilityJob:
    fields = EnrichmentFields.parse(",".join(body.groups) if body.groups else "all", mode=body.mode)
    if body.series_id:
        job = await refresh.queue_preview(
            db,
            mgr,
            body.series_id,
            key.user_id,
            actor(key),
            issue_ids=body.issue_ids,
            owned_only=body.owned_only,
            fields=fields,
            catalog=body.catalog,
            online_source=body.online_source or "",
        )
    else:
        job = await refresh.queue_collection_preview(
            db,
            mgr,
            body.publisher_id,
            key.user_id,
            actor(key),
            owned_only=body.owned_only,
            fields=fields,
            catalog=body.catalog,
        )
    if not job:
        raise ValueError("No matching records.")
    return bind(job, key)


async def refresh_report(
    db: AsyncSession, job: UtilityJob, page: int, result: refresh.ResultFilter
) -> RefreshReport:
    view = await refresh.job_view(db, job, page, result)
    count = view["result_counts"][result]
    items = [
        RefreshRow.model_validate({**row, "issue_id": row["library_target"] or None})
        for row in view["records"]
    ]
    return RefreshReport(
        job=summary(job, "refresh"),
        mode=view["fields"].mode,
        groups=list(view["fields"].keys),
        catalog=view["catalog"],
        counts=dict(view["result_counts"]),
        page=page,
        page_size=PAGE_SIZE,
        total=count,
        has_more=page < view["total_pages"],
        confirmation=view["preview_token"],
        applied_id=view["applied_id"],
        items=items,
    )


def _target(row: dict[str, Any]) -> dict[str, Any]:
    target = row["target"]
    return {
        **row,
        "series_id": -target if target < 0 else row.get("series_id"),
        "issue_id": target if target > 0 else None,
    }


async def review_report(
    db: AsyncSession, key: ApiPrincipal, job: UtilityJob, query: ReviewPage
) -> MetadataPage[ReconciliationRow]:
    snapshot = await reconcile.open_page(
        db, key.user_id, job.id, page=query.page, result=query.result
    )
    rows = [ReconciliationRow.model_validate(_target(r)) for r in reconcile.receipts(snapshot)]
    return MetadataPage[ReconciliationRow](
        job=summary(job, "reconcile"),
        page=query.page,
        page_size=reconcile.PAGE_SIZE,
        total=snapshot.total,
        has_more=query.page * reconcile.PAGE_SIZE < snapshot.total,
        confirmation=snapshot.confirmation() if any(row.choices for row in rows) else None,
        items=rows,
    )


async def sync_report(
    db: AsyncSession, key: ApiPrincipal, job: UtilityJob, query: ReviewPage
) -> MetadataPage[SynchronizationRow]:
    status = summary(job, "synchronize")
    if job.job_type == JobType.FILE_METADATA:
        return MetadataPage[SynchronizationRow](
            job=status,
            page=query.page,
            page_size=sync.PAGE_SIZE,
            total=0,
            has_more=False,
            confirmation=None,
            items=[],
        )
    snapshot = await sync.open_page(db, key.user_id, job.id, page=query.page, result=query.result)
    receipts, _ = await sync.results(db, snapshot)
    rows = [SynchronizationRow.model_validate(_target(r)) for r in receipts]
    return MetadataPage[SynchronizationRow](
        job=status,
        page=query.page,
        page_size=sync.PAGE_SIZE,
        total=snapshot.total,
        has_more=query.page * sync.PAGE_SIZE < snapshot.total,
        confirmation=snapshot.confirmation()
        if any(row.ready and not row.applied for row in rows)
        else None,
        items=rows,
    )
