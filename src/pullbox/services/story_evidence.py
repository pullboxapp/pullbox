"""Reversible story evidence for library relationships, not a provider reclassification."""

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass
from itertools import batched

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from pullbox.core.content_classification import gcd_kind, locg_kind
from pullbox.models import CreatorCredit, Issue, IssueContent
from pullbox.schemas.metadata_credits import canonical_role
from pullbox.services import creator_links, creator_profiles
from pullbox.services.identity_names import normalized

_GCD = ("gcd_local", "gcd_api_v2")
_ROLES = {"writer", "artist", "penciller", "inker", "colorist", "letterer"}


@dataclass(frozen=True)
class StoryProof:
    content_id: int
    locg_id: str
    gcd_id: str
    shared: frozenset[tuple[int, str]]


async def inferred_stories(db: AsyncSession, ids: Collection[int]) -> dict[int, StoryProof]:
    """Use only active, entry-bound billing. Never feed inferences back into identity matching."""
    contents: dict[int, list[IssueContent]] = defaultdict(list)
    for batch in batched(ids, 200):
        possible = select(IssueContent.issue_id).where(
            IssueContent.issue_id.in_(batch),
            IssueContent.source == "locg",
            IssueContent.content_kind == "unclassified",
        )
        for entry in await db.scalars(
            select(IssueContent)
            .options(
                load_only(
                    IssueContent.issue_id,
                    IssueContent.source,
                    IssueContent.external_id,
                    IssueContent.content_type,
                    IssueContent.content_kind,
                    IssueContent.related_issue_external_id,
                    IssueContent.title_inferred,
                )
            )
            .where(IssueContent.issue_id.in_(possible), IssueContent.source.in_(("locg", *_GCD)))
        ):
            contents[entry.issue_id].append(entry)

    pairs: dict[int, tuple[IssueContent, str]] = {}
    for iid, rows in contents.items():
        index = [r for r in rows if r.source == "locg"]
        if len(index) != 1:
            continue
        entry = index[0]
        if (
            entry.related_issue_external_id
            or entry.title_inferred
            or locg_kind(entry.content_type) != "unclassified"
        ):
            continue
        # Do not collapse different GCD stories or conflicting classifications across feeds.
        stories = {r.external_id for r in rows if r.source in _GCD and r.content_kind == "story"}
        if len(stories) != 1:
            continue
        key = next(iter(stories))
        if any(
            r.source in _GCD
            and r.external_id == key
            and (r.content_kind != "story" or gcd_kind(r.content_type) != "story")
            for r in rows
        ):
            continue
        pairs[iid] = entry, key

    return await _corroborated(db, pairs, contents, locg_scope="supplement")


async def shared_character_stories(db: AsyncSession, candidates: dict[int, set[int]]) -> set[int]:
    """Count paired provider observations, never merge the underlying story records."""
    contents: dict[int, list[IssueContent]] = defaultdict(list)
    for batch in batched(candidates, 200):
        for row in await db.scalars(
            select(IssueContent)
            .options(
                load_only(
                    IssueContent.issue_id,
                    IssueContent.source,
                    IssueContent.external_id,
                    IssueContent.content_type,
                    IssueContent.content_kind,
                    IssueContent.related_issue_external_id,
                    IssueContent.title_inferred,
                    IssueContent.title,
                )
            )
            .where(
                IssueContent.issue_id.in_(batch),
                IssueContent.source.in_(("locg", *_GCD)),
                IssueContent.content_kind.in_(("story", "unclassified"))
                | (IssueContent.source == "gcd_api_v2"),
            )
        ):
            contents[row.issue_id].append(row)

    pairs: dict[int, tuple[IssueContent, str]] = {}
    for iid, rows in contents.items():
        locg = [r for r in rows if r.source == "locg"]
        gcd = [r for r in rows if r.source == "gcd_local"]
        if len(locg) != 1 or len(gcd) != 1 or {locg[0].id, gcd[0].id} != candidates[iid]:
            continue
        # A supplemental API entry matters only when it disputes the Local story.
        comparison = [
            r
            for r in rows
            if r.content_kind in ("story", "unclassified") or r.external_id == gcd[0].external_id
        ]
        if any(
            r.related_issue_external_id
            or r.title_inferred
            or r.content_kind != "story"
            or (locg_kind(r.content_type) if r.source == "locg" else gcd_kind(r.content_type))
            != "story"
            or (r.source in _GCD and r.external_id != gcd[0].external_id)
            for r in comparison
        ):
            continue
        titles = {normalized(r.title or "") for r in comparison}
        if len(titles) > 1 and not titles <= {"", "untitled"}:
            continue
        pairs[iid] = locg[0], gcd[0].external_id
    return set(await _corroborated(db, pairs, contents, locg_scope="story"))


async def _corroborated(
    db: AsyncSession,
    pairs: dict[int, tuple[IssueContent, str]],
    contents: dict[int, list[IssueContent]],
    *,
    locg_scope: str,
) -> dict[int, StoryProof]:
    evidence: dict[tuple[int, str], set[tuple[int, str]]] = defaultdict(set)
    for batch in batched(pairs, 200):
        query = (
            creator_profiles.verified_credits()
            .where(Issue.id.in_(batch), CreatorCredit.content_external_id.is_not(None))
            .with_only_columns(
                Issue.id,
                CreatorCredit.source,
                CreatorCredit.content_external_id,
                CreatorCredit.scope,
                CreatorCredit.profile_id,
                CreatorCredit.role,
            )
        )
        for iid, source, content_id, scope, pid, raw in await db.execute(query):
            role = canonical_role(raw)
            if role not in _ROLES:
                continue
            locg, gcd = pairs[iid]
            if source == "locg" and content_id == locg.external_id and scope == locg_scope:
                evidence[iid, source].add((pid, role))
            if (
                source in _GCD
                and content_id == gcd
                and scope == "story"
                and any(r.source == source and r.external_id == content_id for r in contents[iid])
            ):
                evidence[iid, source].add((pid, role))
    if not evidence:
        return {}

    # The creator graph excludes unclassified, preview and supplemental work.
    roster = await creator_links.evidence(
        db, {pid for rows_ in evidence.values() for pid, _ in rows_}
    )
    groups = creator_links.resolved_groups(roster, creator_links.links(roster))

    def billing(iid: int, source: str) -> set[tuple[int, str]]:
        return {
            (groups[pid][0].id, role)
            for pid, role in evidence[iid, source]
            if pid in groups and pid not in roster.disputed
        }

    result = {}
    for iid, (locg, gcd) in pairs.items():
        # Character appearances are indexed by GCD Local. API-only billing
        # cannot establish that those particular observations are the same.
        for feed in ("gcd_local",) if locg_scope == "story" else _GCD:
            shared = billing(iid, "locg") & billing(iid, feed)
            required = 3 if locg_scope == "story" else 2
            if len({p for p, _ in shared}) >= required and any(r == "writer" for _, r in shared):
                result[iid] = StoryProof(locg.id, locg.external_id, gcd, frozenset(shared))
                break
    return result
