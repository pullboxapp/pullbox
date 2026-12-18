"""Discover missing verified issue credits independently of editable metadata fields."""

import hashlib
import json
import secrets
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.issue_numbers import format_issue_number, normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.models import CharacterOccurrence, ContentAppearance, Issue, IssueContent, Series
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.schemas.metadata_sources import (
    IndexedContent,
    MetadataFetch,
    ProviderIssueRead,
    SourceCapability,
    SourceStatus,
)
from pullbox.services import locg_cache
from pullbox.services.character_registry import index_issue_cast, index_stories, issue_credits
from pullbox.services.editor_observations import Binding
from pullbox.services.gcd_unnumbered import is_gcd_unnumbered, recheck_standalone_issue
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_enrichment import PAGE_SIZE, cached_policies, locg_cache_enabled
from pullbox.services.metadata_issue_collection import matches_issue
from pullbox.services.metadata_issue_contents import save_index
from pullbox.services.metadata_read_cache import (
    cached_issue_details,
    retained_detail,
    source_read_cache,
)
from pullbox.services.metadata_sources import load_source_runtime, read_source_policies
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobType, UtilityJob

type DiscoverySource = Literal["cached", "metron_api", "comicvine_api", "gcd_local"]
_API = (MetadataSource.METRON_API, MetadataSource.COMICVINE_API)
_GCD = MetadataSource.GCD_LOCAL
_LABELS = {
    "metron_api": "Metron",
    "comicvine_api": "Comic Vine",
    "gcd_local": "GCD Local",
    "locg": "LOCG",
}


@dataclass(frozen=True)
class _Link:
    id: int
    series_id: int
    title: str
    number: str
    source: str
    revision: int
    external_id: str
    parent: str
    binding: Binding

    def target(self, mode: str, proof: str = "") -> dict[str, Any]:
        return {
            **asdict(self),
            "mode": mode,
            "proof": proof,
            "label": f"{self.title} #{self.number} · {_LABELS[self.source]}",
        }


@dataclass
class DiscoveryPreview:
    title: str
    series_id: int | None
    source: DiscoverySource
    targets: list[dict[str, Any]]
    digest: str = ""
    missing: int = 0
    online: int = 0
    token: str | None = None

    @property
    def pages(self) -> int:
        return (self.missing + PAGE_SIZE - 1) // PAGE_SIZE


async def _sources(db: AsyncSession) -> dict[str, int]:
    policies = await read_source_policies(db)
    sources = {p.source.value: p.revision for p in cached_policies(policies) if p.source in _API}
    for policy in policies:
        if policy.source == _GCD and policy.enabled and not policy.configuration_status:
            sources[_GCD.value] = policy.revision
    if locg_cache_enabled() and locg_enabled():
        sources["locg"] = 0
    return sources


async def options(db: AsyncSession) -> dict[str, str]:
    sources = await _sources(db)
    return {
        "cached": "Saved and cached",
        **{s: _LABELS[s] for s in (_GCD.value, *[a.value for a in _API]) if s in sources},
    }


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _query() -> Select[*tuple[Any, ...]]:
    indexed = (
        select(CharacterOccurrence.id)
        .where(
            CharacterOccurrence.identity_id == Link.id, CharacterOccurrence.parent_id == Parent.id
        )
        .exists()
    )
    return (
        select(
            Issue.id,
            Issue.series_id,
            Series.title,
            Issue.issue_number,
            Issue.issue_number_text,
            Link.identity_namespace,
            Link.external_id,
            Parent.external_id,
            Link.id,
            Link.revision,
            Parent.id,
            Parent.revision,
        )
        .select_from(Issue)
        .join(Series, Series.id == Issue.series_id)
        .join(Link, Link.issue_id == Issue.id)
        .join(
            Parent,
            (Parent.series_id == Issue.series_id)
            & (Parent.identity_namespace == Link.identity_namespace),
        )
        .where(
            Link.verification_state == "verified", Parent.verification_state == "verified", ~indexed
        )
    )


def _link(row: Any, sources: dict[str, int]) -> _Link | None:
    iid, sid, title, num, text, ns, key, parent, lid, rev, pid, prev = row
    source = {
        IdentityNamespace.METRON: "metron_api",
        IdentityNamespace.COMICVINE: "comicvine_api",
        IdentityNamespace.GCD: "gcd_local",
        IdentityNamespace.LOCG: "locg",
    }.get(ns)
    if not source or source not in sources:
        return None
    return _Link(
        iid,
        sid,
        title,
        text or format_issue_number(num),
        source,
        sources[source],
        key,
        parent,
        Binding(lid, rev, pid, prev),
    )


