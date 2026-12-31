"""Issue-scoped creator choices. Never edit a provider profile or its billing."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import TYPE_CHECKING

from sqlalchemy import select

from pullbox.core.archive_metadata_fields import xml_role_labels
from pullbox.core.metroninfo_schema import metron_credit_roles
from pullbox.models import (
    Creator,
    CreatorCredit,
    CreatorProfile,
    Issue,
    IssueCreator,
    IssueCreatorDecision,
    IssueExternalIdentity,
)
from pullbox.schemas.metadata_credits import (
    CreatorAssignments,
    CreatorOption,
    CreatorOptions,
    CreditRoleSuggestion,
    MetadataCredit,
    canonical_role,
    parse_credits,
)
from pullbox.services import creator_profiles
from pullbox.services.creator_match_rules import LABELS, Person
from pullbox.services.creator_registry import LEGACY_CV
from pullbox.services.creator_resolution import cover_key
from pullbox.services.identity_names import normalized
from pullbox.services.issue_creator_links import candidates, editor_evidence, fingerprint, target
from pullbox.services.metadata_credits import write_issue_credits

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.relationship_projection import Claim


def roles() -> dict[str, dict[str, str]]:
    issue = {canonical_role(r): r for r in metron_credit_roles() if r != "Cover"}
    cover = {"cover": "Cover (unspecified)"}
    for role in ("Artist", "Penciller", "Inker", "Colorist"):
        cover["cover " + canonical_role(role)] = role
    return {"issue": issue, "cover": cover}


def _role_suggestions(
    saved: tuple[MetadataCredit, ...],
    claims: dict[int, list[Claim]],
    people: dict[int, tuple[str, str]],
    excluded: set[str],
) -> dict[str, CreditRoleSuggestion]:
    """Same-issue byline evidence may suggest a role, never a profile link."""
    assists = {"assistant, colorist": "color assists", "assistant, inker": "ink assists"}
    counts = Counter(cover_key(c.name) for c in saved)
    proposed = {
        cover_key(c.name): (c.name, assists[c.role])
        for c in saved
        if c.role in assists and c.name not in excluded and counts[cover_key(c.name)] == 1
    }
    if not proposed:
        return {}
    evidence: dict[str, set[tuple[int, str]]] = defaultdict(set)
    for entries in claims.values():
        for pid, byline, role, scope, _, _ in entries:
            if scope not in ("story", "issue"):
                continue
            candidate = proposed.get(cover_key(byline))
            if candidate and canonical_role(role) == candidate[1]:
                evidence[candidate[0]].add((pid, byline))
    result = {}
    for name, role in proposed.values():
        if len(evidence[name]) == 1:
            pid, byline = next(iter(evidence[name]))
            ns, eid = people[pid]
            result[name] = CreditRoleSuggestion(role=role, source=f"{LABELS[ns]} #{eid}: {byline}")
    return result


async def _options(
    db: AsyncSession,
    issue_id: int,
) -> tuple[
    CreatorOptions, dict[int, list[Claim]], dict[int, tuple[str, str]], tuple[MetadataCredit, ...]
]:
    query = (
        creator_profiles.verified_credits()
        .where(
            Issue.id == issue_id,
            CreatorCredit.scope.in_(("issue", "story", "production", "cover")),
            CreatorCredit.source != LEGACY_CV,
        )
        .with_only_columns(
            CreatorProfile.id,
            CreatorProfile.namespace,
            CreatorProfile.external_id,
            CreatorProfile.name,
            CreatorProfile.aliases,
            CreatorCredit.credited_as,
            CreatorCredit.role,
            CreatorCredit.scope,
            CreatorCredit.source,
            IssueExternalIdentity.external_id,
        )
    )
    claims: dict[int, list[Claim]] = defaultdict(list)
    people: dict[int, tuple[str, str]] = {}
    names: dict[int, str] = {}
    aliases: dict[int, set[str]] = defaultdict(set)
    for pid, ns, eid, name, aka, by, role, scope, source, external in await db.execute(query):
        people[pid] = ns, eid
        names[pid] = name
        aliases[pid].update(aka or ())
        if by:
            aliases[pid].add(by)
        claims[pid].append((pid, by, role, scope, source, external))
    profiles = tuple(
        CreatorOption(
            id=pid,
            name=names[pid],
            label=f"{LABELS[ns]} #{eid}",
            aliases=tuple(sorted(aliases[pid] - {names[pid]})),
            targets=tuple(sorted({target(canonical_role(c[2]), c[3]) for c in claims[pid]})),
            roles=tuple(sorted({c[2] for c in claims[pid]})),
        )
        for pid, (ns, eid) in sorted(
            people.items(), key=lambda pair: (names[pair[0]].casefold(), pair[0])
        )
    )
    saved = (
        await db.execute(
            select(
                Creator.name,
                Creator.comicvine_id,
                IssueCreator.creator_id,
                IssueCreator.role,
                IssueCreatorDecision.revision,
                IssueCreatorDecision.decision,
                IssueCreatorDecision.profile_id,
                IssueCreatorDecision.evidence_key,
                IssueCreatorDecision.credit_key,
            )
            .select_from(IssueCreator)
            .join(Creator, Creator.id == IssueCreator.creator_id)
            .outerjoin(IssueCreatorDecision)
            .where(IssueCreator.issue_id == issue_id)
            .order_by(IssueCreator.creator_id)
        )
    ).all()
    revision = fingerprint(
        (issue_id, profiles, sorted(c for entries in claims.values() for c in entries), saved)
    )
    assigned: dict[str, int | None] = {}
    stale = []
    for row in saved:
        if row.decision not in ("local", "confirmed") or row.credit_key != fingerprint(
            (row.name, row.comicvine_id, row.role)
        ):
            continue
        if row.decision == "local":
            assigned[row.name] = None
            continue
        pid = row.profile_id
        if pid in people:
            ns, eid = people[pid]
            person = Person(pid, ns, eid, names[pid], tuple(aliases[pid]), None, None)
            options_for_credit = candidates(
                MetadataCredit(name=row.name, role=row.role),
                claims[pid],
                {pid: (person,)},
                pid,
                row.evidence_key,
            )
            if any(o.evidence_key == row.evidence_key for o in options_for_credit):
                assigned[row.name] = pid
                continue
        stale.append(row.name)
    counts = Counter(normalized(row.name) for row in saved)
    identified = tuple(
        row.name
        for row in saved
        if row.comicvine_id is not None or counts[normalized(row.name)] > 1
    )
    current = parse_credits([MetadataCredit(name=row.name, role=row.role) for row in saved])
    return (
        CreatorOptions(
            revision=revision,
            profiles=profiles,
            roles=roles(),
            xml_aliases=xml_role_labels(),
            role_suggestions=_role_suggestions(current, claims, people, {*assigned, *stale}),
            assigned=assigned,
            identified=identified,
            stale=tuple(stale),
        ),
        claims,
        people,
        current,
    )


async def options(db: AsyncSession, issue_id: int) -> CreatorOptions:
    view, _, _, _ = await _options(db, issue_id)
    return view


async def validate(
    db: AsyncSession,
    issue_id: int,
    credits: tuple[MetadataCredit, ...],
    billing: CreatorAssignments,
) -> dict[str, str | None]:
    view, claims, people, saved = await _options(db, issue_id)
    if view.revision != billing.revision:
        raise ValueError("Creator evidence changed. Reopen the issue editor before saving.")
    by_name = {c.name: c for c in credits}
    original = {c.name: set(c.role.split(", ")) for c in saved}
    counts = Counter(normalized(c.name) for c in credits)
    for credit in credits:
        if credit in saved and credit.name not in billing.profiles:
            continue
        if not credit.role or any(
            r not in view.roles[target(r)] and r not in original.get(credit.name, set())
            for r in credit.role.split(", ")
        ):
            raise ValueError("Select a supported role for each creator.")
    keys: dict[str, str | None] = {}
    for name, pid in billing.profiles.items():
        if name not in by_name or counts[normalized(name)] != 1:
            raise ValueError("Use one unambiguous credited name for each creator.")
        credit = by_name[name]
        if name in view.identified and pid != "auto":
            raise ValueError(
                "This credited name already identifies a creator. Use a distinct byline."
            )
        key = None
        if isinstance(pid, int) and (
            pid not in people or not (key := editor_evidence(credit, *people[pid], claims[pid]))
        ):
            raise ValueError("Select a verified profile for the credit target or keep it local.")
        keys[name] = key
    return keys


async def save(
    db: AsyncSession,
    issue_id: int,
    credits: tuple[MetadataCredit, ...] | None,
    billing: CreatorAssignments | None,
) -> None:
    if not billing:
        await write_issue_credits(db, {issue_id: credits})
        return
    keys = await validate(db, issue_id, credits or (), billing)
    await write_issue_credits(db, {issue_id: credits})
    if not keys:
        return
    query = (
        select(
            Creator.id, Creator.name, Creator.comicvine_id, IssueCreator.role, IssueCreatorDecision
        )
        .select_from(IssueCreator)
        .join(Creator, Creator.id == IssueCreator.creator_id)
        .outerjoin(IssueCreatorDecision)
        .where(IssueCreator.issue_id == issue_id, Creator.name.in_(keys))
    )
    seen: set[str] = set()
    for cid, name, cv, raw, record in await db.execute(query):
        choice = billing.profiles[name]
        if name in seen or (cv is not None and choice != "auto"):
            raise ValueError(
                "This credited name already identifies a creator. Use a distinct byline."
            )
        seen.add(name)
        if choice == "auto":
            if record:
                record.decision = "undone"
                record.profile_id = record.evidence_key = None
                record.revision += 1
            continue
        if record is None:
            record = IssueCreatorDecision(issue_id=issue_id, creator_id=cid, revision=0)
            db.add(record)
        record.profile_id = choice
        record.decision = "confirmed" if record.profile_id else "local"
        record.credit_key = fingerprint((name, cv, raw))
        record.evidence_key = keys[name]
        record.revision += 1
    if seen != keys.keys():
        raise ValueError("Creator credits changed. Reopen the issue editor before saving.")
    await db.flush()
