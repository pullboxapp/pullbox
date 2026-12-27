"""Local, read-only evidence for relinking retained provider chapters."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING

from sqlalchemy import and_, or_, select

from pullbox.core.issue_numbers import format_issue_number
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models.issue import Issue
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import Series
from pullbox.models.story_arc import (
    IssueStoryArc,
    StoryArcPlacement,
    StoryArcPlacementOwnership,
    StoryArcResolutionState,
    StoryArcSourceKind,
)
from pullbox.services.story_arc_membership_policy import (
    provider_issue_identity,
    requires_order_review,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.elements import ColumnElement


def chapter_namespace(member: IssueStoryArc) -> IdentityNamespace | None:
    if not provider_issue_identity(member):
        return None
    # Before multi-provider arcs, provider members were exclusively Comic Vine.
    name = (member.evidence or {}).get("provider", "comicvine")
    if name in ("comicvine", "metron", "gcd"):
        return IdentityNamespace(name)
    return None


def can_preview(member: IssueStoryArc) -> bool:
    return bool(
        member.issue_id is None
        and member.source_kind == StoryArcSourceKind.PROVIDER
        and member.resolution_state.for_issue(member.issue_id) == StoryArcResolutionState.MISSING
        and member.source_series_id
        and chapter_namespace(member)
        and not requires_order_review(member)
        and not (member.evidence or {}).get("unnumbered_gcd_chapter")
    )


async def _owners(
    session: AsyncSession, ns: IdentityNamespace, keys: set[str], *, series: bool = False
) -> dict[str, int]:
    model, claim, owner = (
        (Series, SeriesExternalIdentity, SeriesExternalIdentity.series_id)
        if series
        else (Issue, IssueExternalIdentity, IssueExternalIdentity.issue_id)
    )
    ids = sorted(keys)
    found: dict[str, int] = {}
    blocked: set[str] = set()
    for start in range(0, len(ids), 200):
        batch = ids[start : start + 200]
        targets: ColumnElement[bool] = claim.external_id.in_(batch)
        if ns == IdentityNamespace.COMICVINE:
            legacy = [
                int(k)
                for k in batch
                if k.isascii()
                and k.isdecimal()
                and len(k) <= 19
                and not k.startswith("0")
                and int(k) < 2**63
            ]
            targets = or_(targets, model.comicvine_id.in_(legacy))
        rows = await session.execute(
            select(model.id, model.comicvine_id, claim.external_id, claim.verification_state)
            .outerjoin(claim, and_(owner == model.id, claim.identity_namespace == ns))
            .where(targets)
        )
        for local, cv, native, state in rows:
            candidates = {native} if native is not None else set()
            if ns == IdentityNamespace.COMICVINE and cv is not None:
                candidates.add(str(cv))
            if len(candidates) != 1 or (native and state != IdentityVerificationState.VERIFIED):
                blocked.update(candidates)
                continue
            key = candidates.pop()
            if found.setdefault(key, local) != local:
                blocked.add(key)
    return {k: v for k, v in found.items() if k not in blocked}


async def exact_issue_owner(session: AsyncSession, member: IssueStoryArc) -> int | None:
    ns = chapter_namespace(member)
    key = member.source_issue_id
    return (await _owners(session, ns, {key})).get(key) if ns and key else None


@dataclass(frozen=True)
class ChapterMatch:
    member_id: int
    issue_id: int
    sequence: int
    number: str
    external_id: str


@dataclass(frozen=True)
class ChapterPreview:
    provider: str
    series: str
    library_series_id: int | None
    matches: tuple[ChapterMatch, ...]
    fingerprint: str


async def preview_chapters(
    session: AsyncSession, anchor: IssueStoryArc, revision: int
) -> ChapterPreview | None:
    ns, parent = chapter_namespace(anchor), anchor.source_series_id
    if not can_preview(anchor) or not ns or not parent:
        return None
    series_id = (await _owners(session, ns, {parent}, series=True)).get(parent)
    matches: list[ChapterMatch] = []
    if series_id is not None:
        members = [
            m
            for m in await session.scalars(
                select(IssueStoryArc)
                .where(
                    IssueStoryArc.story_arc_id == anchor.story_arc_id,
                    IssueStoryArc.source_arc_id == anchor.source_arc_id,
                    IssueStoryArc.source_series_id == parent,
                    IssueStoryArc.source_kind == StoryArcSourceKind.PROVIDER,
                )
                .order_by(
                    IssueStoryArc.sequence_number, IssueStoryArc.source_ordinal, IssueStoryArc.id
                )
            )
            if chapter_namespace(m) == ns
        ]
        counts = Counter(m.source_issue_id for m in members)
        candidates = [m for m in members if can_preview(m) and counts[m.source_issue_id] == 1]
        owners = await _owners(
            session, ns, {m.source_issue_id for m in candidates if m.source_issue_id}
        )
        available: dict[int, str] = {}
        local_ids = sorted(set(owners.values()))
        for start in range(0, len(local_ids), 200):
            rows = await session.execute(
                select(Issue.id, Issue.issue_number_text, Issue.issue_number).where(
                    Issue.id.in_(local_ids[start : start + 200]),
                    Issue.series_id == series_id,
                    ~select(IssueStoryArc.id)
                    .where(
                        IssueStoryArc.story_arc_id == anchor.story_arc_id,
                        IssueStoryArc.issue_id == Issue.id,
                    )
                    .exists(),
                )
            )
            available.update(
                (i, number or format_issue_number(numeric)) for i, number, numeric in rows
            )
        placed = set(
            await session.scalars(
                select(StoryArcPlacement.issue_story_arc_id)
                .join(IssueStoryArc, StoryArcPlacement.issue_story_arc_id == IssueStoryArc.id)
                .where(
                    IssueStoryArc.story_arc_id == anchor.story_arc_id,
                    StoryArcPlacement.ownership == StoryArcPlacementOwnership.MANAGED,
                )
            )
        )
        for member in candidates:
            key = member.source_issue_id or ""
            local_id = owners.get(key)
            if local_id is not None and local_id in available and member.id not in placed:
                matches.append(
                    ChapterMatch(
                        member.id,
                        local_id,
                        member.sequence_number,
                        available[local_id],
                        key,
                    )
                )
    evidence = (anchor.story_arc_id, anchor.id, revision, ns.value, parent, series_id, matches)
    return ChapterPreview(
        {"comicvine": "Comic Vine", "metron": "Metron", "gcd": "GCD"}[ns.value],
        anchor.source_series_name or "this series",
        series_id,
        tuple(matches),
        sha256(repr(evidence).encode()).hexdigest(),
    )