async def _saved_stories(db: AsyncSession, rows: list[_Link]) -> set[tuple[int, str, str, str]]:
    ids = [r.id for r in rows if r.source in ("locg", "gcd_local")]
    if not ids:
        return set()
    c = IssueContent
    return {
        (issue, source, key, parent)
        for issue, source, key, parent in await db.execute(
            select(c.issue_id, c.source, c.issue_external_id, c.series_external_id)
            .join(ContentAppearance, ContentAppearance.content_id == c.id)
            .where(
                c.issue_id.in_(ids),
                ContentAppearance.kind == "characters",
                ContentAppearance.resource_external_id.is_not(None),
            )
            .distinct()
        )
    }


async def _locg(db: AsyncSession, rows: list[_Link]) -> dict[int, tuple[IndexedContent, ...]]:
    groups: dict[int, list[_Link]] = defaultdict(list)
    for r in rows:
        if r.source == "locg" and r.parent.isdecimal():
            groups[int(r.parent)].append(r)
    result: dict[int, tuple[IndexedContent, ...]] = {}
    for parent, group in groups.items():
        hits = await locg_cache.peek_details(
            db, parent, {r.external_id: (r.number, r.binding) for r in group}, datetime.now(UTC)
        )
        for r in group:
            hit = hits.get(r.external_id)
            if hit and any(a.kind == "characters" for c in hit[1].contents for a in c.appearances):
                result[r.id] = hit[1].contents
    return result


def _cast_proof(row: _Link, detail: ProviderIssueRead) -> str | None:
    pairs = issue_credits(detail)
    if (
        not pairs
        or row.parent != detail.series_external_id
        or row.external_id != detail.external_id
    ):
        return None
    try:
        if normalize_issue_number_text(detail.issue_number_text) != row.number:
            return None
    except ValueError:
        return None
    return _digest(pairs)


async def _batch(
    db: AsyncSession, rows: list[_Link], source: DiscoverySource
) -> list[dict[str, Any]]:
    saved = await _saved_stories(db, rows)
    stories = await _locg(db, rows)
    cached: dict[tuple[str, str], ProviderIssueRead] = {}
    for api in _API:
        items = [r for r in rows if r.source == api]
        if items:
            async for hit in cached_issue_details(
                db, api, items[0].revision, {r.external_id for r in items}
            ):
                cached[api.value, hit.external_id] = hit
    targets = []
    for row in rows:
        if (row.id, row.source, row.external_id, row.parent) in saved:
            targets.append(row.target("saved"))
        elif row.source == "locg":
            if entries := stories.get(row.id):
                targets.append(row.target("cache", _story_proof(entries)))
        elif row.source == _GCD:
            if source == _GCD:
                targets.append(row.target("local"))
        elif cached_detail := cached.get((row.source, row.external_id)):
            if proof := _cast_proof(row, cached_detail):
                targets.append(row.target("cache", proof))
        elif source == row.source:
            targets.append(row.target("online"))
    return targets


def _story_proof(entries: tuple[IndexedContent, ...]) -> str:
    return _digest([entry.model_dump(mode="json") for entry in entries])


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="character-appearances-v1")


async def preview(
    db: AsyncSession,
    series_id: int | None,
    owner: int,
    page: int | None = 1,
    source: DiscoverySource = "cached",
) -> DiscoveryPreview:
    title = "Entire library"
    if series_id is not None:
        series = await db.get(Series, series_id)
        if not series:
            raise ValueError("Series not found")
        title = series.title
    sources = await _sources(db)
    plan = DiscoveryPreview(title, series_id, source, [])
    query = _query().order_by(Issue.series_id, Issue.issue_number, Issue.id, Link.id)
    if series_id is not None:
        query = query.where(Issue.series_id == series_id)
    if source != "cached":
        query = query.where(Link.identity_namespace == MetadataSource(source).identity_namespace)
    digest = hashlib.sha256()
    stream = await db.stream(query.execution_options(yield_per=200))
    async for batch in stream.partitions(200):
        rows = [r for row in batch if (r := _link(row, sources))]
        for target in await _batch(db, rows, source):
            digest.update(_digest(target).encode())
            if page is None or plan.missing // PAGE_SIZE == page - 1:
                plan.targets.append(target)
            plan.missing += 1
            plan.online += int(target["mode"] == "online")
    plan.digest = digest.hexdigest()
    if page is not None and plan.targets:
        plan.token = _signer().dumps([owner, series_id, source, plan.digest, secrets.token_hex(8)])
    return plan


