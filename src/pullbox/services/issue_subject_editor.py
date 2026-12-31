"""Issue-only team, location and universe choices. Never rename a shared subject."""

from typing import Any

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models import LibrarySubject as Subject
from pullbox.models import SubjectMembership as Link
from pullbox.schemas.issue_subjects import (
    SubjectAssignments,
    SubjectMember,
    SubjectOptions,
)
from pullbox.services import editor_observations, subject_registry, subject_relationships
from pullbox.services.issue_creator_links import fingerprint
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState
from pullbox.services.subject_evidence import FIELDS, Candidate, Pair, Proof, collect

type Row = tuple[str, str, str | None]
type Changes = dict[Row, Candidate | None]


async def _evidence(db: AsyncSession, state: SeriesRefreshState) -> Proof:
    issue = state.issues[0]
    iid = issue.local_id
    links = {r.namespace: r.external_id for r in issue.identities}
    parents = {r.namespace: r.external_id for r in state.series.identities}
    if (
        (edition := state.series.edition)
        and edition.issue_id == iid
        and links.get(IdentityNamespace.LOCG) == edition.external_id
    ):
        parents.setdefault(IdentityNamespace.LOCG, edition.parent_id)
    proof = Proof(
        links, parents, await editor_observations.issue_bindings(db, iid, state.series.local_id)
    )
    await collect(db, {iid: proof}, {iid})
    return proof


async def _inspect(
    db: AsyncSession, state: SeriesRefreshState
) -> tuple[dict[str, SubjectOptions], dict[str, Candidate]]:
    issue = state.issues[0]
    iid = issue.local_id
    candidates: dict[str, Candidate] = {}
    proof = await _evidence(db, state)
    for candidate in proof.candidates:
        candidates.setdefault(candidate.option(iid).key, candidate)
    resolver = subject_relationships.Resolver(proof, issue.baseline)
    members: dict[str, list[SubjectMember]] = {k: [] for k in FIELDS}
    owners: dict[str, list[tuple[int | None, int | None]]] = {k: [] for k in FIELDS}
    for row in await subject_relationships.members(db, [iid]):
        k, name, z, s = row.kind, row.name, row.designation, row.subject
        native = row.reference(resolver.worlds) is not None
        key = None
        label = "Keep local"
        if s and s.source and s.external_id:
            option = Candidate(
                k, s.source, s.external_id, s.universe_id, s.name, s.designation, s.disambiguation
            ).option(iid)
            key = option.key
            label = option.label if resolver.resolve(row).profile_id else "Review lost link"
        members[k].append(
            SubjectMember(
                name=name, designation=z, profile=key, native=native, identity_label=label
            )
        )
        owners[k].append((row.membership_id, s.id if s else None))
    views = {}
    for k in FIELDS:
        choices = tuple(
            sorted(
                (p.option(iid) for p in candidates.values() if p.field == k),
                key=lambda o: (o.name.casefold(), o.label, o.key),
            )
        )
        rev = fingerprint(
            (iid, k, issue.claims, state.series.claims, owners[k], members[k], choices)
        )
        views[k] = SubjectOptions(revision=rev, profiles=choices, members=tuple(members[k]))
    return views, candidates


async def options(db: AsyncSession, state: SeriesRefreshState) -> dict[str, SubjectOptions]:
    return (await _inspect(db, state))[0]


async def validate(
    db: AsyncSession,
    state: SeriesRefreshState,
    values: dict[str, Any],
    selections: dict[str, SubjectAssignments],
) -> Changes:
    if not selections:
        return {}
    views, candidates = await _inspect(db, state)
    changes: Changes = {}
    for k, selection in selections.items():
        if k not in views or selection.revision != views[k].revision:
            raise ValueError("Appearance evidence changed. Reopen the issue editor before saving.")
        existing = {(m.name, m.designation): m for m in views[k].members}
        keys: list[Pair] = [
            (v, None) if isinstance(v, str) else (v.name, v.designation) for v in values[k] or ()
        ]
        selected = {(c.name, c.designation): c.profile for c in selection.choices}
        if len(selected) != len(selection.choices) or not selected.keys() <= set(keys):
            raise ValueError("Choose one identity per saved appearance.")
        used: set[str] = set()
        for pair in keys:
            member = existing.get(pair)
            profile = member.profile if member else None
            if pair in selected:
                if member and member.native:
                    raise ValueError("The saved provider ID cannot be reassigned.")
                profile = selected[pair]
                choice = candidates.get(profile) if profile else None
                if profile and (not choice or choice.field != k):
                    raise ValueError(
                        "Choose a verified identity on this issue or keep the name local."
                    )
                changes[k, *pair] = choice
            if profile:
                if profile in used:
                    raise ValueError("Use each identity only once per issue.")
                used.add(profile)
    return changes


async def save(db: AsyncSession, iid: int, changes: Changes) -> None:
    if not changes:
        return
    found = set()
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    for member in await subject_relationships.members(db, [iid]):
        mid, s = member.membership_id, member.subject
        k, n, z = member.kind, member.name, member.designation
        if not mid or not s or k != s.kind:
            continue
        row = (k, n, z)
        if row not in changes:
            continue
        found.add(row)
        candidate = changes[row]
        if member.resource_id:
            raise ValueError("The provider ID changed. Reopen the issue editor.")
        if candidate:
            identity = dict(
                kind=k,
                source=candidate.source,
                external_id=candidate.external_id,
                universe_id=candidate.universe_id,
            )
            await db.execute(
                insert(Subject)
                .values(
                    **identity,
                    name=candidate.name,
                    designation=candidate.designation,
                    disambiguation=candidate.detail,
                )
                .on_conflict_do_nothing()
            )
            target = await db.scalar(select(Subject.id).filter_by(**identity))
        elif s.source:
            local = Subject(kind=k, name=n, designation=z)
            db.add(local)
            await db.flush()
            target = local.id
        else:
            continue
        if not target:
            raise ValueError("The selected identity is no longer available.")
        await db.execute(update(Link).where(Link.id == mid).values(subject_id=target))
    if found != changes.keys():
        raise ValueError("The saved appearances changed. Reopen the issue editor.")


async def detach(db: AsyncSession, state: SeriesRefreshState, sources: set[str]) -> None:
    """Removing a provider also detaches manual identity choices, never their saved names."""
    issue = state.issues[0]
    worlds = subject_registry.world_refs(issue.baseline)
    local: Changes = {}
    for row in await subject_relationships.members(db, [issue.local_id]):
        if not row.reference(worlds) and row.subject and row.subject.source in sources:
            local[row.kind, row.name, row.designation] = None
    await save(db, issue.local_id, local)
