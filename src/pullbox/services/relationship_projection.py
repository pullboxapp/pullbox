"""Resolve saved issue associations without promoting provider observations.

The editor owns the names and roles. A verified issue credit can supply a
navigation target, never another member of the saved list.
"""

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import batched

from sqlalchemy import ColumnElement, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models import (
    CharacterOccurrence,
    ContentAppearance,
    Creator,
    CreatorCredit,
    Issue,
    IssueAppearance,
    IssueCharacterDecision,
    IssueCreator,
    IssueCreatorDecision,
    LibraryCharacter,
)
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.schemas.metadata_credits import MAX_CREDITS, MetadataCredit, canonical_role
from pullbox.schemas.metadata_snapshot import RetainedCast
from pullbox.schemas.metadata_sources import EditorSource
from pullbox.services import (
    character_links,
    character_registry,
    creator_links,
    creator_profiles,
    creator_resolution,
    issue_creator_links,
)
from pullbox.services.creator_match_rules import Group, Roster
from pullbox.services.creator_registry import LEGACY_CV
from pullbox.services.creator_resolution import cover_key
from pullbox.services.identity_names import normalized
from pullbox.services.metadata_baselines import (
    MetadataBaselineConflictError,
    load_metadata_baselines,
)
from pullbox.services.story_evidence import inferred_stories


@dataclass(frozen=True)
class Policy:
    source: EditorSource | None = None
    cleared: bool = False
    unreadable: bool = False
    external_id: str | None = None
    credits: frozenset[MetadataCredit] = frozenset()
    overridden: bool = False
    retained: RetainedCast | None = None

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
                        overridden=origin.user_override,
                        retained=origin.retained_cast,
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
    reviews: dict[MetadataCredit, issue_creator_links.Review] = field(default_factory=dict)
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


