"""Present verified issue billing alongside library credits, without persisting a merge."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass, replace

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import MetadataEntityKind
from pullbox.models import Creator, CreatorCredit, CreatorProfile, Issue, IssueCreator
from pullbox.schemas.metadata_credits import MAX_CREDITS, MetadataCredit
from pullbox.schemas.metadata_sources import MetadataDomain
from pullbox.services import creator_artwork, creator_links, creator_profiles
from pullbox.services.creator_match_rules import LABELS, Group, normalized
from pullbox.services.metadata_baselines import (
    MetadataBaselineConflictError,
    load_metadata_baseline,
)
from pullbox.services.metadata_sources import read_source_policies


@dataclass(frozen=True)
class Card:
    name: str
    role: str
    initials: str
    profile_id: int | None
    portrait_id: int | None
    review: bool
    provider: str | None = None
    additional: bool = False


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


async def _credit_policy(db: AsyncSession, issue_id: int) -> tuple[bool, str | None] | None:
    try:
        baseline = await load_metadata_baseline(db, MetadataEntityKind.ISSUE, issue_id)
    except MetadataBaselineConflictError:
        # If the lock cannot be read, only present saved library credits.
        return None
    if baseline:
        for origin in baseline.snapshot.origins:
            if origin.field == "credits":
                source = origin.copied_from or origin.source
                return origin.user_override, str(source) if source else None
    return False, None


def _role(role: str, scope: str) -> str:
    if scope != "cover" or role.startswith("cover"):
        return role
    return f"cover {role}" if role else "cover"


def _provider_card(
    group: Group,
    saved: list[MetadataCredit],
    extra_roles: set[str] | None,
    core: dict[str, int],
    art: dict[str, int],
    cached: set[int],
    review: bool,
) -> Card:
    primary = min(group, key=lambda p: (core.get(p.namespace, 1002), p.namespace))
    portrait = min(
        (p for p in group if p.id in cached),
        key=lambda p: (art.get(p.namespace, 1002), p.namespace),
        default=None,
    )
    names = list(dict.fromkeys(c.name for c in saved))
    labels = {r for c in saved for r in c.role.split(", ") if r}
    if extra_roles is not None:
        # Keep custom billing, but don't repeat provider spelling variants.
        canonical = {normalized(p.name) for p in group}
        names = [primary.name, *(n for n in names if normalized(n) not in canonical)]
        labels.update(r for r in extra_roles if r)
        if any(r.startswith("cover ") for r in labels):
            labels.discard("cover")
    return Card(
        " / ".join(names),
        ", ".join(sorted(labels)),
        initials(names[0]),
        group[0].id,
        portrait.id if portrait else None,
        review,
        LABELS[primary.namespace],
    )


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
    policy = await _credit_policy(db, issue_id)
    locked, saved_source = policy or (True, None)
    rows = (
        await db.execute(
            creator_profiles.verified_credits()
            .where(Issue.id == issue_id, CreatorCredit.scope.not_in(("preview", "supplement")))
            .with_only_columns(
                CreatorCredit.profile_id,
                CreatorCredit.credited_as,
                CreatorCredit.role,
                CreatorCredit.scope,
                CreatorCredit.source,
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
    preferred: dict[tuple[str, str], set[int]] = defaultdict(set)
    roles: dict[int, set[str]] = defaultdict(set)
    for pid, by, role, scope, source in rows:
        if pid not in groups:
            continue
        group = groups[pid]
        anchor = group[0].id
        person = next(p for p in group if p.id == pid)
        if person.namespace == "comicvine":
            cv[person.external_id] = anchor
        scoped = _role(role, scope)
        roles[anchor].add(scoped)
        if not role or role == "other":
            continue
        labels = {"cover", scoped} if scope == "cover" else {role}
        for label in labels:
            for name in (person.name, by, *person.aliases):
                billing[normalized(name), label].add(anchor)
                if source == saved_source:
                    preferred[normalized(name), label].add(anchor)

    # An explicit ID never falls back to a name. Generic credits need matching
    # billing on this very issue, with no competing group for any saved role.
    cards: list[Card] = []
    linked: dict[int, list[MetadataCredit]] = {}
    saved_billing: set[tuple[str, str]] = set()
    counts = Counter(normalized(row.name) for row in saved)
    for name, external_id, raw_role in saved:
        credit = MetadataCredit(name=name, role=raw_role)
        saved_billing.add((credit.name, credit.role))
        candidates: set[int] = set()
        if external_id is not None:
            if str(external_id) in cv:
                candidates.add(cv[str(external_id)])
        elif counts[normalized(credit.name)] == 1:
            sourced: set[int] = set()
            for role in credit.role.split(", "):
                candidates.update(billing.get((normalized(credit.name), role), ()))
                sourced.update(preferred.get((normalized(credit.name), role), ()))
            if sourced:
                candidates = sourced
        if len(candidates) == 1:
            linked.setdefault(next(iter(candidates)), []).append(credit)
        else:
            review = any(a in candidates and b in candidates for a, b in suggested)
            # The saved label is already represented. Do not guess which profile
            # owns it, or add a third copy of the same name and role.
            if (
                not locked
                and review
                and all(
                    groups[k][0].name == credit.name and roles[k] == set(credit.role.split(", "))
                    for k in candidates
                )
            ):
                continue
            cards.append(Card(credit.name, credit.role, initials(credit.name), None, None, review))
    keys = set(linked) if policy is None else set(roles)
    review_ids = {i for pair in suggested for i in pair}
    if locked:
        # Deduplicate the displayed billing, not provider identities. Only a
        # confirmed link can attach a profile to a saved library credit.
        keys = {
            key
            for key in keys
            if key in linked
            or key not in review_ids
            or not any(
                (person.name, ", ".join(sorted(roles[key]))) in saved_billing
                for person in groups[key]
            )
        }
    if keys:
        policies = await read_source_policies(db)
        core = creator_profiles.provider_ranks(policies, MetadataDomain.CORE)
        art = creator_profiles.provider_ranks(policies, MetadataDomain.ARTWORK)
        cached = await creator_artwork.cached_ids(db, (p for key in keys for p in groups[key]))
        for key in sorted(keys):
            additional = locked and key not in linked
            card = _provider_card(
                groups[key],
                linked.get(key, []),
                None if locked and not additional else roles[key],
                core,
                art,
                cached,
                key in review_ids,
            )
            cards.append(replace(card, additional=True) if additional else card)
    # Only disambiguate names that repeat. Never collapse unconfirmed people by spelling.
    names_seen = Counter(normalized(c.name) for c in cards)
    cards = [
        replace(
            c, provider=(c.provider or "Library") if names_seen[normalized(c.name)] > 1 else None
        )
        for c in cards
    ]
    return sorted(cards, key=lambda card: (card.additional, card.name.casefold()))
