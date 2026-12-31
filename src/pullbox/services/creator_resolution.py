"""Additional evidence for an existing byline, never for creating or merging profiles."""

from collections import defaultdict
from collections.abc import Collection
from itertools import batched

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import CreatorProfile, Issue, IssueCreator, IssueVariantCredit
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


type VariantClaim = tuple[int, Person, str, str]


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
            )
        )
        for iid, pid, ns, ext, name, aliases, by, raw in await db.execute(query):
            person = Person(pid, ns, ext, name, tuple(aliases or ()), None, None)
            result.append((iid, person, by, raw))
    return result


def variant_candidates(
    claims: list[VariantClaim], groups: dict[int, Group]
) -> dict[tuple[int, str, str], set[int]]:
    result: dict[tuple[int, str, str], set[int]] = defaultdict(set)
    for iid, person, by, raw in claims:
        anchor = groups.setdefault(person.id, (person,))[0].id
        role = canonical_role(raw).removeprefix("cover ")
        for name in (person.name, by):
            for label in {"cover", f"cover {role}"}:
                result[iid, normalized(name), label].add(anchor)
    return result


def unrelated_cover_owner(
    roster: Roster, groups: dict[int, Group], anchor: int, other: int
) -> bool:
    """A different feed's namesake elsewhere is not a claim on this cover."""
    artist, rival = groups[anchor], groups.get(other)
    if not rival or roster.blocker(artist, rival):
        return False
    return not any(
        (a.id, b.id) in roster.saved or (b.id, a.id) in roster.saved for a in artist for b in rival
    )
