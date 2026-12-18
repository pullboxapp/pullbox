"""Preview verified Metron profiles offline and freeze only confirmed cache misses."""

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.featured_names import resource_id
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import LibraryCharacter, Series
from pullbox.models.metadata_source_account import MetadataSourceAccount
from pullbox.schemas.metadata_sources import SourceCapability, SourceStatus
from pullbox.services.character_profiles import metron_cast, metron_registry
from pullbox.services.metadata_account_admission import account_key
from pullbox.services.metadata_enrichment import PAGE_SIZE
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType, UtilityJob

_METRON = MetadataSource.METRON_API


@dataclass
class ProfilePreview:
    title: str
    series_id: int | None
    revision: int
    cached: int
    missing: int
    targets: list[dict[str, Any]]
    blocked: str | None
    digest: str
    token: str | None = None

    @property
    def pages(self) -> int:
        return (self.missing + PAGE_SIZE - 1) // PAGE_SIZE


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="character-profiles-v1")


async def _availability(db: AsyncSession) -> tuple[int, str | None]:
    reader = await metron_registry(db)
    if reader.source_availability(_METRON, SourceCapability.ISSUE_DETAILS) is not None:
        return 0, "Enable Metron and check your token before fetching profiles."
    runtime = reader.runtime[_METRON]
    account = await db.scalar(
        select(MetadataSourceAccount).where(
            MetadataSourceAccount.source == _METRON.value,
            MetadataSourceAccount.account_key == account_key(runtime),
        )
    )
    if account and account.status == SourceStatus.AUTHENTICATION_FAILED:
        return 0, "Metron rejected the saved credentials. Check your token."
    if account and account.retry_at and account.retry_at > datetime.now(UTC):
        return 0, "Metron lookups are paused. Check availability before trying again."
    return runtime.policy.revision, None


async def _selection(db: AsyncSession, series_id: int | None, page: int | None) -> ProfilePreview:
    title = "Entire library"
    if series_id is not None:
        series = await db.get(Series, series_id)
        if not series:
            raise ValueError("Series not found")
        title = series.title + (f" ({series.year_start})" if series.year_start else "")
    revision, blocked = await _availability(db)
    person = LibraryCharacter
    query = (
        metron_cast(series_id)
        .with_only_columns(person.id, person.external_id, person.name, person.checked_at)
        .distinct()
        .order_by(person.name, person.id)
        .execution_options(yield_per=250)
    )
    digest = hashlib.sha256(title.encode())
    targets = []
    cached = missing = 0
    async for cid, key, name, checked_at in await db.stream(query):
        if not resource_id(key):
            continue
        if checked_at:
            cached += 1
            continue
        digest.update(json.dumps([cid, key, name]).encode())
        # Keep only the visible page in memory until the operator confirms the run.
        if page is None or missing // PAGE_SIZE == page - 1:
            targets.append({"id": cid, "external_id": key, "label": name})
        missing += 1
    return ProfilePreview(
        title, series_id, revision, cached, missing, targets, blocked, digest.hexdigest()
    )


async def preview(
    db: AsyncSession, series_id: int | None, owner: int, page: int = 1
) -> ProfilePreview:
    plan = await _selection(db, series_id, page)
    if plan.missing and not plan.blocked and page <= plan.pages:
        plan.token = _signer().dumps(
            [owner, series_id, plan.revision, plan.digest, secrets.token_hex(8)]
        )
    return plan


async def queue(
    db: AsyncSession, manager: JobQueueManager, owner: int, name: str, token: str
) -> UtilityJob:
    try:
        user, series_id, revision, digest, _ = _signer().loads(token, max_age=900)
    except BadSignature as exc:
        raise ValueError("Invalid profile preview") from exc
    if user != owner:
        raise ValueError("Invalid profile preview")
    job_id = hashlib.sha256(f"character-profiles:{token}".encode()).hexdigest()[:32]
    existing = await db.get(UtilityJob, job_id)
    if existing:
        return existing
    plan = await _selection(db, series_id, None)
    if plan.blocked or not plan.targets or plan.revision != revision or plan.digest != digest:
        raise ValueError("Profile selection changed")
    return await manager.create_job(
        db,
        JobType.METADATA_ENRICHMENT,
        f"Character profiles: {plan.title}",
        {
            "mode": "apply",
            "character_profiles": True,
            "owner": owner,
            "series_id": series_id,
            "whole_library": series_id is None,
            "title": plan.title,
            "profile_revision": revision,
            "targets": plan.targets,
        },
        name,
        job_id=job_id,
    )
