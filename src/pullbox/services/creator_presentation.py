"""Present verified issue billing alongside library credits, without persisting a merge."""

import re
from collections import Counter
from dataclasses import dataclass, replace

from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import CreatorProfile
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.schemas.metadata_sources import MetadataDomain
from pullbox.services import creator_artwork, creator_profiles
from pullbox.services.creator_match_rules import LABELS, Group, normalized
from pullbox.services.issue_creator_links import Review
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.relationship_projection import creator_memberships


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
    decisions: tuple[Review, ...] = ()
    bylines: tuple[MetadataCredit, ...] = ()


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
        bylines=tuple(saved),
    )


async def issue_cards(db: AsyncSession, issue_id: int) -> list[Card]:
    memberships, groups = await creator_memberships(db, [issue_id])
    billing = memberships[issue_id]
    cards = [
        Card(
            c.name,
            c.role,
            initials(c.name),
            None,
            None,
            review,
            decisions=(billing.reviews[c],) if c in billing.reviews else (),
        )
        for c, review in billing.local
    ]
    keys = set(billing.linked) | (billing.evidence.keys() - billing.suppressed)
    if keys:
        policies = await read_source_policies(db)
        core = creator_profiles.provider_ranks(policies, MetadataDomain.CORE)
        art = creator_profiles.provider_ranks(policies, MetadataDomain.ARTWORK)
        cached = await creator_artwork.cached_ids(db, (p for key in keys for p in groups[key]))
        for key in sorted(keys):
            additional = key not in billing.linked
            card = _provider_card(
                groups[key],
                billing.linked.get(key, []),
                billing.evidence[key] if additional else None,
                core,
                art,
                cached,
                key in billing.review,
            )
            decisions = tuple(
                billing.reviews[c] for c in billing.linked.get(key, ()) if c in billing.reviews
            )
            cards.append(replace(card, additional=additional, decisions=decisions))
    # Only disambiguate names that repeat. Never collapse unconfirmed people by spelling.
    names_seen = Counter(normalized(c.name) for c in cards)
    cards = [
        replace(
            c, provider=(c.provider or "Library") if names_seen[normalized(c.name)] > 1 else None
        )
        for c in cards
    ]
    return sorted(cards, key=lambda card: (card.additional, card.name.casefold()))
