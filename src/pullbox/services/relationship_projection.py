"""Resolve saved issue associations without promoting provider observations.

The editor owns the names and roles. A verified issue credit can supply a
navigation target, never another member of the saved list.
"""

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import batched

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models import (
    ContentAppearance,
    Creator,
    CreatorCredit,
    Issue,
    IssueAppearance,
    IssueCreator,
    LibraryCharacter,
)
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.schemas.metadata_credits import MAX_CREDITS, MetadataCredit, canonical_role
from pullbox.schemas.metadata_sources import EditorSource
from pullbox.services import character_links, character_registry, creator_links, creator_profiles
from pullbox.services.creator_match_rules import Group
from pullbox.services.identity_names import normalized
from pullbox.services.metadata_baselines import (
    MetadataBaselineConflictError,
    load_metadata_baselines,
)


@dataclass(frozen=True)
class Policy:
    source: EditorSource | None = None
    cleared: bool = False
    unreadable: bool = False
    external_id: str | None = None
    credits: frozenset[MetadataCredit] = frozenset()

    @property
    def has_provider(self) -> bool:
        return isinstance(self.source, MetadataSource) or self.source == "locg"


async def policies(db: AsyncSession, ids: Sequence[int], key: str) -> dict[int, Policy]:
    result = dict.fromkeys(ids, Policy())
    for batch in batched(ids, 200):
        try:
            saved = await load_metadata_baselines(db, MetadataEntityKind.ISSUE, set(batch))
        except MetadataBaselineConflictError:
            # Never infer a link on an unreadable baseline or affect unrelated issues.
            if len(batch) == 1:
                result[batch[0]] = Policy(unreadable=True)
            else:
                half = len(batch) // 2
                result.update(await policies(db, batch[:half], key))
                result.update(await policies(db, batch[half:], key))
            continue
        for iid, row in saved.items():
            value = getattr(row.snapshot.values, key)
            for origin in row.snapshot.origins:
                if origin.field == key:
                    source = origin.copied_from or origin.source
                    namespace = (
                        source.identity_namespace if isinstance(source, MetadataSource) else source
                    )
                    external = next(
                        (
                            ref.external_id
                            for ref in row.snapshot.identities
                            if ref.namespace == namespace
                        ),
                        None,
                    )
                    result[iid] = Policy(
                        source,
                        cleared=not value,
                        external_id=external,
                        credits=frozenset(value or ()) if key == "credits" else frozenset(),
                    )
                    break
            else:
                result[iid] = Policy(cleared=value == ())
    return result


@dataclass
class Billing:
    linked: dict[int, list[MetadataCredit]] = field(default_factory=dict)
    local: list[tuple[MetadataCredit, bool]] = field(default_factory=list)
    evidence: dict[int, set[str]] = field(default_factory=lambda: defaultdict(set))
    review: set[int] = field(default_factory=set)
    suppressed: set[int] = field(default_factory=set)
    policy: Policy = Policy()

    def roles(self, profile: int) -> set[str]:
        return {role for c in self.linked.get(profile, ()) for role in c.role.split(", ") if role}


type Claim = tuple[int, str, str, str, str, str]
type Saved = tuple[str, int | None, str]


def _billing(
    saved: list[Saved],
    rows: list[Claim],
    groups: dict[int, Group],
    suggestions: set[tuple[int, int]],
    policy: Policy,
) -> Billing:
    if len(saved) > MAX_CREDITS:
        raise ValueError("Stored creator credits exceed the bounded metadata limit.")
    result = Billing(policy=policy)
    cv: dict[str, int] = {}
    billing: dict[tuple[str, str], set[int]] = defaultdict(set)
    preferred: dict[tuple[str, str], set[int]] = defaultdict(set)
    owners: dict[str, set[int]] = defaultdict(set)
    bylines: dict[MetadataCredit, int] = {}
    for pid, by, raw, scope, source, external in rows:
        if pid not in groups or policy.unreadable:
            continue
        group = groups[pid]
        anchor = group[0].id
        person = next(p for p in group if p.id == pid)
        for member in group:
            if member.namespace == "comicvine":
                cv[member.external_id] = anchor
        role = canonical_role(raw)
        if scope == "cover" and not role.startswith("cover"):
            role = f"cover {role}".strip()
        result.evidence[anchor].add(role)
        names = (person.name, by, *person.aliases)
        if source == policy.source and external == policy.external_id:
            for name in names:
                owners[normalized(name)].add(pid)
            if scope == "issue" and role in ("", "other") and by:
                bylines[MetadataCredit(name=by, role=role)] = anchor
        if not raw or raw == "other":
            continue
        for label in {"cover", role} if scope == "cover" else {role}:
            for name in names:
                token = normalized(name), label
                billing[token].add(anchor)
                if source == policy.source:
                    preferred[token].add(anchor)
    for a, b in suggestions:
        if a in result.evidence and b in result.evidence:
            result.review.update((a, b))
    counts = Counter(normalized(row[0]) for row in saved)
    for name, external_id, raw_role in saved:
        credit = MetadataCredit(name=name, role=raw_role)
        candidates: set[int] = set()
        if external_id is not None:
            if str(external_id) in cv:
                candidates.add(cv[str(external_id)])
        elif counts[normalized(credit.name)] == 1:
            if credit.role in ("", "other"):
                # An unspecified role is never a match signal. Only replay an exact
                # accepted byline from a single person on the original provider issue.
                if (
                    credit in policy.credits
                    and credit in bylines
                    and len(owners[normalized(credit.name)]) == 1
                ):
                    candidates.add(bylines[credit])
            else:
                for role in credit.role.split(", "):
                    token = normalized(credit.name), role
                    candidates.update(preferred[token] or billing[token])
        if len(candidates) == 1:
            result.linked.setdefault(next(iter(candidates)), []).append(credit)
        else:
            result.local.append((credit, len(candidates) > 1))
        # A suggestion repeating a saved line is not a second contributor.
        for key in result.review:
            if any(p.name == credit.name for p in groups[key]) and result.evidence[key] == set(
                credit.role.split(", ")
            ):
                result.suppressed.add(key)
    return result


