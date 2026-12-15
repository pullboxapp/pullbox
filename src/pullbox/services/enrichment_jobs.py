"""Server-owned enrichment selections and expiring confirmation of completed previews."""

import hashlib
import json
from typing import Any

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services.metadata_enrichment import (
    ALL_FIELDS,
    PAGE_SIZE,
    EnrichmentCatalog,
    EnrichmentFields,
)
from pullbox.services.metadata_sources import read_source_policies
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem

MAX_SELECTED_ISSUES = 100


async def linked_issue_counts(
    db: AsyncSession, series_ids: list[int], *, owned_only: bool
) -> dict[int, dict[str, int]]:
    """Count verified issue/parent pairs for the visible search page, without opening catalogs."""
    if not series_ids:
        return {}
    enabled = {
        policy.identity_namespace
        for policy in await read_source_policies(db)
        if policy.source in EnrichmentCatalog.ALL.sources and policy.enabled
    }
    if not enabled:
        return {}

    namespace = IssueExternalIdentity.identity_namespace
    # A dual-linked issue counts once in the combined estimate, not once per catalog.
    query = (
        select(
            Issue.series_id,
            func.count(Issue.id.distinct()),
            func.count().filter(namespace == IdentityNamespace.COMICVINE),
            func.count().filter(namespace == IdentityNamespace.GCD),
        )
        .select_from(Issue)
        .join(IssueExternalIdentity, IssueExternalIdentity.issue_id == Issue.id)
        .join(
            SeriesExternalIdentity,
            and_(
                SeriesExternalIdentity.series_id == Issue.series_id,
                SeriesExternalIdentity.identity_namespace == namespace,
            ),
        )
        .where(
            Issue.series_id.in_(series_ids),
            namespace.in_(enabled),
            IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
            SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
        .group_by(Issue.series_id)
    )
    if owned_only:
        query = query.where(Issue.status == IssueStatus.OWNED)
    return {
        sid: {"all": combined, "comicvine_local": cv, "gcd_local": gcd}
        for sid, combined, cv, gcd in await db.execute(query)
    }


async def queue_preview(
    db: AsyncSession,
    manager: JobQueueManager,
    series_id: int,
    owner: int,
    name: str,
    *,
    issue_ids: list[int] | None = None,
    owned_only: bool = False,
    fields: EnrichmentFields = ALL_FIELDS,
    catalog: EnrichmentCatalog = EnrichmentCatalog.ALL,
) -> UtilityJob | None:
    series = await db.get(Series, series_id)
    if not series:
        raise ValueError("This series is no longer in the library.")
    query = (
        select(Issue.id, Issue.issue_number_text, Issue.issue_number)
        .where(Issue.series_id == series_id)
        .order_by(Issue.issue_number, Issue.issue_number_text, Issue.id)
    )
    if owned_only:
        query = query.where(Issue.status == IssueStatus.OWNED)
    if issue_ids is not None:
        if (
            not 1 <= len(issue_ids) <= MAX_SELECTED_ISSUES
            or len(set(issue_ids)) != len(issue_ids)
            or any(not 0 < pk < 2**63 for pk in issue_ids)
        ):
            raise ValueError("Invalid issue selection.")
        query = query.where(Issue.id.in_(issue_ids))
    issues = await db.execute(query)
    targets = [{"id": pk, "label": f"#{number or numeric}"} for pk, number, numeric in issues]
    label = "Preview owned issues" if owned_only else "Preview metadata"
    if issue_ids is not None:
        if len(targets) != len(issue_ids):
            raise ValueError("Some issues are no longer in this selection.")
        label = "Preview selected issues"
    elif not owned_only and fields.includes_series:
        # Series changes must not invalidate the parent evidence for the remaining issues.
        targets.append({"id": 0, "label": "Series"})
    elif not targets:
        return None
    return await manager.create_job(
        db,
        JobType.METADATA_ENRICHMENT,
        f"{label}: {series.title}",
        {
            "mode": "preview",
            "owner": owner,
            "series_id": series_id,
            "title": series.title,
            "owned_only": owned_only,
            "groups": fields.value,
            "catalog": catalog.value,
            "targets": targets,
            # Apply narrows targets to proposals. Preview again needs the original selection.
            "selected_ids": [t["id"] for t in targets] if issue_ids is not None else [],
        },
        name,
    )


async def owned_job(db: AsyncSession, job_id: str, owner: int) -> UtilityJob | None:
    job = await db.get(UtilityJob, job_id)
    if (
        job
        and job.job_type == JobType.METADATA_ENRICHMENT
        and json.loads(job.config)["owner"] == owner
    ):
        return job
    return None


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="metadata-enrichment-whole-v1")


