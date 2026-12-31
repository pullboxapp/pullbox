"""Build reversible groups directly from verified billing and explicit person IDs."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from pullbox.core.featured_names import resource_id
from pullbox.core.issue_numbers import format_issue_number
from pullbox.models import CreatorCredit as Credit
from pullbox.models import CreatorMatch, CreatorProfile, Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services import creator_profiles
from pullbox.services.creator_match_rules import (
    LABELS,
    Evidence,
    Group,
    IssueRef,
    Pair,
    Person,
    Roster,
    initial_key,
    key,
    normalized,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass
class Link:
    anchor: Group
    target: Group
    reason: str
    blocked: str
    saved: CreatorMatch | None

    @property
    def automatic(self) -> bool:
        return not self.saved and not self.reason and not self.blocked

    @property
    def state(self) -> str:
        if self.saved and self.saved.decision != "undone":
            return self.saved.decision
        return "confirmed" if self.automatic else "suggested"

    @property
    def active(self) -> bool:
        return self.state == "confirmed" and not self.blocked


def _explicit(people: dict[int, Person]) -> tuple[dict[int, Group], set[int]]:
    by_id = {(p.namespace, p.external_id): p for p in people.values()}
    claims: dict[tuple[str, str], list[int]] = defaultdict(list)
    for p in people.values():
        for ns in ("comicvine", "gcd"):
            if claim := p.claim(ns):
                claims[ns, claim].append(p.id)
    groups: dict[int, Group] = {p.id: (p,) for p in people.values()}
    disputed = set()
    for ref, owners in claims.items():
        target = by_id.get(ref)
        if len(owners) != 1:
            disputed.update(owners)
            if target:
                disputed.add(target.id)
        elif target:
            groups[owners[0]] += groups.pop(target.id)
    return groups, disputed


def _focus(roster: Roster, profiles: set[int]) -> set[int]:
    # Follow the same primary-name candidates as the library-wide comparison.
    by_name: dict[str, set[int]] = defaultdict(set)
    related: dict[int, set[int]] = defaultdict(set)
    for anchor, group in roster.groups.items():
        for p in group:
            by_name[initial_key(normalized(p.name))].add(p.id)
            related[p.id].add(anchor)
            related[anchor].add(p.id)
    for left, right in roster.saved:
        related[left].add(right)
        related[right].add(left)
    for members in by_name.values():
        base = min(members)
        related[base].update(members)
        for member in members:
            related[member].add(base)
    ids = set()
    pending = profiles.copy()
    while pending:
        current = pending.pop()
        if current in ids:
            continue
        ids.add(current)
        pending.update(related[current] - ids)
    return ids


async def evidence(
    db: AsyncSession,
    focus: int | set[int] | None = None,
    *,
    require_billing: bool = False,
    focus_names: set[str] | None = None,
) -> Roster:
    profiles = creator_profiles.verified().with_only_columns(
        CreatorProfile.id,
        CreatorProfile.namespace,
        CreatorProfile.external_id,
        CreatorProfile.name,
        CreatorProfile.aliases,
        CreatorProfile.checked_at,
        CreatorProfile.metron_cv_id,
        CreatorProfile.metron_gcd_id,
    )
    people = {}
    for pid, ns, ext, name, aliases, checked, cv, gcd in await db.execute(profiles):
        valid = ns == "metron" and checked is not None
        people[pid] = Person(
            pid,
            ns,
            ext,
            name,
            tuple(aliases or []),
            resource_id(cv) if valid else None,
            resource_id(gcd) if valid else None,
        )
    groups, disputed = _explicit(people)
    saved = {
        (s.anchor_id, s.target_id): s
        for s in await db.scalars(select(CreatorMatch).execution_options(populate_existing=True))
    }
    roster = Roster(groups, disputed, saved)
    for p in people.values():
        for name in (p.name, *p.aliases):
            roster.register(p, name)
    query = (
        creator_profiles.verified_credits()
        .where(Credit.scope.not_in(("supplement", "preview")))
        .with_only_columns(
            Credit.profile_id,
            Issue.id,
            Issue.series_id,
            Series.title,
            Issue.issue_number_text,
            Issue.issue_number,
            Credit.role,
            Credit.scope,
            Credit.source,
            Credit.cover_upc,
            Credit.credited_as,
            Credit.identity_id,
            func.coalesce(Credit.parent_id, -Credit.edition_event_id),
            IssueExternalIdentity.revision,
            func.coalesce(SeriesExternalIdentity.revision, Credit.edition_revision),
            Credit.content_external_id,
        )
    )
    if focus is not None:
        profiles_in_scope = {focus} if isinstance(focus, int) else focus.copy()
        # Variant-only artists have no main billing to seed the usual name lookup.
        if focus_names:
            for (_, name), owners in roster.owners.items():
                if name in focus_names:
                    profiles_in_scope.update(owners)
        ids = _focus(roster, profiles_in_scope)
        roster.groups = {k: g for k, g in groups.items() if k in ids}
        roster.saved = {k: r for k, r in saved.items() if set(k) & ids}
        if len(roster.groups) < 2 and not require_billing:
            return roster
        query = query.where(Credit.profile_id.in_(ids))
    async for (
        pid,
        iid,
        sid,
        title,
        number,
        num,
        role,
        scope,
        source,
        upc,
        by,
        identity,
        parent,
        revision,
        parent_revision,
        content_id,
    ) in await db.stream(query.execution_options(yield_per=500)):
        if pid not in people:
            continue
        roster.issues[iid] = IssueRef(iid, sid, title, number or format_issue_number(num))
        roster.credits[pid][iid].add(
            Evidence(
                role,
                scope,
                source,
                upc or "",
                by,
                identity,
                parent,
                revision,
                parent_revision,
                content_id or "",
            )
        )
        if by:
            roster.names[pid].add(normalized(by))
    return roster


def _rank(group: Group) -> tuple[int, int]:
    return list(LABELS).index(group[0].namespace), group[0].id


def links(roster: Roster) -> list[Link]:
    """One direct decision per provider, never infer A=C from A=B and B=C."""
    groups = roster.groups
    owners = {p.id: k for k, g in groups.items() for p in g}
    adjacent: dict[int, set[int]] = defaultdict(set)
    reasons: dict[frozenset[int], str] = {}
    strong: dict[int, set[int]] = defaultdict(set)
    decisions: dict[Pair, CreatorMatch] = {}
    pinned: set[int] = set()
    for saved_pair, review in roster.saved.items():
        left, right = (owners.get(i) for i in saved_pair)
        if left is not None and right is not None and left != right:
            decisions[left, right] = review
            pinned.add(left)
    for a, b in roster.pairs() | set(decisions):
        adjacent[a].add(b)
        adjacent[b].add(a)
        reason = roster.reason(groups[a], groups[b])
        reasons[frozenset((a, b))] = reason
        if not reason and not roster.blocker(groups[a], groups[b]):
            strong[a].add(b)
            strong[b].add(a)

    # Prioritize reviewed anchors, then the strongest independent evidence.
    order = sorted(adjacent, key=lambda k: (k not in pinned, -len(strong[k]), _rank(groups[k])))
    occupied: set[int] = set()
    result = []
    considered: set[frozenset[int]] = set()
    shown: dict[int, set[int]] = defaultdict(set)
    for a in order:
        if a in occupied:
            continue
        root = groups[a]
        joined = root
        peers = sorted(
            adjacent[a],
            key=lambda b: (
                not ((a, b) in decisions and decisions[a, b].decision == "confirmed"),
                b not in strong[a],
                _rank(groups[b]),
            ),
        )
        for b in peers:
            pair = frozenset((a, b))
            record = decisions.get((a, b))
            if pair in considered or (b, a) in decisions or (b in occupied and not record):
                continue
            considered.add(pair)
            # Keep a three-provider suggestion on one card. Undo must not be
            # bypassed by grouping both alternatives through a third profile.
            if not record and any(
                root_id in pinned or b not in strong[a] for root_id in shown[a] & shown[b]
            ):
                continue
            shown[b].add(a)
            target = groups[b]
            reason = reasons[pair]
            blocked = roster.blocker(joined, target)
            if b in occupied or b in pinned:
                blocked = "Already part of another reviewed group. Undo that link first."
            if record:
                if record.decision == "undone":
                    reason = "Previously undone. Confirm manually to link."
                elif record.scope_key != key(root, target):
                    blocked = "The provider identities changed. Undo this decision to review again."
                elif not (roster.billing(root).keys() & roster.billing(target).keys()):
                    blocked = "No shared credits remain."
            item = Link(root, target, reason, blocked, record)
            if item.active:
                joined += target
                occupied.add(b)
            result.append(item)
        if joined != root:
            occupied.add(a)
    return result


def resolved_groups(roster: Roster, edges: list[Link]) -> dict[int, Group]:
    """Index each confirmed group once, retaining the same anchor from any member."""
    groups = roster.groups.copy()
    for edge in edges:
        if edge.active:
            groups[edge.anchor[0].id] += edge.target
            del groups[edge.target[0].id]
    return {p.id: group for group in groups.values() for p in group}


async def resolve_group(db: AsyncSession, profile_id: int) -> tuple[CreatorProfile, ...]:
    roster = await evidence(db, profile_id)
    group = resolved_groups(roster, links(roster)).get(profile_id)
    if not group:
        # A variant-only artist can be navigated without making their cover a
        # primary issue credit or using it to infer a cross-provider merger.
        person = await db.scalar(
            creator_profiles.verified_variant_credits()
            .where(CreatorProfile.id == profile_id)
            .with_only_columns(CreatorProfile)
        )
        return (person,) if person else ()
    ids = [p.id for p in group]
    people = {
        p.id: p
        for p in await db.scalars(creator_profiles.verified().where(CreatorProfile.id.in_(ids)))
    }
    return tuple(people[i] for i in ids) if people.keys() == set(ids) else ()
