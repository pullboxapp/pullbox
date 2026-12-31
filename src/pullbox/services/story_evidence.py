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
            if source == "locg" and content_id == locg.external_id and scope == "supplement":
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
        for feed in _GCD:
            shared = billing(iid, "locg") & billing(iid, feed)
            if len({p for p, _ in shared}) >= 2 and any(r == "writer" for _, r in shared):
                result[iid] = StoryProof(locg.id, locg.external_id, gcd, frozenset(shared))
                break
    return result