def _apply_id(job: UtilityJob) -> str:
    return hashlib.sha256(f"apply-enrichment:{job.id}".encode()).hexdigest()[:32]


async def _review(db: AsyncSession, job: UtilityJob) -> tuple[list[dict[str, Any]], int, str]:
    # Stream display data; only stable target IDs and digests travel into Apply.
    targets = []
    count = 0
    evidence = hashlib.sha256(job.config.encode())
    rows = await db.stream_scalars(
        select(UtilityJobItem.after_state)
        .where(UtilityJobItem.job_id == job.id, UtilityJobItem.state == ItemState.COMPLETED)
        .order_by(UtilityJobItem.item_index)
    )
    async for raw in rows:
        if not raw:
            continue
        row = json.loads(raw)
        evidence.update(raw.encode())
        count += len(row["proposals"])
        targets.append(
            {"id": row["target"], "label": row["label"], "fingerprint": row["fingerprint"]}
        )
    return targets, count, evidence.hexdigest()


async def queue_apply(
    db: AsyncSession, manager: JobQueueManager, job: UtilityJob, token: str, name: str
) -> UtilityJob:
    config = json.loads(job.config)
    if config["mode"] != "preview" or job.state != JobState.COMPLETED:
        raise ValueError("Review a completed preview first.")
    targets, count, digest = await _review(db, job)
    try:
        proof = _signer().loads(token, max_age=900)
    except BadSignature:
        proof = None
    if not count or proof != [job.id, config["owner"], digest]:
        raise ValueError("The preview expired or changed. Reload it before applying.")
    key = _apply_id(job)
    existing = await db.get(UtilityJob, key)
    if existing:
        return existing
    label = "Enrich owned issues" if config.get("owned_only") else "Enrich metadata"
    if config.get("selected_ids"):
        label = "Enrich selected issues"
    return await manager.create_job(
        db,
        JobType.METADATA_ENRICHMENT,
        f"{label}: {config['title']}",
        {**config, "mode": "apply", "targets": targets, "preview_id": job.id},
        name,
        job_id=key,
    )


async def job_view(db: AsyncSession, job: UtilityJob, page: int) -> dict[str, Any]:
    config = json.loads(job.config)
    applying = config["mode"] == "apply"
    total = len(config["targets"])
    done = (job.completed_items or 0) + (job.skipped_items or 0) + (job.failed_items or 0)
    token = None
    applied_id = None
    apply_records = 0
    count = 0
    records = []
    if job.is_terminal:
        targets, count, digest = await _review(db, job)
        if not applying and targets and job.state == JobState.COMPLETED:
            if await db.get(UtilityJob, _apply_id(job)):
                applied_id = _apply_id(job)
            else:
                apply_records = len(targets)
                token = _signer().dumps([job.id, config["owner"], digest])
        items = await db.scalars(
            select(UtilityJobItem)
            .where(UtilityJobItem.job_id == job.id)
            .order_by(UtilityJobItem.item_index)
            .offset((page - 1) * PAGE_SIZE)
            .limit(PAGE_SIZE)
        )
        for item in items:
            if item.state in (ItemState.COMPLETED, ItemState.SKIPPED) and item.after_state:
                records.append(json.loads(item.after_state))
            else:
                records.append(
                    {
                        "label": config["targets"][item.item_index]["label"],
                        "notice": "Could not finish this record. Preview again."
                        if item.state == ItemState.FAILED
                        else "Not processed.",
                    }
                )
    return {
        "job": job,
        "applying": applying,
        "title": config["title"],
        "owned_only": config.get("owned_only", False),
        "selected_ids": config.get("selected_ids", []),
        "fields": EnrichmentFields.parse(config.get("groups", "all")),
        "catalog": EnrichmentCatalog(config.get("catalog", "all")),
        "series_id": config["series_id"],
        "total": total,
        "apply_records": apply_records,
        "done": done,
        "count": count,
        "page": page,
        "has_next": page * PAGE_SIZE < total,
        "records": records,
        "preview_token": token,
        "applied_id": applied_id,
    }
