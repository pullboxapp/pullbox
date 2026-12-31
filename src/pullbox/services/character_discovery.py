"""Discover missing character and creator credits independently of editable metadata fields."""

import hashlib
import json
import secrets
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.issue_numbers import format_issue_number, normalize_issue_number_text
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.models import (
    CharacterOccurrence,
    ContentAppearance,
    CreatorCredit,
    Issue,
    IssueContent,
    IssueCreator,
    Series,
)
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import IssueProviderObservation
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.providers.metadata.locg import IssueDetails
from pullbox.schemas.creator import CreatorEvidence
from pullbox.schemas.metadata_sources import (
    IndexedContent,
    MetadataFetch,
    ProviderIssueRead,
    SourceCapability,
    SourceStatus,
)
from pullbox.services import (
    character_checks,
    creator_index,
    creator_registry,
    locg_cache,
    relationship_projection,
)
from pullbox.services.character_registry import index_issue_cast, index_stories, issue_credits
from pullbox.services.editor_observations import Binding
from pullbox.services.gcd_local_activation import active_snapshot, mounted_catalog_checksum
from pullbox.services.gcd_unnumbered import is_gcd_unnumbered, recheck_standalone_issue
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.locg_issue_editor import verified_observation
from pullbox.services.metadata_discovery import MetadataSourceError, MetadataSourceRegistry
from pullbox.services.metadata_enrichment import PAGE_SIZE, cached_policies, locg_cache_enabled
from pullbox.services.metadata_issue_collection import matches_issue
from pullbox.services.metadata_issue_contents import save_index
from pullbox.services.metadata_read_cache import (
    cached_issue_details,
    has_creator_snapshot,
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
    cache_revision: int

    def catalog_proof(self, checksum: str) -> str:
        return _digest(
            (
                checksum,
                self.id,
                self.series_id,
                self.number,
                self.external_id,
                self.parent,
                self.revision,
                asdict(self.binding),
            )
        )

    def target(self, mode: str, proof: str = "") -> dict[str, Any]:
        link = asdict(self)
        # Approval follows the full settings revision, not the cache lookup key.
        del link["cache_revision"]
        return {
            **link,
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
    checked_empty: int = 0
    not_in_catalog: int = 0
    catalog_unavailable: bool = False
    locg_counts: dict[str, int] = field(default_factory=dict)
    locg_review: list[tuple[int, str, str]] = field(default_factory=list)
    review_page: int = 1
    missing_coverage: bool = False

    @property
    def review_pages(self) -> int:
        return (sum(self.locg_counts.values()) + PAGE_SIZE - 1) // PAGE_SIZE

    def note_locg(self, row: _Link, reason: str) -> None:
        if sum(self.locg_counts.values()) // PAGE_SIZE == self.review_page - 1:
            self.locg_review.append((row.id, f"{row.title} #{row.number}", reason))
        self.locg_counts[reason] = self.locg_counts.get(reason, 0) + 1

    @property
    def pages(self) -> int:
        return (self.missing + PAGE_SIZE - 1) // PAGE_SIZE


async def _sources(db: AsyncSession) -> dict[str, tuple[int, int]]:
    policies = await read_source_policies(db)
    sources = {
        p.source.value: (p.revision, p.cache_revision)
        for p in cached_policies(policies)
        if p.source in _API
    }
    for policy in policies:
        if policy.source == _GCD and policy.enabled and not policy.configuration_status:
            sources[_GCD.value] = (policy.revision, policy.revision)
    if locg_cache_enabled() and locg_enabled():
        sources["locg"] = (0, 0)
    return sources


async def options(db: AsyncSession) -> dict[str, str]:
    sources = await _sources(db)
    return {
        "cached": "Saved and cached",
        **{s: _LABELS[s] for s in (_GCD.value, *[a.value for a in _API]) if s in sources},
    }


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _query(
    creators: bool = False, *, missing_coverage: bool = False, issue_id: int | None = None
) -> Select[*tuple[Any, ...]]:
    indexed = (
        select(CharacterOccurrence.id)
        .where(
            CharacterOccurrence.identity_id == Link.id, CharacterOccurrence.parent_id == Parent.id
        )
        .exists()
    )
    if creators:
        indexed = (
            select(CreatorCredit.id)
            .where(
                CreatorCredit.identity_id == Link.id,
                CreatorCredit.parent_id == Parent.id,
                CreatorCredit.source != creator_registry.LEGACY_CV,
            )
            .exists()
        )
    query = (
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
    if issue_id is not None:
        query = query.where(Issue.id == issue_id)
    if missing_coverage:
        # These are candidates only. A different provider's roster does not
        # establish that the saved bylines have navigation targets.
        query = query.where(Issue.id.in_(select(IssueCreator.issue_id)))
    return query


async def _coverage_proofs(db: AsyncSession, rows: list[_Link]) -> dict[int, str]:
    """Bind the preview to unresolved library credits, not just the issue link."""
    choices = await relationship_projection.policies(db, list({r.id for r in rows}), "credits")
    eligible = []
    for row in rows:
        policy = choices[row.id]
        if policy.unreadable or policy.cleared:
            continue
        if policy.has_provider and (
            row.source != policy.source or row.external_id != policy.external_id
        ):
            continue
        eligible.append(row)
    if not eligible:
        return {}

    billing, _ = await relationship_projection.creator_memberships(
        db, sorted({r.id for r in eligible}), choices=choices
    )
    proofs = {}
    for row in eligible:
        saved = billing[row.id]
        policy = saved.policy
        # For file-only or legacy credits, a partial roster from another
        # provider cannot establish coverage of the remaining saved bylines.
        missing = [
            (credit.name, credit.role, review)
            for credit, review in saved.local
            if (not policy.credits or credit in policy.credits)
            and (credit not in saved.reviews or saved.reviews[credit].state != "local")
        ]
        if missing:
            proofs[row.binding.id] = _digest((policy.source, policy.external_id, missing))
    return proofs


def _link(row: Any, sources: dict[str, tuple[int, int]]) -> _Link | None:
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
        sources[source][0],
        key,
        parent,
        Binding(lid, rev, pid, prev),
        sources[source][1],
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


async def _locg(
    db: AsyncSession,
    rows: list[_Link],
    plan: DiscoveryPreview | None = None,
    *,
    creators: bool = False,
) -> dict[int, IssueDetails]:
    groups: dict[int, list[_Link]] = defaultdict(list)
    for r in rows:
        if r.source == "locg" and r.parent.isdecimal():
            groups[int(r.parent)].append(r)
    if not groups:
        return {}
    now = datetime.now(UTC)
    observed = {
        record.identity_id: record
        for record in await db.scalars(
            select(IssueProviderObservation)
            .where(
                IssueProviderObservation.identity_id.in_(
                    [r.binding.id for r in rows if r.source == "locg"]
                ),
                IssueProviderObservation.source == "locg",
            )
            .execution_options(populate_existing=True)
        )
    }
    result: dict[int, IssueDetails] = {}
    for parent, group in groups.items():
        hits = await locg_cache.peek_details(
            db,
            parent,
            {r.external_id: (r.number, r.binding) for r in group},
            now,
            require_binding=frozenset(r.external_id for r in group if r.binding.id in observed),
        )
        for r in group:
            hit = hits.get(r.external_id)
            record = observed.get(r.binding.id)
            if record:
                saved = verified_observation(record, r.binding, r.external_id, r.parent, r.number)
                if not saved:
                    if plan:
                        plan.note_locg(r, "stale")
                    continue
                if not hit or saved[0] >= hit[0]:
                    # peek_details already bounds cache age; saved comparisons
                    # can outlive their cached response and need the same check.
                    if not now - locg_cache.DETAIL_TTL < saved[0] <= now:
                        if plan:
                            plan.note_locg(r, "stale")
                        continue
                    hit = saved
            if not hit:
                reason = "unknown"
            elif creators:
                if _locg_credits(hit[1]):
                    result[r.id] = hit[1]
                    continue
                reason = "names" if hit[1].credits else "no_ids"
            elif any(
                a.kind == "characters" and a.resource_external_id
                for c in hit[1].contents
                for a in c.appearances
            ):
                result[r.id] = hit[1]
                continue
            elif hit[1].characters:
                reason = "names"
            elif not hit[1].contents:
                reason = "unstructured"
            else:
                reason = "no_ids"
            if plan:
                plan.note_locg(r, reason)
    return result


def _locg_credits(detail: IssueDetails) -> tuple[CreatorEvidence, ...]:
    return detail.creator_credits + creator_registry.locg_stories(detail.contents)


def _locg_creator_proof(detail: IssueDetails) -> str:
    return _digest(
        (_credit_proof(_locg_credits(detail), detail.upc), _story_proof(detail.contents))
    )


def _credit_proof(entries: tuple[CreatorEvidence, ...], upc: str | None = None) -> str:
    facts = [item.model_dump(mode="json") for item in entries]
    edition = creator_registry.exact_cover_code(upc)
    return _digest(
        [facts, edition] if edition and any(c.scope == "cover" for c in entries) else facts
    )


def _cast_proof(row: _Link, detail: ProviderIssueRead, creators: bool = False) -> str | None:
    pairs = detail.creator_credits if creators else issue_credits(detail)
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
    return (
        _credit_proof(
            detail.creator_credits, detail.edition_choices.upc if detail.edition_choices else None
        )
        if creators
        else _digest(pairs)
    )


async def _saved_creators(
    db: AsyncSession, rows: list[_Link]
) -> dict[int, tuple[CreatorEvidence, ...]]:
    pending = creator_index.pending_links().where(Link.id.in_([r.binding.id for r in rows]))
    saved = {}
    for iid, lid, ns, key, parent in await db.execute(pending):
        source = {"comicvine": creator_registry.LEGACY_CV, "locg": "locg", "gcd": "gcd_local"}[ns]
        if items := await creator_index.saved_credits(db, iid, source, key, parent):
            saved[lid] = items
    return saved


async def _batch(
    db: AsyncSession,
    rows: list[_Link],
    plan: DiscoveryPreview,
    checksum: str,
    creators: bool = False,
) -> list[dict[str, Any]]:
    if creators:
        saved = (
            {
                link_id: _credit_proof(items)
                for link_id, items in (await _saved_creators(db, rows)).items()
            }
            if plan.source == "cached"
            else {}
        )
    else:
        stories = await _saved_stories(db, rows)
        saved = {
            r.binding.id: "" for r in rows if (r.id, r.source, r.external_id, r.parent) in stories
        }
    remaining = [r for r in rows if r.binding.id not in saved]
    locg = await _locg(db, remaining, plan, creators=creators)
    proofs = {
        r.binding.id: r.catalog_proof(checksum)
        for r in remaining
        if plan.source == _GCD and checksum and r.source == _GCD
    }
    checked = await character_checks.completed(db, proofs, creators=creators)
    cached: dict[tuple[str, str], ProviderIssueRead] = {}
    for api in _API:
        items = [r for r in rows if r.source == api]
        if items:
            async for hit in cached_issue_details(
                db, api, items[0].cache_revision, {r.external_id for r in items}
            ):
                if creators and not has_creator_snapshot(hit):
                    continue
                cached[api.value, hit.external_id] = hit
    targets = []
    for row in rows:
        cached_detail = cached.get((row.source, row.external_id))
        if cached_detail and (cached_proof := _cast_proof(row, cached_detail, creators)):
            targets.append(row.target("cache", cached_proof))
        elif row.binding.id in saved:
            targets.append(row.target("saved", saved[row.binding.id]))
        elif row.source == "locg":
            if info := locg.get(row.id):
                proof = _locg_creator_proof(info) if creators else _story_proof(info.contents)
                targets.append(row.target("cache", proof))
        elif row.source == _GCD:
            if checked.get(row.binding.id) == SourceStatus.EMPTY:
                plan.checked_empty += 1
            elif checked.get(row.binding.id) == SourceStatus.NOT_FOUND:
                plan.not_in_catalog += 1
            elif plan.source == _GCD:
                targets.append(row.target("local", proofs.get(row.binding.id, "")))
        elif not cached_detail and plan.source == row.source:
            targets.append(row.target("online"))
    return targets


def _story_proof(entries: tuple[IndexedContent, ...]) -> str:
    return _digest([entry.model_dump(mode="json") for entry in entries])


def _signer(creators: bool = False) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        get_application_secret(),
        salt="creator-credits-v2" if creators else "character-appearances-v1",
    )


async def preview(
    db: AsyncSession,
    series_id: int | None,
    owner: int,
    page: int | None = 1,
    source: DiscoverySource = "cached",
    *,
    review_page: int = 1,
    creators: bool = False,
    missing_coverage: bool = False,
) -> DiscoveryPreview:
    if missing_coverage and not creators:
        raise ValueError("Coverage filtering requires creator credits")
    title = "Entire library"
    if series_id is not None:
        series = await db.get(Series, series_id)
        if not series:
            raise ValueError("Series not found")
        title = series.title
    sources = await _sources(db)
    plan = DiscoveryPreview(
        title, series_id, source, [], review_page=review_page, missing_coverage=missing_coverage
    )
    query = _query(creators, missing_coverage=missing_coverage).order_by(
        Issue.series_id, Issue.issue_number, Issue.id, Link.id
    )
    if series_id is not None:
        query = query.where(Issue.series_id == series_id)
    if source != "cached":
        query = query.where(Link.identity_namespace == MetadataSource(source).identity_namespace)
    checksum = None
    if source == _GCD and source in sources:
        checksum = await mounted_catalog_checksum(db)
        plan.catalog_unavailable = not checksum
    digest = hashlib.sha256()
    stream = await db.stream(query.execution_options(yield_per=200))
    async for batch in stream.partitions(200):
        rows = [r for row in batch if (r := _link(row, sources))]
        if missing_coverage:
            proofs = await _coverage_proofs(db, rows)
            rows = [row for row in rows if row.binding.id in proofs]
            if not rows:
                continue
        for target in await _batch(db, rows, plan, checksum or "", creators):
            if missing_coverage:
                target["missing_coverage"] = True
                target["coverage_proof"] = proofs[target["binding"]["id"]]
            digest.update(_digest(target).encode())
            if page is None or plan.missing // PAGE_SIZE == page - 1:
                plan.targets.append(target)
            plan.missing += 1
            plan.online += int(target["mode"] == "online")
    plan.digest = digest.hexdigest()
    if page is not None and plan.targets and not plan.catalog_unavailable:
        plan.token = _signer(creators).dumps(
            [
                owner,
                series_id,
                [source, missing_coverage] if creators else source,
                plan.digest,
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
        user, sid, selection, digest, _ = _signer(creators).loads(token, max_age=900)
        source, missing_coverage = selection if creators else (selection, False)
    except (BadSignature, ValueError) as exc:
        raise ValueError("Invalid appearance preview") from exc
    if user != owner:
        raise ValueError("Invalid appearance preview")
    key = hashlib.sha256(f"character-appearances:{token}".encode()).hexdigest()[:32]
    existing = await db.get(UtilityJob, key)
    if existing:
        return existing
    plan = await preview(
        db, sid, owner, None, source, creators=creators, missing_coverage=missing_coverage
    )
    if not plan.targets or plan.catalog_unavailable or plan.digest != digest:
        raise ValueError("The reviewed selection changed")
    return await manager.create_job(
        db,
        JobType.METADATA_ENRICHMENT,
        f"{'Creator credits' if creators else 'Character appearances'}: {plan.title}",
        {
            "mode": "apply",
            ("creator_credits" if creators else "character_appearances"): source,
            "missing_coverage": missing_coverage,
            "owner": owner,
            "series_id": sid,
            "whole_library": sid is None,
            "title": plan.title,
            "targets": plan.targets,
        },
        name,
        job_id=key,
    )


async def _current(
    db: AsyncSession, target: dict[str, Any], creators: bool = False
) -> _Link | None:
    missing = creators and target.get("missing_coverage", False)
    query = _query(creators, missing_coverage=missing, issue_id=target["id"])
    row = (await db.execute(query.where(Link.id == target["binding"]["id"]))).one_or_none()
    if row:
        member = _link(row, await _sources(db))
        if not member:
            return None
        current = member.target(target["mode"], target["proof"])
        if missing:
            proofs = await _coverage_proofs(db, [member])
            if member.binding.id not in proofs:
                return None
            current["missing_coverage"] = True
            current["coverage_proof"] = proofs[member.binding.id]
        if current != target:
            return None
        if target["mode"] == "local":
            snapshot = await active_snapshot(db)
            if not snapshot or member.catalog_proof(snapshot.sha256) != target["proof"]:
                return None
            if await character_checks.completed(
                db, {member.binding.id: target["proof"]}, creators=creators
            ):
                return None
        return member
    return None


async def _index_creators(
    db: AsyncSession,
    link: _Link,
    mode: str,
    proof: str,
    detail: ProviderIssueRead | None,
    reader: MetadataSourceRegistry,
) -> int | None:
    source = link.source
    upc = None
    entries: tuple[IndexedContent, ...] = ()
    if mode == "saved":
        if source == "comicvine_api":
            source = creator_registry.LEGACY_CV
        # Verify ownership of legacy IDs again, not just the provider link revision.
        items = (await _saved_creators(db, [link])).get(link.binding.id, ())
    elif mode == "cache" and source == "locg":
        hit = (await _locg(db, [link], creators=True)).get(link.id)
        if not hit or _locg_creator_proof(hit) != proof:
            return None
        items = _locg_credits(hit)
        upc = hit.upc
        entries = hit.contents
    elif detail:
        if is_gcd_unnumbered(detail):
            await recheck_standalone_issue(db, reader, link.series_id, link.id)
        items = detail.creator_credits
        upc = detail.edition_choices.upc if detail.edition_choices else None
        if source == _GCD:
            entries = detail.indexed_contents or ()
    else:
        return None
    if not items or (mode == "saved" and _credit_proof(items) != proof):
        return None
    if mode != "saved" and source in ("locg", "gcd_local"):
        anchors = {e.external_id for e in entries}
        if any(c.content_external_id and c.content_external_id not in anchors for c in items):
            return None
    if entries and not await _save_discovered_contents(db, link, entries):
        return None
    await creator_registry.index_credits(
        db, link.id, source, link.external_id, link.parent, items, cover_upc=upc
    )
    return await db.scalar(
        select(func.count(CreatorCredit.id)).where(
            CreatorCredit.identity_id == link.binding.id,
            CreatorCredit.parent_id == link.binding.parent_id,
            CreatorCredit.source == source,
        )
    )


async def _save_discovered_contents(
    db: AsyncSession, link: _Link, entries: tuple[IndexedContent, ...]
) -> bool:
    return await save_index(
        db, link.id, link.source, link.external_id, link.parent, entries, missing_only=True
    )


async def discover(
    db: AsyncSession, target: dict[str, Any], *, creators: bool = False
) -> tuple[SourceStatus, int]:
    """Resolve only the approved source. Never widen an offline cache miss to HTTP."""
    link = await _current(db, target, creators)
    if not link:
        return SourceStatus.NOT_QUERIED, 0
    mode = target["mode"]
    detail = None
    miss = None
    entries: tuple[IndexedContent, ...] = ()
    reader = MetadataSourceRegistry([])
    if mode in ("online", "local"):
        source = MetadataSource(link.source)
        if (mode == "online" and source not in _API) or (mode == "local" and source != _GCD):
            return SourceStatus.NOT_QUERIED, 0
        reader = MetadataSourceRegistry(
            await load_source_runtime(db, gcd_api_enabled=False, sources=frozenset({source})),
            read_cache=source_read_cache(db, require_creator_snapshot=creators)
            if mode == "online"
            else None,
            include_issue_contents=True,
        )
        if reader.runtime[source].policy.revision != link.revision:
            return SourceStatus.DISABLED, 0
        await db.rollback()
        result = await reader.issue(source, link.external_id)
        if mode == "local" and result.status == SourceStatus.NOT_FOUND and result.data is None:
            miss = SourceStatus.NOT_FOUND
        elif result.status != SourceStatus.OK or not result.data:
            return (
                result.status
                if result.status != SourceStatus.OK
                else SourceStatus.INCOMPATIBLE_RESPONSE,
                0,
            )
        detail = result.data
    elif mode == "cache" and link.source != "locg":
        detail = await retained_detail(
            db,
            MetadataSource(link.source),
            link.cache_revision,
            link.external_id,
            SourceCapability.ISSUE_DETAILS,
            MetadataFetch[ProviderIssueRead],
        )
        if not detail or _cast_proof(link, detail, creators) != target["proof"]:
            return SourceStatus.NOT_QUERIED, 0
    if detail:
        before = await issue_editor_state(db, link.id)
        if not await matches_issue(reader, before, MetadataSource(link.source), detail):
            return SourceStatus.INCOMPATIBLE_RESPONSE, 0
        if creators:
            if not detail.creator_credits:
                if mode != "local":
                    return SourceStatus.EMPTY, 0
                miss = SourceStatus.EMPTY
        elif detail.source == _GCD:
            entries = detail.indexed_contents or ()
            if not any(a.kind == "characters" for e in entries for a in e.appearances):
                miss = SourceStatus.EMPTY
        elif not issue_credits(detail):
            if detail.list_choices.get("characters") or detail.resource_ids.get("characters"):
                return SourceStatus.INCOMPATIBLE_RESPONSE, 0
            return SourceStatus.EMPTY, 0
    if miss:
        snapshot = reader.runtime[_GCD].gcd_snapshot
        if not snapshot or link.catalog_proof(snapshot.sha256) != target["proof"]:
            return SourceStatus.NOT_QUERIED, 0
        await db.rollback()
        try:
            confirmed = await GcdLocalSource(snapshot).confirm_missing_credits(
                link.external_id, absent=miss == SourceStatus.NOT_FOUND, creators=creators
            )
        except MetadataSourceError as exc:
            return exc.status, 0
        if not confirmed:
            return SourceStatus.INCOMPATIBLE_RESPONSE, 0
    await db.rollback()
    async with metadata_write_scope(db):
        await db.execute(
            select(MetadataSourceConfig.id)
            .order_by(MetadataSourceConfig.source)
            .with_for_update(read=True)
        )
        current = await issue_editor_state(db, link.id, lock=True)
        if await _current(db, target, creators) != link or (detail and before != current):
            return SourceStatus.NOT_QUERIED, 0
        if miss:
            if detail and is_gcd_unnumbered(detail):
                await recheck_standalone_issue(db, reader, link.series_id, link.id)
            # A verified empty roster is not an empty table of contents.
            if (
                detail
                and detail.indexed_contents
                and not await _save_discovered_contents(db, link, detail.indexed_contents)
            ):
                return SourceStatus.NOT_QUERIED, 0
            await character_checks.remember(
                db, link.binding.id, target["proof"], miss, creators=creators
            )
        elif creators:
            count = await _index_creators(db, link, mode, target["proof"], detail, reader)
            if count is None:
                return SourceStatus.NOT_QUERIED, 0
        elif mode == "saved":
            await index_stories(db, link.id, link.source, link.external_id, link.parent, {})
        elif link.source in ("locg", "gcd_local"):
            if link.source == "locg":
                cached = (await _locg(db, [link])).get(link.id)
                entries = cached.contents if cached else ()
                if not entries or _story_proof(entries) != target["proof"]:
                    return SourceStatus.NOT_QUERIED, 0
            if detail and is_gcd_unnumbered(detail):
                await recheck_standalone_issue(db, reader, link.series_id, link.id)
            if not await _save_discovered_contents(db, link, entries):
                return SourceStatus.NOT_QUERIED, 0
        elif detail:
            await index_issue_cast(db, link.id, detail)
        if not creators:
            count = await db.scalar(
                select(func.count(CharacterOccurrence.id)).where(
                    CharacterOccurrence.identity_id == link.binding.id,
                    CharacterOccurrence.parent_id == link.binding.parent_id,
                )
            )
    if miss:
        await db.commit()
        return miss, 0
    if not count:
        return SourceStatus.INCOMPATIBLE_RESPONSE, 0
    await db.commit()
    return SourceStatus.OK, count