async def queue(
    db: AsyncSession, manager: JobQueueManager, owner: int, name: str, token: str
) -> UtilityJob:
    try:
        user, sid, source, digest, _ = _signer().loads(token, max_age=900)
    except BadSignature as exc:
        raise ValueError("Invalid appearance preview") from exc
    if user != owner:
        raise ValueError("Invalid appearance preview")
    key = hashlib.sha256(f"character-appearances:{token}".encode()).hexdigest()[:32]
    existing = await db.get(UtilityJob, key)
    if existing:
        return existing
    plan = await preview(db, sid, owner, None, source)
    if not plan.targets or plan.digest != digest:
        raise ValueError("The reviewed selection changed")
    return await manager.create_job(
        db,
        JobType.METADATA_ENRICHMENT,
        f"Character appearances: {plan.title}",
        {
            "mode": "apply",
            "character_appearances": source,
            "owner": owner,
            "series_id": sid,
            "whole_library": sid is None,
            "title": plan.title,
            "targets": plan.targets,
        },
        name,
        job_id=key,
    )


async def _current(db: AsyncSession, target: dict[str, Any]) -> _Link | None:
    row = (await db.execute(_query().where(Link.id == target["binding"]["id"]))).one_or_none()
    if row:
        member = _link(row, await _sources(db))
        if member and member.target(target["mode"], target["proof"]) == target:
            return member
    return None


async def discover(db: AsyncSession, target: dict[str, Any]) -> tuple[SourceStatus, int]:
    """Resolve only the approved source. Never widen an offline cache miss to HTTP."""
    link = await _current(db, target)
    if not link:
        return SourceStatus.NOT_QUERIED, 0
    mode = target["mode"]
    detail = None
    entries: tuple[IndexedContent, ...] = ()
    reader = MetadataSourceRegistry([])
    if mode in ("online", "local"):
        source = MetadataSource(link.source)
        if (mode == "online" and source not in _API) or (mode == "local" and source != _GCD):
            return SourceStatus.NOT_QUERIED, 0
        reader = MetadataSourceRegistry(
            await load_source_runtime(db, gcd_api_enabled=False, sources=frozenset({source})),
            read_cache=source_read_cache(db) if mode == "online" else None,
            include_issue_contents=True,
        )
        if reader.runtime[source].policy.revision != link.revision:
            return SourceStatus.DISABLED, 0
        await db.rollback()
        result = await reader.issue(source, link.external_id)
        if result.status != SourceStatus.OK or not result.data:
            return (
                result.status
                if result.status != SourceStatus.OK
                else SourceStatus.INCOMPATIBLE_RESPONSE,
                0,
            )
        detail = result.data
    elif mode == "cache":
        if link.source == "locg":
            entries = (await _locg(db, [link])).get(link.id, ())
            if not entries or _story_proof(entries) != target["proof"]:
                return SourceStatus.NOT_QUERIED, 0
        else:
            detail = await retained_detail(
                db,
                MetadataSource(link.source),
                link.revision,
                link.external_id,
                SourceCapability.ISSUE_DETAILS,
                MetadataFetch[ProviderIssueRead],
            )
            if not detail or _cast_proof(link, detail) != target["proof"]:
                return SourceStatus.NOT_QUERIED, 0
    if detail:
        before = await issue_editor_state(db, link.id)
        if not await matches_issue(reader, before, MetadataSource(link.source), detail):
            return SourceStatus.INCOMPATIBLE_RESPONSE, 0
        if detail.source == _GCD:
            entries = detail.indexed_contents or ()
        elif not issue_credits(detail):
            if detail.list_choices.get("characters") or detail.resource_ids.get("characters"):
                return SourceStatus.INCOMPATIBLE_RESPONSE, 0
            return SourceStatus.EMPTY, 0
    await db.rollback()
    async with metadata_write_scope(db):
        await db.execute(
            select(MetadataSourceConfig.id)
            .order_by(MetadataSourceConfig.source)
            .with_for_update(read=True)
        )
        current = await issue_editor_state(db, link.id, lock=True)
        if await _current(db, target) != link or (detail and before != current):
            return SourceStatus.NOT_QUERIED, 0
        if mode == "saved":
            await index_stories(db, link.id, link.source, link.external_id, link.parent, {})
        elif link.source in ("locg", "gcd_local"):
            if detail and is_gcd_unnumbered(detail):
                await recheck_standalone_issue(db, reader, link.series_id, link.id)
            await save_index(
                db,
                link.id,
                link.source,
                link.external_id,
                link.parent,
                entries,
                missing_cast_only=True,
            )
        elif detail:
            await index_issue_cast(db, link.id, detail)
        count = await db.scalar(
            select(func.count(CharacterOccurrence.id)).where(
                CharacterOccurrence.identity_id == link.binding.id,
                CharacterOccurrence.parent_id == link.binding.parent_id,
            )
        )
    if not count:
        return SourceStatus.EMPTY, 0
    await db.commit()
    return SourceStatus.OK, count
