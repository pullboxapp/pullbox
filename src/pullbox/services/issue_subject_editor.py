"""Issue-only team, location and universe choices. Never rename a shared subject."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.featured_names import resource_id
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.models import ContentAppearance, IssueAppearance, IssueContent, IssueUniverse
from pullbox.models import LibrarySubject as Subject
from pullbox.models import SubjectMembership as Link
from pullbox.schemas.issue_subjects import (
    SubjectAssignments,
    SubjectMember,
    SubjectOption,
    SubjectOptions,
)
from pullbox.schemas.metadata_sources import ProviderIssueRead
from pullbox.services import editor_observations, subject_registry
from pullbox.services.issue_creator_links import fingerprint
from pullbox.services.metadata_series_refresh_state import SeriesRefreshState

FIELDS = ("teams", "locations", "universes")
_LABEL = {
    "gcd_local": "GCD Local",
    "gcd_group_name": "GCD group name",
    "gcd_api_v2": "GCD API",
    "locg": "LOCG",
    "comicvine_api": "Comic Vine",
    "metron_api": "Metron",
}
type Pair = tuple[str, str | None]
type Row = tuple[str, str, str | None]
type Changes = dict[Row, Candidate | None]


@dataclass(frozen=True)
class Candidate:
    field: str
    source: str
    external_id: str
    universe_id: str
    name: str
    designation: str | None
    detail: str | None = None

    def option(self, iid: int) -> SubjectOption:
        label = f"{_LABEL.get(self.source, self.source)} #{self.external_id}"
        if self.universe_id:
            label += f" / Universe #{self.universe_id}"
        if self.detail:
            label += f" / {self.detail}"
        return SubjectOption(
            key=fingerprint((iid, self.field, self.source, self.external_id, self.universe_id)),
            name=self.name,
            designation=self.designation,
            label=label,
        )


async def _evidence(db: AsyncSession, state: SeriesRefreshState) -> list[Candidate]:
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
    result = []
    a, c = ContentAppearance, IssueContent
    # A character's affiliation, preview or other supplement isn't an issue appearance.
    query = (
        select(Subject, c.issue_external_id, c.series_external_id, a.name, a.designation)
        .join(Link, Link.subject_id == Subject.id)
        .join(a, Link.content_appearance_id == a.id)
        .join(c, c.id == a.content_id)
        .where(
            c.issue_id == iid,
            c.content_kind == "story",
            Subject.kind == a.kind,
            Subject.source == c.source,
            Subject.external_id == a.resource_external_id,
            Subject.universe_id == func.coalesce(a.universe_external_id, ""),
        )
        .order_by(a.id)
        .execution_options(populate_existing=True)
    )
    for s, ext, parent, name, z in await db.execute(query):
        if not s.external_id or s.source not in _LABEL or s.source == "gcd_group_name":
            continue
        namespace = (
            IdentityNamespace.LOCG
            if s.source == "locg"
            else MetadataSource(s.source).identity_namespace
        )
        if links.get(namespace) == ext and parents.get(namespace) == parent:
            result.append(
                Candidate(s.kind, s.source, s.external_id, s.universe_id, name, z, s.disambiguation)
            )
    bindings = await editor_observations.issue_bindings(db, iid, state.series.local_id)
    observed = await editor_observations.retained(db, bindings, ProviderIssueRead)
    for source, record in observed.items():
        if not record or source not in (
            MetadataSource.COMICVINE_API,
            MetadataSource.METRON_API,
            MetadataSource.GCD_LOCAL,
        ):
            continue
        profile = record[1]
        ns = source.identity_namespace
        if (
            profile.source != source
            or profile.identity_namespace != ns
            or links.get(ns) != profile.external_id
            or parents.get(ns) != profile.series_external_id
        ):
            continue
        for field in FIELDS:
            pairs: list[Pair] = (
                [(u.name, u.designation) for u in profile.universe_choices or ()]
                if field == "universes"
                else [(n, None) for n in profile.list_choices.get(field, ())]
            )
            ids = profile.resource_ids.get(field, ())
            if not ids or len(ids) != len(pairs):
                continue
            for (name, z), rid in zip(pairs, ids, strict=True):
                if not rid or not resource_id(rid) or ids.count(rid) != 1:
                    continue
                if source is MetadataSource.GCD_LOCAL and field == "teams":
                    # A group-name key is not a group ID. Use the direct story above.
                    continue
                result.append(Candidate(field, source.value, rid, "", name, z))
    return result


async def _members(
    db: AsyncSession, iid: int
) -> list[tuple[int, str, str, str | None, int, bool, Subject]]:
    a, u = IssueAppearance, IssueUniverse
    entries: list[tuple[int, str, str, str | None, int, bool, Subject]] = []
    for mid, k, n, rid, pos, s in await db.execute(
        select(Link.id, a.kind, a.name, a.resource_id, a.position, Subject)
        .join(a, a.id == Link.appearance_id)
        .join(Subject, Subject.id == Link.subject_id)
        .where(a.issue_id == iid, a.kind.in_(FIELDS), a.kind == Subject.kind)
        .order_by(a.kind, a.position)
        .execution_options(populate_existing=True)
    ):
        entries.append((mid, k, n, None, pos, bool(rid), s))
    for mid, n, z, pos, s in await db.execute(
        select(Link.id, u.name, u.designation, u.position, Subject)
        .join(u, u.id == Link.universe_id)
        .join(Subject, Subject.id == Link.subject_id)
        .where(u.issue_id == iid, Subject.kind == "universes")
        .order_by(u.position)
        .execution_options(populate_existing=True)
    ):
        entries.append((mid, "universes", n, z, pos, False, s))
    return entries


async def _inspect(
    db: AsyncSession, state: SeriesRefreshState
) -> tuple[dict[str, SubjectOptions], dict[str, Candidate]]:
    issue = state.issues[0]
    iid = issue.local_id
    candidates: dict[str, Candidate] = {}
    for candidate in await _evidence(db, state):
        candidates.setdefault(candidate.option(iid).key, candidate)
    worlds = subject_registry.world_refs(issue.baseline)
    members: dict[str, list[SubjectMember]] = {k: [] for k in FIELDS}
    owners: dict[str, list[tuple[int, int]]] = {k: [] for k in FIELDS}
    for mid, k, name, z, pos, native, s in await _members(db, iid):
        native = native or (k == "universes" and pos in worlds)
        key = None
        label = "Keep local"
        if s.source and s.external_id:
            option = Candidate(
                k, s.source, s.external_id, s.universe_id, s.name, s.designation, s.disambiguation
            ).option(iid)
            key = option.key
            label = option.label if native or key in candidates else "Review lost link"
        members[k].append(
            SubjectMember(
                name=name, designation=z, profile=key, native=native, identity_label=label
            )
        )
        owners[k].append((mid, s.id))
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
    for mid, k, n, z, _, native, s in await _members(db, iid):
        row = (k, n, z)
        if row not in changes:
            continue
        found.add(row)
        candidate = changes[row]
        if native:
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
    for _, kind, name, z, pos, native, subject in await _members(db, issue.local_id):
        if native or (kind == "universes" and pos in worlds):
            continue
        if subject.source in sources:
            local[kind, name, z] = None
    await save(db, issue.local_id, local)