async def creator_memberships(
    db: AsyncSession, ids: Sequence[int], *, choices: dict[int, Policy] | None = None
) -> tuple[dict[int, Billing], dict[int, Group]]:
    data: dict[int, list[Claim]] = defaultdict(list)
    saved: dict[int, list[Saved]] = defaultdict(list)
    for batch in batched(ids, 200):
        query = (
            select(IssueCreator.issue_id, Creator.name, Creator.comicvine_id, IssueCreator.role)
            .join(Creator, Creator.id == IssueCreator.creator_id)
            .where(IssueCreator.issue_id.in_(batch))
            .order_by(Creator.name, Creator.id)
            .limit(len(batch) * MAX_CREDITS + 1)
        )
        for iid, name, ref, role in await db.execute(query):
            saved[iid].append((name, ref, role))
        verified = (
            creator_profiles.verified_credits()
            .where(Issue.id.in_(batch), CreatorCredit.scope.not_in(("preview", "supplement")))
            .with_only_columns(
                Issue.id,
                CreatorCredit.profile_id,
                CreatorCredit.credited_as,
                CreatorCredit.role,
                CreatorCredit.scope,
                CreatorCredit.source,
                IssueExternalIdentity.external_id,
            )
            .distinct()
        )
        for iid, pid, by, role, scope, source, external in await db.execute(verified):
            data[iid].append((pid, by, role, scope, source, external))
    groups: dict[int, Group] = {}
    pending: set[tuple[int, int]] = set()
    if data:
        roster = await creator_links.evidence(db, {r[0] for rows in data.values() for r in rows})
        edges = creator_links.links(roster)
        groups = creator_links.resolved_groups(roster, edges)
        pending = {
            (groups[e.anchor[0].id][0].id, groups[e.target[0].id][0].id)
            for e in edges
            if e.state == "suggested" and not e.blocked
        }
    if choices is None:
        choices = await policies(db, ids, "credits")
    return {i: _billing(saved[i], data[i], groups, pending, choices[i]) for i in ids}, groups


@dataclass
class Cast:
    policy: Policy
    saved: list[tuple[str, int | None]] = field(default_factory=list)
    evidence: set[int] = field(default_factory=set)

    @property
    def linked(self) -> set[int]:
        return {pid for _, pid in self.saved if pid is not None}


async def character_memberships(
    db: AsyncSession, ids: Sequence[int]
) -> tuple[dict[int, Cast], dict[int, character_links.ProfileGroup]]:
    choices = await policies(db, ids, "characters")
    casts = {i: Cast(choices[i]) for i in ids}
    matches: dict[tuple[int, str, str, str], set[int]] = defaultdict(set)
    ids_by_issue: dict[int, set[int]] = defaultdict(set)
    for batch in batched(ids, 200):
        query = (
            character_registry.appearances(include_supplemental=False)
            .where(Issue.id.in_(batch))
            .with_only_columns(
                Issue.id,
                LibraryCharacter.id,
                LibraryCharacter.source,
                LibraryCharacter.external_id,
                LibraryCharacter.name,
                ContentAppearance.name,
                ContentAppearance.alternate_name,
                ContentAppearance.name_external_id,
            )
            .distinct()
        )
        for iid, pid, source, external, primary, credited, alias, name_id in await db.execute(
            query
        ):
            if choices[iid].unreadable:
                continue
            ids_by_issue[iid].add(pid)
            # GCD exports a name-detail key. It is not in the character ID namespace.
            resource_id = name_id if source == "gcd_local" else external
            if resource_id:
                matches[iid, source, "id", resource_id].add(pid)
            if source == "locg" and credited:
                # Reproduce only labels supported by this exact main-story appearance.
                for qualifier in (alias, f"LOCG #{external}"):
                    if qualifier:
                        full = normalized(f"{credited} ({qualifier})")
                        matches[iid, source, "credit", full].add(pid)
            for label in (primary, credited):
                if label:
                    matches[iid, source, "credit", normalized(label)].add(pid)
    groups = (
        await character_links.profile_groups(db, {p for ps in ids_by_issue.values() for p in ps})
        if ids_by_issue
        else {}
    )
    groups.update({group[0].id: group for group in groups.values()})
    for iid, people in ids_by_issue.items():
        casts[iid].evidence = {groups[p][0].id for p in people if p in groups}
    a = IssueAppearance
    for batch in batched(ids, 200):
        rows = (
            select(a.issue_id, a.name, a.source, a.resource_id)
            .where(a.issue_id.in_(batch), a.kind == "characters")
            .order_by(a.issue_id, a.position)
        )
        for iid, name, src, resource in await db.execute(rows):
            selected = src or choices[iid].source
            candidates: set[int] = set()
            if selected:
                kind, value = ("id", resource) if resource else ("credit", normalized(name))
                candidates = {
                    groups[p][0].id for p in matches[iid, selected, kind, value] if p in groups
                }
            casts[iid].saved.append(
                (name, next(iter(candidates)) if len(candidates) == 1 else None)
            )
    return casts, groups
