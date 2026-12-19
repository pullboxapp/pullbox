"""Present saved issue credits without changing provider matches or library billing."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import Creator, CreatorCredit, CreatorProfile, Issue, IssueCreator
from pullbox.schemas.metadata_credits import MAX_CREDITS, MetadataCredit
from pullbox.services import creator_artwork, creator_links, creator_profiles
from pullbox.services.creator_match_rules import LABELS, Group, normalized


@dataclass(frozen=True)
class Card:
    name: str
    role: str
    initials: str
    profile_id: int | None
    portrait_id: int | None
    review: bool


def initials(name: str) -> str:
    parts = name.split()
    if not parts:
        return ""
    return (parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")).upper()


def provider_link(person: CreatorProfile) -> tuple[str, str | None]:
    """Only link to a public creator path on the provider's own site."""
    label = f"{LABELS[person.namespace]} #{person.external_id}"
    key = re.escape(person.external_id)
    paths = {
        "metron": r"metron\.cloud/creator/[\w-]+",
        "locg": rf"leagueofcomicgeeks\.com/people/{key}(?:/[\w-]+)?",
        "gcd": rf"www\.comics\.org/creator/{key}",
        "comicvine": rf"comicvine\.gamespot\.com/[\w-]+/4040-{key}",
    }
    url = person.resource_url
    valid = url and re.fullmatch("https://" + paths[person.namespace] + "/?", url)
    return label, url if valid else None


async def issue_cards(db: AsyncSession, issue_id: int) -> list[Card]:
    saved = (
        await db.execute(
            select(Creator.name, Creator.comicvine_id, IssueCreator.role)
            .join(IssueCreator, IssueCreator.creator_id == Creator.id)
            .where(IssueCreator.issue_id == issue_id)
            .order_by(Creator.name, Creator.id)
            .limit(MAX_CREDITS + 1)
        )
    ).all()
    if len(saved) > MAX_CREDITS:
        raise ValueError("Stored creator credits exceed the bounded metadata limit.")
    if not saved:
        return []
    rows = (
        await db.execute(
            creator_profiles.verified_credits()
            .where(Issue.id == issue_id, CreatorCredit.scope.not_in(("preview", "supplement")))
            .with_only_columns(
                CreatorCredit.profile_id,
                CreatorCredit.credited_as,
                CreatorCredit.role,
                CreatorCredit.scope,
            )
            .distinct()
        )
    ).all()
    # Resolve all contributors together rather than rebuilding the identity graph per card.
    groups: dict[int, Group] = {}
    suggested: set[tuple[int, int]] = set()
    if rows:
        roster = await creator_links.evidence(db, {row.profile_id for row in rows})
        edges = creator_links.links(roster)
        groups = creator_links.resolved_groups(roster, edges)
        for edge in edges:
            if edge.state == "suggested" and all(
                any(issue_id in roster.credits[p.id] for p in side)
                for side in (edge.anchor, edge.target)
            ):
                suggested.add((groups[edge.anchor[0].id][0].id, groups[edge.target[0].id][0].id))

    cv: dict[str, int] = {}
    billing: dict[tuple[str, str], set[int]] = defaultdict(set)
    for pid, by, role, scope in rows:
        if pid not in groups:
            continue
        group = groups[pid]
        anchor = group[0].id
        person = next(p for p in group if p.id == pid)
        if person.namespace == "comicvine":
            cv[person.external_id] = anchor
        if not role or role == "other":
            continue
        labels = {role}
        if scope == "cover":
            labels = {"cover", role if role.startswith("cover") else f"cover {role}"}
        for label in labels:
            for name in (person.name, by, *person.aliases):
                billing[normalized(name), label].add(anchor)

    # An explicit ID never falls back to a name. Generic credits need matching
    # billing on this very issue, with no competing group for any saved role.
    cards: list[Card] = []
    linked: dict[int, list[MetadataCredit]] = {}
    counts = Counter(normalized(row.name) for row in saved)
    for name, external_id, raw_role in saved:
        credit = MetadataCredit(name=name, role=raw_role)
        candidates: set[int] = set()
        if external_id is not None:
            if str(external_id) in cv:
                candidates.add(cv[str(external_id)])
        elif counts[normalized(credit.name)] == 1:
            for role in credit.role.split(", "):
                candidates.update(billing.get((normalized(credit.name), role), ()))
        if len(candidates) == 1:
            linked.setdefault(next(iter(candidates)), []).append(credit)
        else:
            review = any(a in candidates and b in candidates for a, b in suggested)
            cards.append(Card(credit.name, credit.role, initials(credit.name), None, None, review))
    cached = await creator_artwork.cached_ids(db, (p for key in linked for p in groups[key]))
    for key, credits in linked.items():
        names = list(dict.fromkeys(c.name for c in credits))
        roles = sorted({r for c in credits for r in c.role.split(", ") if r})
        portrait = next((p.id for p in groups[key] if p.id in cached), None)
        cards.append(
            Card(" / ".join(names), ", ".join(roles), initials(names[0]), key, portrait, False)
        )
    return sorted(cards, key=lambda card: card.name.casefold())
