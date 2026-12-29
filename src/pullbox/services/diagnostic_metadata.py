"""Read-only, backend-neutral support evidence. Never export whole ORM records."""

from __future__ import annotations

import json
import re
from collections import Counter
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from pullbox.models.character import CharacterOccurrence, LibraryCharacter
from pullbox.models.creator import CreatorCredit, CreatorProfile
from pullbox.models.issue import Issue, IssueAppearance, IssueContent
from pullbox.models.issue_variant import IssueVariant, LibraryFileVariant
from pullbox.models.library import LibraryFile
from pullbox.models.metadata_baseline import (
    IssueMetadataBaseline,
    SeriesMetadataBaseline,
    StoryArcMetadataBaseline,
)
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_series_retry import MetadataSeriesRetry
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.metadata_source_account import MetadataSourceAccount
from pullbox.models.provider_cache import MetadataProviderCacheEntry
from pullbox.models.story_arc import IssueStoryArc, StoryArc, StoryArcExternalIdentity
from pullbox.schemas.metadata_snapshot import MetadataValues
from pullbox.utilities.models import UtilityJob, UtilityJobItem, UtilityJobLog

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

BASELINES = (SeriesMetadataBaseline, IssueMetadataBaseline, StoryArcMetadataBaseline)
IDENTITIES = (SeriesExternalIdentity, IssueExternalIdentity, StoryArcExternalIdentity)
SUMMARY_MODELS = (
    *BASELINES,
    *IDENTITIES,
    StoryArc,
    IssueStoryArc,
    IssueContent,
    IssueAppearance,
    CreatorProfile,
    CreatorCredit,
    LibraryCharacter,
    CharacterOccurrence,
    IssueVariant,
    LibraryFileVariant,
    UtilityJob,
    UtilityJobItem,
    UtilityJobLog,
    MetadataSeriesRetry,
)
BASELINE_LIMIT = 100
ROW_LIMIT = 500
_CODE = re.compile(r"[a-zA-Z][a-zA-Z0-9_.-]{0,79}")


async def provider_status(session: AsyncSession) -> dict[str, object]:
    from pullbox.core.metadata_proxy import locg_enabled
    from pullbox.services.locg_budget import ArtworkLedger, LocgLedger

    config = MetadataSourceConfig
    account = MetadataSourceAccount
    sources = await session.execute(
        select(
            config.source,
            config.enabled,
            config.priority,
            config.domain_priorities,
            config.revision,
            config.last_tested_at,
            config.last_success_at,
            config.last_status,
            account.status.label("account_status"),
            account.retry_at,
        )
        .outerjoin(account, account.source == config.source)
        .order_by(config.priority, config.source)
    )
    retry = MetadataSeriesRetry
    retries = await session.execute(
        select(
            retry.source,
            retry.status,
            func.count().label("count"),
            func.min(retry.retry_at).label("next_retry_at"),
        )
        .group_by(retry.source, retry.status)
        .order_by(retry.source, retry.status)
    )

    locg: dict[str, object] = {"enabled": locg_enabled()}
    entry = MetadataProviderCacheEntry
    for lane, ledger in (("metadata", LocgLedger), ("artwork", ArtworkLedger)):
        payload = await session.scalar(
            select(entry.payload).where(
                entry.provider_name == "locg",
                entry.cache_kind == ledger.kind,
                entry.cache_key == "shared",
            )
        )
        if payload is None:
            locg[lane] = {"recorded": False}
            continue
        try:
            usage = ledger.model.model_validate(payload)
            usage.trim(datetime.now(UTC))
        except ValueError:
            locg[lane] = {"invalid": True}
            continue
        locg[lane] = {
            "recorded": True,
            "held": bool(usage.hold),
            "next_send": usage.next_send,
            "paused_until": usage.paused_until,
            "last_attempt": usage.last_attempt,
            "last_success": usage.last_success,
            "last_status": usage.last_status,
            "total": usage.total,
            "cache_hits": usage.cache_hits,
        }
    return {
        "sources": [dict(r) for r in sources.mappings()],
        "locg": locg,
        "deferred": [dict(r) for r in retries.mappings()],
    }