async def _resolve_remaining(
    db: AsyncSession,
    result: dict[int, Billing],
    groups: dict[int, Group],
    roster: Roster | None,
    saved: dict[int, list[Saved]],
    local_ids: dict[tuple[int, str], int],
    data: dict[int, list[Claim]],
    variants: creator_resolution.VariantCandidates,
) -> None:
    pending: list[tuple[int, MetadataCredit, int]] = []
    peers: set[int] = set()
    for iid, row in result.items():
        if not row.local or row.policy.unreadable or row.policy.cleared or row.policy.overridden:
            continue
        counts = Counter(normalized(s[0]) for s in saved[iid])
        for credit, review in row.local:
            cid = local_ids.get((iid, credit.name))
            if review or cid is None or counts[normalized(credit.name)] != 1:
                continue
            if credit.role in creator_resolution.RELATED and roster:
                peers.add(cid)
            elif not (credit.role == "cover" or credit.role.startswith("cover ")):
                continue
            pending.append((iid, credit, cid))
    if not pending:
        return
    history = await creator_resolution.peer_roles(db, peers)
    owners: dict[str, set[int]] = defaultdict(set)
    cover_owners: dict[str, set[int]] = defaultdict(set)
    disputed: set[int] = set()
    if roster:
        disputed = {groups[p][0].id for p in roster.disputed if p in groups}
        # Primary names and aliases are global; credited-as labels are page-scoped.
        requested = {normalized(c.name) for _, c, _ in pending}
        folded = {cover_key(c.name) for _, c, _ in pending if c.role.startswith("cover")}
        for (_, label), profiles in roster.owners.items():
            plain = cover_key(label) if folded else ""
            if label not in requested and plain not in folded:
                continue
            for pid in profiles:
                anchor = groups[pid][0].id if pid in groups else pid
                owners[label].add(anchor)
                cover_owners[plain].add(anchor)
    bylines: dict[tuple[int, str], set[int]] = defaultdict(set)
    folded_bylines: dict[tuple[int, str], set[int]] = defaultdict(set)
    cover_counts: Counter[tuple[int, str]] = Counter()
    cover_issues = {i for i, c, _ in pending if c.role.startswith("cover")}
    for iid in {i for i, _, _ in pending}:
        if iid in cover_issues:
            cover_counts.update((iid, cover_key(s[0])) for s in saved[iid])
        for pid, by, *_ in data[iid]:
            if pid in groups:
                bylines[iid, normalized(by)].add(groups[pid][0].id)
                if iid in cover_issues:
                    folded_bylines[iid, cover_key(by)].add(groups[pid][0].id)
    for iid, credit, cid in pending:
        row = result[iid]
        name = normalized(credit.name)
        cover = variants.exact.get((iid, name, credit.role))
        if not cover and credit.role.startswith("cover"):
            plain = cover_key(name)
            fallback = variants.accented.get((iid, plain, credit.role))
            if (
                fallback
                and cover_counts[iid, plain] == 1
                and not (cover_owners[plain] - fallback)
                and not (folded_bylines[iid, plain] - fallback)
            ):
                cover = fallback
        scoped = cover
        if roster and credit.role in ("penciller", "inker, penciller"):
            scoped = {
                anchor
                for anchor in owners[name] & row.evidence.keys()
                if creator_resolution.corroborated_artist(roster, groups[anchor], iid, name)
            }
        candidates = scoped or set()
        if (
            not candidates
            and roster
            and credit.role in creator_resolution.RELATED
            and len(owners[name]) == 1
        ):
            for pid, by, raw, scope, source, _ in data[iid]:
                role = canonical_role(raw)
                if (
                    pid in groups
                    and source != LEGACY_CV
                    and scope in ("issue", "story")
                    and role in creator_resolution.RELATED[credit.role]
                    and normalized(by) == name
                    and creator_resolution.supported(roster, pid, iid, name, role, history[cid])
                ):
                    candidates.add(groups[pid][0].id)
        if not candidates:
            continue
        rivals = owners[name] - candidates
        conflict = len(candidates) != 1 or bool(candidates & (row.review | disputed))
        if scoped and roster and not conflict:
            anchor = next(iter(scoped))
            conflict = bool(bylines[iid, name] - scoped) or any(
                other in row.evidence
                or not creator_resolution.unrelated_owner(roster, groups, anchor, other)
                for other in rivals
            )
        elif rivals:
            conflict = True
        if conflict:
            row.local[row.local.index((credit, False))] = (credit, True)
            row.review.update(candidates)
            continue
        anchor = next(iter(candidates))
        if roster and creator_resolution.declined_pair(roster, groups[anchor]):
            continue
        row.local.remove((credit, False))
        row.linked.setdefault(anchor, []).append(credit)


def _apply_decisions(
    row: Billing,
    saved: list[Saved],
    records: list[tuple[int, IssueCreatorDecision | None]],
    claims: list[Claim],
    groups: dict[int, Group],
    review_id: int | None,
) -> None:
    if row.policy.unreadable or row.policy.cleared:
        return
    local = dict(row.local)
    counts = Counter(normalized(s[0]) for s in saved)
    for entry, (cid, record) in zip(saved, records, strict=True):
        name, external, raw = entry
        if external is not None or counts[normalized(name)] != 1:
            continue
        credit = MetadataCredit(name=name, role=raw)
        key = issue_creator_links.fingerprint(entry)
        active = bool(record and record.decision != "undone" and record.credit_key == key)
        if not active and credit not in local:
            continue
        options: tuple[issue_creator_links.Candidate, ...] = ()
        if review_id == cid or (active and record and record.decision == "confirmed"):
            options = issue_creator_links.candidates(
                credit,
                claims,
                groups,
                record.profile_id if record else None,
                record.evidence_key if active and record else None,
            )
        review = issue_creator_links.Review(cid, credit, key, record, options)
        row.reviews[credit] = review
        if not active:
            continue
        # Manual choices supersede derived navigation only, including when
        # another provider starts matching after a Keep local decision.
        for anchor, credits in list(row.linked.items()):
            if credit in credits:
                credits.remove(credit)
                if not credits:
                    del row.linked[anchor]
                break
        row.local = [item for item in row.local if item[0] != credit]
        if selected := review.selected:
            row.linked.setdefault(selected.group[0].id, []).append(credit)
        else:
            row.local.append((credit, False))


