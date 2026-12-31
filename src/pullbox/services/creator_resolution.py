"""Additional evidence for an existing byline, never for creating or merging profiles."""

import re
import unicodedata
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from itertools import batched, permutations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import (
    CreatorProfile,
    Issue,
    IssueCoverListing,
    IssueCreator,
    IssueVariant,
    IssueVariantCredit,
)
from pullbox.schemas.metadata_credits import canonical_role
from pullbox.services import creator_profiles
from pullbox.services.creator_match_rules import MIN_SHARED_ISSUES, Group, Person, Roster
from pullbox.services.identity_names import normalized

# Direction matters: generic art can support the person's identity, not an
# inference that a penciller inked the work (or vice versa).
RELATED = {
    "editor": {"assistant editor"},
    "assistant editor": {"editor"},
    "artist": {"penciller"},
    "penciller": {"artist"},
    "inker, penciller": {"artist"},
}


async def peer_roles(
    db: AsyncSession, creator_ids: Collection[int]
) -> dict[int, dict[int, set[str]]]:
    """Use the same local creator key; never borrow support from a similar name."""
    result: dict[int, dict[int, set[str]]] = defaultdict(dict)
    for batch in batched(creator_ids, 200):
        query = select(IssueCreator.creator_id, IssueCreator.issue_id, IssueCreator.role).where(
            IssueCreator.creator_id.in_(batch)
        )
        for cid, iid, raw in await db.execute(query):
            result[cid][iid] = {canonical_role(r) for r in raw.split(",")}
    return result


def supported(
    roster: Roster, pid: int, iid: int, name: str, role: str, saved: dict[int, set[str]]
) -> bool:
    """Require two *other* designations with direct, same-profile and exact-role evidence."""
    current = roster.issues.get(iid)
    if not current or pid in roster.disputed:
        return False
    votes = set()
    for other, claims in roster.credits[pid].items():
        if role not in saved.get(other, ()):
            continue
        issue = roster.issues[other]
        key = (issue.series_id, issue.number)
        if key != (current.series_id, current.number) and any(
            c.signal == (role, "main") and normalized(c.credited_as) == name for c in claims
        ):
            votes.add(key)
            if len(votes) >= MIN_SHARED_ISSUES:
                return True
    return False


def corroborated_artist(roster: Roster, group: Group, iid: int, name: str) -> bool:
    """Require direct interior billing by two providers in an already resolved group."""
    if len(group) < 2:
        return False
    sources = {
        person.namespace
        for person in group
        for credit in roster.credits[person.id].get(iid, ())
        if credit.signal == ("artist", "main") and normalized(credit.credited_as) == name
    }
    return len(sources) >= 2


def declined_pair(roster: Roster, group: Group) -> bool:
    """An explicit ID can group profiles after a rejection or undo."""
    for left, right in permutations(group, 2):
        decision = roster.saved.get((left.id, right.id))
        if decision and decision.decision != "confirmed":
            return True
    return False


@dataclass(frozen=True)
class VariantClaim:
    issue_id: int
    person: Person
    byline: str
    role: str
    variant_id: int
    caption: str


def cover_key(name: str) -> str:
    """Compare cover evidence or suggest a role, never merge creator identities."""
    label = normalized(name)
    if label.isascii():
        return label
    # Fold marks on Latin letters only; punctuation elsewhere in a caption is immaterial.
    return re.sub(r"(?<=[a-z])[\u0300-\u036f]+", "", unicodedata.normalize("NFD", label))


type CoverKey = tuple[int, str, str]


@dataclass
class VariantCandidates:
    exact: dict[CoverKey, set[int]] = field(default_factory=lambda: defaultdict(set))
    accented: dict[CoverKey, set[int]] = field(default_factory=dict)


async def variant_claims(db: AsyncSession, ids: Collection[int]) -> list[VariantClaim]:
    result: list[VariantClaim] = []
    for batch in batched(ids, 200):
        query = (
            creator_profiles.verified_variant_credits()
            .where(Issue.id.in_(batch))
            .with_only_columns(
                Issue.id,
                CreatorProfile.id,
                CreatorProfile.namespace,
                CreatorProfile.external_id,
                CreatorProfile.name,
                CreatorProfile.aliases,
                IssueVariantCredit.credited_as,
                IssueVariantCredit.role,
                IssueVariant.id,
                IssueCoverListing.name,
            )
        )
        for iid, pid, ns, ext, name, aliases, by, raw, vid, caption in await db.execute(query):
            person = Person(pid, ns, ext, name, tuple(aliases or ()), None, None)
            result.append(VariantClaim(iid, person, by, raw, vid, caption))
    return result


def variant_candidates(
    claims: list[VariantClaim], groups: dict[int, Group], unresolved: set[tuple[int, str]]
) -> VariantCandidates:
    result = VariantCandidates()
    owners: dict[tuple[int, str], set[tuple[int, int]]] = defaultdict(set)
    for claim in claims:
        person, iid = claim.person, claim.issue_id
        anchor = groups.setdefault(person.id, (person,))[0].id
        plain = cover_key(person.name)
        credited = cover_key(claim.byline)
        if (iid, plain) not in unresolved and (iid, credited) not in unresolved:
            continue
        role = canonical_role(claim.role).removeprefix("cover ")
        labels = {"cover", f"cover {role}"}
        for name in {person.name, claim.byline}:
            owners[iid, cover_key(name)].add((claim.variant_id, anchor))
            for label in labels:
                result.exact[iid, normalized(name), label].add(anchor)

        # A caption can corroborate a structured credit, never supply one.
        if (
            role not in ("", "other")
            and len(plain.split()) >= 2
            and plain == credited
            and re.search(rf"(?<!\w){re.escape(plain)}(?!\w)", cover_key(claim.caption))
        ):
            for label in labels:
                result.accented[iid, plain, label] = {anchor}
    result.accented = {
        key: value for key, value in result.accented.items() if len(owners[key[0], key[1]]) == 1
    }
    return result


def unrelated_owner(roster: Roster, groups: dict[int, Group], anchor: int, other: int) -> bool:
    """A different feed's namesake elsewhere is not a claim on this work."""
    artist, rival = groups[anchor], groups.get(other)
    if not rival or roster.blocker(artist, rival):
        return False
    return not any(
        (a.id, b.id) in roster.saved or (b.id, a.id) in roster.saved for a in artist for b in rival
    )