def _origins(snapshot: str) -> list[dict[str, object]] | None:
    """Keep origin codes and protection flags only, including for old snapshots."""
    try:
        payload = json.loads(snapshot)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("origins", []), list):
        return None
    origins = []
    for raw in payload.get("origins", [])[:256]:
        if not isinstance(raw, dict):
            continue
        origin: dict[str, object] = {}
        for key in ("field", "domain", "source", "copied_from", "pinned_from", "derivation"):
            value = raw.get(key)
            if isinstance(value, str) and _CODE.fullmatch(value):
                origin[key] = value
        if origin.get("field") in MetadataValues.model_fields:
            for key in ("user_override", "provider_managed", "story_title_fallback"):
                if isinstance(raw.get(key), bool):
                    origin[key] = raw[key]
            origins.append(origin)
    return origins


async def collect_decisions(
    session: AsyncSession, evidence: dict[str, object] | None
) -> dict[str, object]:
    """Summarize current committed origins, not proposed changes or a change history."""
    summary: dict[str, object] = {}
    for model in BASELINES:
        table = model.__table__
        target = next(col for col in table.c if col.foreign_keys)
        c = table.c
        query = (
            select(target, c.revision, c.updated_at, c.snapshot_json)
            .order_by(c.updated_at.desc(), c.id.desc())
            .limit(BASELINE_LIMIT)
        )
        counts: Counter[tuple[str, str, str, str, bool]] = Counter()
        records = []
        invalid = 0
        result = await session.stream(query.execution_options(yield_per=10))
        async for entity_id, revision, updated_at, snapshot in result:
            origins = _origins(snapshot)
            if origins is None:
                invalid += 1
            records.append(
                {
                    target.name: entity_id,
                    "revision": revision,
                    "updated_at": updated_at,
                    "origins": origins,
                }
            )
            for origin in origins or []:
                counts[
                    (
                        str(origin["field"]),
                        str(origin.get("source", "unspecified")),
                        str(origin.get("copied_from", "")),
                        str(origin.get("pinned_from", "")),
                        bool(origin.get("user_override")),
                    )
                ] += 1
        summary[model.__tablename__] = {
            "sampled": len(records),
            "unreadable": invalid,
            "fields": [
                {
                    "field": field,
                    "source": source,
                    "copied_from": copied or None,
                    "pinned_from": pinned or None,
                    "user_override": override,
                    "count": amount,
                }
                for (field, source, copied, pinned, override), amount in counts.most_common()
            ],
        }
        if evidence is not None:
            evidence[model.__tablename__] = records
    return summary


async def database_evidence(session: AsyncSession) -> dict[str, object]:
    """Extended only. Do not include URLs, hashes, original XML or ownership evidence blobs."""
    result: dict[str, object] = {}
    for model in IDENTITIES:
        c = model.__table__.c
        fields: list[Any] = [
            c.revision,
            c.verification_state,
            c.evidence_kind,
            c.verified_at,
            c.updated_at,
        ]
        if model is StoryArcExternalIdentity:
            fields.extend((c.story_arc_id, c.source, c.namespace))
        elif model is IssueExternalIdentity:
            fields.extend((c.issue_id, c.identity_namespace))
        else:
            fields.extend((c.series_id, c.identity_namespace))
        rows = await session.execute(
            select(*fields, c.external_id)
            .order_by(c.updated_at.desc(), c.id.desc())
            .limit(ROW_LIMIT)
        )
        result[model.__tablename__] = [
            {
                **row,
                "external_id": row["external_id"]
                if re.fullmatch("[0-9]{1,32}", row["external_id"])
                else None,
            }
            for row in rows.mappings()
        ]
    f = LibraryFile
    files = await session.execute(
        select(
            f.id,
            f.issue_id,
            f.copy_issue_id,
            Issue.series_id,
            f.file_format,
            f.storage_mode,
            f.file_size,
            f.page_count.label("file_page_count"),
            Issue.page_count.label("catalog_page_count"),
            Issue.page_count_milli.label("catalog_page_count_milli"),
            Issue.page_count_uncertain,
            f.file_hash.is_not(None).label("has_checksum"),
            f.has_comicinfo,
            f.updated_at,
        )
        .outerjoin(Issue, Issue.id == func.coalesce(f.issue_id, f.copy_issue_id))
        .order_by(f.updated_at.desc(), f.id.desc())
        .limit(ROW_LIMIT)
    )
    result["library_files"] = [dict(r) for r in files.mappings()]
    return result