async def creator_memberships(
    db: AsyncSession,
    ids: Sequence[int],
    *,
    choices: dict[int, Policy] | None = None,
    review_id: int | None = None,
) -> tuple[dict[int, Billing], dict[int, Group]]:
    data: dict[int, list[Claim]] = defaultdict(list)
    saved: dict[int, list[Saved]] = defaultdict(list)
    records: dict[int, list[tuple[int, IssueCreatorDecision | None]]] = defaultdict(list)
    direct: dict[int, list[Claim]] = defaultdict(list)
    local_ids: dict[tuple[int, str], int] = {}
    proofs = await inferred_stories(db, ids)
    for batch in batched(ids, 200):
        query = (
            select(
                IssueCreator.issue_id,
                Creator.name,
                Creator.comicvine_id,
                IssueCreator.role,
                Creator.id,
                IssueCreatorDecision,
            )
            .select_from(IssueCreator)
            .join(Creator, Creator.id == IssueCreator.creator_id)
            .outerjoin(IssueCreatorDecision)
            .where(IssueCreator.issue_id.in_(batch))
            .order_by(Creator.name, Creator.id)
            .limit(len(batch) * MAX_CREDITS + 1)
        )
        for iid, name, ref, role, cid, decision in await db.execute(query):
            saved[iid].append((name, ref, role))
            records[iid].append((cid, decision))
            if ref is None:
                local_ids[iid, name] = cid
        active: ColumnElement[bool] = CreatorCredit.scope.not_in(("preview", "supplement"))
        stories = [(i, proofs[i].locg_id) for i in batch if i in proofs]
        if stories:
            active = active | (
                (CreatorCredit.source == "locg")
                & (CreatorCredit.scope == "supplement")
                & tuple_(Issue.id, CreatorCredit.content_external_id).in_(stories)
            )
        verified = (
            creator_profiles.verified_credits()
            .where(Issue.id.in_(batch), active)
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
            claim = (pid, by, role, "story" if scope == "supplement" else scope, source, external)
            if scope != "supplement":
                direct[iid].append(claim)
            data[iid].append(claim)
    groups: dict[int, Group] = {}
    pending: set[tuple[int, int]] = set()
    roster = None
    # A variant artist may already belong to a group through work on other issues.
    cover_ids = {i for i, rows in saved.items() if any("cover" in s[2].lower() for s in rows)}
    claims = await creator_resolution.variant_claims(db, cover_ids)
    focus = {r[0] for rows in data.values() for r in rows}
    focus.update(c.person.id for c in claims)
    if focus:
        cover_names = {normalized(n) for c in claims for n in (c.person.name, c.byline)}
        roster = await creator_links.evidence(
            db, focus, require_billing=True, focus_names=cover_names
        )
        edges = creator_links.links(roster)
        groups = creator_links.resolved_groups(roster, edges)
        pending = {
            (groups[e.anchor[0].id][0].id, groups[e.target[0].id][0].id)
            for e in edges
            if e.state == "suggested" and not e.blocked
        }
    if choices is None:
        choices = await policies(db, ids, "credits")
    result = {i: _billing(saved[i], data[i], groups, pending, choices[i]) for i in ids}
    unresolved = {
        (iid, cover_key(credit.name))
        for iid, row in result.items()
        for credit, review in row.local
        if not review and credit.role.startswith("cover")
    }
    variants = creator_resolution.variant_candidates(claims, groups, unresolved)
    await _resolve_remaining(db, result, groups, roster, saved, local_ids, data, variants)
    for i, billing in result.items():
        if billing.local or any(choice for _, choice in records[i]):
            _apply_decisions(billing, saved[i], records[i], direct[i], groups, review_id)
    return result, groups


@dataclass(frozen=True)
class Membership:
    id: int
    name: str
    resource: str | None
    automatic: int | None
    state: str
    profile: int | None
    revision: int


@dataclass
class Cast:
    policy: Policy
    saved: list[tuple[str, int | None]] = field(default_factory=list)
    roles: dict[int, set[str]] = field(default_factory=dict)
    inferred_content_id: int | None = None
    members: dict[str, Membership] = field(default_factory=dict)
    direct: dict[int, str] = field(default_factory=dict)

    @property
    def evidence(self) -> set[int]:
        # Issue-wide appearances can establish an identity without supplying a role.
        return set(self.roles)

    @property
    def linked(self) -> set[int]:
        return {pid for _, pid in self.saved if pid is not None}


async def character_memberships(
    db: AsyncSession, ids: Sequence[int]
) -> tuple[dict[int, Cast], dict[int, character_links.ProfileGroup]]:
    choices = await policies(db, ids, "characters")
    casts = {i: Cast(choices[i]) for i in ids}
    proofs = await inferred_stories(db, ids)
    for i, proof in proofs.items():
        casts[i].inferred_content_id = proof.content_id
    matches: dict[tuple[int, str, str, str], set[int]] = defaultdict(set)
    roles_by_issue: dict[int, dict[int, set[str]]] = defaultdict(dict)
    for batch in batched(ids, 200):
        query = (
            character_registry.appearances(
                include_supplemental=False,
                inferred=frozenset(proofs[i].content_id for i in batch if i in proofs),
            )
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
                ContentAppearance.role,
                ContentAppearance.content_id,
                LibraryCharacter.universe_id,
                IssueExternalIdentity.external_id,
                CharacterOccurrence.identity_id,
                CharacterOccurrence.parent_id,
                CharacterOccurrence.edition_parent_external_id,
            )
            .distinct()
        )
        for (
            iid,
            pid,
            source,
            external,
            primary,
            credited,
            alias,
            name_id,
            role,
            content,
            universe,
            issue_key,
            link,
            parent,
            edition,
        ) in await db.execute(query):
            if choices[iid].unreadable:
                continue
            roles = roles_by_issue[iid].setdefault(pid, set())
            if role:
                roles.add(role)
            # Inferred entries can explain existing labels, but never authorize a new choice.
            if content is None or content != casts[iid].inferred_content_id:
                casts[iid].direct[pid] = issue_creator_links.fingerprint(
                    (iid, pid, source, external, universe, issue_key, link, parent, edition)
                )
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
        await character_links.profile_groups(db, {p for ps in roles_by_issue.values() for p in ps})
        if roles_by_issue
        else {}
    )
    groups.update({group[0].id: group for group in groups.values()})
    for iid, people in roles_by_issue.items():
        for pid, labels in people.items():
            if pid in groups:
                casts[iid].roles.setdefault(groups[pid][0].id, set()).update(labels)
    a = IssueAppearance
    d = IssueCharacterDecision
    for batch in batched(ids, 200):
        rows = (
            select(
                a.issue_id,
                a.name,
                a.source,
                a.resource_id,
                a.id,
                d.decision,
                d.profile_id,
                d.evidence_key,
                d.revision,
            )
            .outerjoin(d, d.appearance_id == a.id)
            .where(a.issue_id.in_(batch), a.kind == "characters")
            .order_by(a.issue_id, a.position)
        )
        for iid, name, src, resource, aid, decision, profile, proof_key, rev in await db.execute(
            rows
        ):
            selected = src or choices[iid].source
            if not selected and (kept := choices[iid].retained) and name in kept.names:
                selected = kept.source
            candidates: set[int] = set()
            if selected:
                kind, value = ("id", resource) if resource else ("credit", normalized(name))
                candidates = {
                    groups[p][0].id for p in matches[iid, selected, kind, value] if p in groups
                }
            cast = casts[iid]
            automatic = next(iter(candidates)) if len(candidates) == 1 else None
            resolved = automatic
            state = "pending"
            if decision == "local":
                state, resolved = "local", None
            elif decision == "confirmed":
                if profile in groups and proof_key and cast.direct.get(profile) == proof_key:
                    state, resolved = "confirmed", groups[profile][0].id
                else:
                    state, resolved = "stale", None
            cast.members[name] = Membership(
                aid, name, resource, automatic, state, profile, rev or 0
            )
            cast.saved.append((name, resolved))
    return casts, groups
