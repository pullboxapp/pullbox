"""Preview character and creator profiles offline and bind each confirmed run."""

import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.featured_names import resource_id
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import CreatorProfile, LibraryCharacter, Series
from pullbox.models.metadata_source_account import MetadataSourceAccount
from pullbox.schemas.metadata_sources import SourceCapability, SourceStatus
from pullbox.services import creator_profiles
from pullbox.services.character_profiles import metron_cast, metron_registry
from pullbox.services.gcd_local_activation import mounted_catalog_checksum
from pullbox.services.metadata_account_admission import account_key
from pullbox.services.metadata_enrichment import PAGE_SIZE
from pullbox.services.metadata_sources import read_source_policies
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
    refresh: bool = False
    token: str | None = None
    creator_source: str | None = None
    checksum: str | None = None

    @property
    def pending(self) -> int:
        return self.cached if self.refresh else self.missing

    @property
    def pages(self) -> int:
        return (self.pending + PAGE_SIZE - 1) // PAGE_SIZE


def _signer(creators: bool = False) -> URLSafeTimedSerializer:
    salt = "creator-profiles-v1" if creators else "character-profiles-v1"
    return URLSafeTimedSerializer(get_application_secret(), salt=salt)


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


async def _selection(
    db: AsyncSession,
    series_id: int | None,
    page: int | None,
    *,
    refresh: bool,
    creator_source: str | None = None,
) -> ProfilePreview:
    title = "Entire library"
    if series_id is not None:
        series = await db.get(Series, series_id)
        if not series:
            raise ValueError("Series not found")
        title = series.title + (f" ({series.year_start})" if series.year_start else "")
    checksum = None
    if creator_source == "gcd_local":
        policy = next(
            (
                p
                for p in await read_source_policies(db)
                if p.source == MetadataSource.GCD_LOCAL and p.enabled and not p.configuration_status
            ),
            None,
        )
        checksum = await mounted_catalog_checksum(db) if policy else None
        revision, blocked = (
            (policy.revision, None)
            if policy and checksum
            else (0, "Enable and revalidate GCD Local before fetching profiles.")
        )
    else:
        revision, blocked = await _availability(db)
    person = CreatorProfile if creator_source else LibraryCharacter
    people: Select[CreatorProfile] | Select[LibraryCharacter]
    if creator_source:
        if refresh or creator_source not in ("metron_api", "gcd_local"):
            raise ValueError("Invalid creator profile source")
        people = creator_profiles.verified(series_id).where(
            CreatorProfile.namespace == MetadataSource(creator_source).identity_namespace.value
        )
    else:
        people = metron_cast(series_id)
    query = (
        people.with_only_columns(person.id, person.external_id, person.name, person.checked_at)
        .distinct()
        .order_by(person.name, person.id)
        .execution_options(yield_per=250)
    )
    digest = hashlib.sha256(title.encode())
    if creator_source:
        digest.update(json.dumps([creator_source, checksum]).encode())
    targets = []
    cached = missing = 0
    async for cid, key, name, checked_at in await db.stream(query):
        if not resource_id(key):
            continue
        if checked_at is not None:
            cached += 1
        else:
            missing += 1
        if (checked_at is not None) != refresh:
            continue
        target = {"id": cid, "external_id": key, "label": name}
        if checked_at is not None:
            target["checked_at"] = checked_at.isoformat()
        digest.update(json.dumps(target, sort_keys=True).encode())
        # Keep only the visible page in memory until the operator confirms the run.
        if page is None or ((cached if refresh else missing) - 1) // PAGE_SIZE == page - 1:
            targets.append(target)
    return ProfilePreview(
        title,
        series_id,
        revision,
        cached,
        missing,
        targets,
        blocked,
        digest.hexdigest(),
        refresh,
        creator_source=creator_source,
        checksum=checksum,
    )


async def preview(
    db: AsyncSession,
    series_id: int | None,
    owner: int,
    page: int = 1,
    *,
    refresh: bool = False,
    creator_source: str | None = None,
) -> ProfilePreview:
    plan = await _selection(db, series_id, page, refresh=refresh, creator_source=creator_source)
    if plan.pending and not plan.blocked and page <= plan.pages:
        plan.token = _signer(bool(creator_source)).dumps(
            [
                owner,
                series_id,
                plan.revision,
                plan.digest,
                creator_source or refresh,
                secrets.token_hex(8),
            ]
        )
    return plan


async def queue(
    db: AsyncSession,
    manager: JobQueueManager,
    owner: int,
    name: str,
    token: str,
    *,
    creators: bool = False,
) -> UtilityJob:
    try:
        user, series_id, revision, digest, action, _ = _signer(creators).loads(token, max_age=900)
    except (BadSignature, ValueError) as exc:
        raise ValueError("Invalid profile preview") from exc
    if user != owner:
        raise ValueError("Invalid profile preview")
    job_id = hashlib.sha256(f"character-profiles:{token}".encode()).hexdigest()[:32]
    existing = await db.get(UtilityJob, job_id)
    if existing:
        return existing
    refresh = False if creators else action
    plan = await _selection(
        db, series_id, None, refresh=refresh, creator_source=action if creators else None
    )
    if plan.blocked or not plan.targets or plan.revision != revision or plan.digest != digest:
        raise ValueError("Profile selection changed")
    label = (
        "Creator profiles"
        if creators
        else "Refresh character profiles"
        if refresh
        else "Character profiles"
    )
    return await manager.create_job(
        db,
        JobType.METADATA_ENRICHMENT,
        f"{label}: {plan.title}",
        {
            "mode": "apply",
            **(
                {"creator_profiles": action, "catalog_checksum": plan.checksum}
                if creators
                else {"character_profiles": True}
            ),
            "refresh_profiles": refresh,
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
