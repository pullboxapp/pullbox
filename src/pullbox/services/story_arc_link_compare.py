"""Compare complete catalogs without treating provider response order or titles as identity."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState as State
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.story_arc import StoryArcSourceKind
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_read_cache import source_read_cache
from pullbox.services.metadata_sources import load_source_runtime
from pullbox.services.metron_publication_order import publication_issues
from pullbox.services.story_arc_service import StoryArcService

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.core.metadata_identity import ExternalIdentityRef
    from pullbox.services.story_arc_catalog_types import StoryArcCatalogPreview


@dataclass
class ChapterKeys:
    member_id: int
    title: str
    # Keys are always issue AND parent IDs, within a single provider namespace.
    keys: dict[str, tuple[str, str]]
    blocked: set[str] = field(default_factory=set)
    constraints: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)


@dataclass
class Comparison:
    matched: list[tuple[int, str]]
    added: list[str]
    removed: list[str]
    uncertain: list[str]
    order: list[int]


def compare_keys(
    saved: list[ChapterKeys], incoming: list[ChapterKeys], namespace: str
) -> Comparison:
    matched: list[tuple[int, str]] = []
    removed: list[str] = []
    uncertain: list[str] = []
    counts = Counter((ns, pair[0]) for row in saved for ns, pair in row.keys.items())
    by_key: dict[tuple[str, str], list[int]] = {}
    for index, row in enumerate(incoming):
        for ns, pair in row.keys.items():
            by_key.setdefault((ns, pair[0]), []).append(index)
    found: dict[int, int] = {}
    for row in saved:
        candidates = {i for ns, pair in row.keys.items() for i in by_key.get((ns, pair[0]), [])}
        if (
            row.blocked
            or len(candidates) > 1
            or any(counts[ns, pair[0]] > 1 for ns, pair in row.keys.items())
        ):
            uncertain.append(row.title)
        elif not candidates:
            (removed if namespace in row.keys else uncertain).append(row.title)
        else:
            i = candidates.pop()
            other = incoming[i]
            if (
                i in found
                or any(row.keys[k] != other.keys[k] for k in row.keys.keys() & other.keys.keys())
                or any(
                    known is not None and known != observed
                    for key in row.constraints.keys() & other.keys.keys()
                    for known, observed in zip(row.constraints[key], other.keys[key], strict=True)
                )
                or other.blocked
                or row.blocked & other.keys.keys()
            ):
                uncertain.append(row.title)
            else:
                found[i] = row.member_id
                matched.append((row.member_id, row.title))
    added = [r.title for i, r in enumerate(incoming) if i not in found] if not uncertain else []
    order = [found[i] for i in range(len(incoming))] if not (added or removed or uncertain) else []
    return Comparison(matched, added, removed, uncertain, order)


def _add(row: ChapterKeys, ns: str, issue: str, parent: str) -> None:
    pair = (issue, parent)
    expected_issue, expected_parent = row.constraints.get(ns, (None, None))
    if (
        (ns in row.keys and row.keys[ns] != pair)
        or expected_issue not in {None, issue}
        or expected_parent not in {None, parent}
    ):
        row.blocked.add(ns)
    elif ns not in row.blocked:
        row.keys[ns] = pair


def _cross(
    row: ChapterKeys, issues: list[ExternalIdentityRef], parents: list[ExternalIdentityRef]
) -> None:
    for issue in issues:
        for parent in parents:
            if (
                issue.namespace == parent.namespace
                and issue.entity_kind is MetadataEntityKind.ISSUE
                and parent.entity_kind is MetadataEntityKind.SERIES
            ):
                _add(row, issue.namespace.value, issue.external_id, parent.external_id)


async def chapter_keys(session: AsyncSession, arc_id: int) -> list[ChapterKeys]:
    members = await StoryArcService().list_memberships(session, arc_id)
    ids = sorted({m.issue_id for m in members if m.issue_id is not None})
    issue_keys: dict[int, dict[str, str | None]] = {}
    parent_keys: dict[int, dict[str, str | None]] = {}
    for start in range(0, len(ids), 200):
        batch = ids[start : start + 200]
        for iid, cv, parent_cv in await session.execute(
            select(Issue.id, Issue.comicvine_id, Series.comicvine_id)
            .join(Series, Issue.series_id == Series.id)
            .where(Issue.id.in_(batch))
        ):
            issue_keys[iid] = {"comicvine": str(cv)} if cv is not None else {}
            parent_keys[iid] = {"comicvine": str(parent_cv)} if parent_cv is not None else {}
        for model, target, join in (
            (IssueExternalIdentity, issue_keys, Issue.id == IssueExternalIdentity.issue_id),
            (
                SeriesExternalIdentity,
                parent_keys,
                Issue.series_id == SeriesExternalIdentity.series_id,
            ),
        ):
            for iid, identity_ns, key, state in await session.execute(
                select(
                    Issue.id, model.identity_namespace, model.external_id, model.verification_state
                )
                .select_from(Issue)
                .join(model, join)
                .where(Issue.id.in_(batch))
            ):
                old = target[iid].get(identity_ns.value)
                target[iid][identity_ns.value] = (
                    key if state is State.VERIFIED and old in {None, key} else None
                )
    result = []
    for m in members:
        row = ChapterKeys(
            m.id, f"{m.source_series_name or 'Chapter'} #{m.source_issue_number_text or '?'}", {}
        )
        issue = issue_keys.get(m.issue_id or 0, {})
        series = parent_keys.get(m.issue_id or 0, {})
        row.blocked = {ns for ns, value in (*issue.items(), *series.items()) if value is None}
        row.constraints = {
            ns: (issue.get(ns), series.get(ns)) for ns in issue.keys() | series.keys()
        }
        for ns, value in issue.items():
            parent = series.get(ns)
            if value and parent:
                _add(row, ns, value, parent)
        if (
            m.source_kind is StoryArcSourceKind.PROVIDER
            and m.source_issue_id
            and m.source_series_id
        ):
            ns = (m.evidence or {}).get("provider", "comicvine")
            if (ns in issue and issue[ns] != m.source_issue_id) or (
                ns in series and series[ns] != m.source_series_id
            ):
                row.blocked.add(ns)
            else:
                _add(row, ns, m.source_issue_id, m.source_series_id)
        result.append(row)
    return result


async def compare_catalog(
    session: AsyncSession, arc_id: int, preview: StoryArcCatalogPreview
) -> Comparison:
    evidence = preview.source_evidence
    if evidence is None:
        raise ValueError("A source-bound catalog is required for this comparison.")
    ns = preview.source.identity_namespace.value
    saved = await chapter_keys(session, arc_id)
    parents = {r.external_id: r for r in evidence.series}
    incoming = []
    issues = (
        publication_issues(evidence.issues, evidence.series)
        if preview.source is MetadataSource.METRON_API
        else evidence.issues
    )
    for issue in issues:
        parent = parents[issue.series_external_id]
        row = ChapterKeys(
            0,
            f"{parent.title} #{issue.issue_number_text}",
            {ns: (issue.external_id, parent.external_id)},
        )
        _cross(row, issue.cross_identities, parent.cross_identities)
        incoming.append(row)
    # Metron's list rows often omit cross-provider IDs. Recheck bounded detail rows
    # only when needed; failure or a large backlog stays visible as unverified.
    pending = [
        r
        for r in (saved if ns != "metron" else incoming)
        if "metron" in r.keys
        and "metron" not in r.blocked
        and (ns not in r.keys if ns != "metron" else len(r.keys) == 1)
    ]
    if 0 < len(pending) <= 25:
        enabled = get_settings().metadata_gcd_api_v2_enabled
        registry = MetadataSourceRegistry(
            await load_source_runtime(session, gcd_api_enabled=enabled),
            gcd_api_enabled=enabled,
            read_cache=source_read_cache(session),
        )
        await session.rollback()
        metron = MetadataSource.METRON_API
        checked = {}
        try:
            async with asyncio.timeout(45):
                for row in pending:
                    iid, sid = row.keys["metron"]
                    if sid not in checked:
                        checked[sid] = await registry.series(metron, sid)
                    parent_detail = checked[sid]
                    if (
                        parent_detail.status is not SourceStatus.OK
                        or parent_detail.data is None
                        or parent_detail.data.external_id != sid
                    ):
                        continue
                    detail = await registry.issue(metron, iid)
                    if (
                        detail.status is SourceStatus.OK
                        and detail.data
                        and detail.data.external_id == iid
                    ):
                        if detail.data.series_external_id != sid:
                            row.blocked.update(("metron", ns))
                        else:
                            _cross(
                                row,
                                detail.data.cross_identities,
                                parent_detail.data.cross_identities,
                            )
        except TimeoutError:
            pass
    return compare_keys(saved, incoming, ns)
