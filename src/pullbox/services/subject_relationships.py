"""Read saved issue labels first; evidence may supply a link, never membership."""

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import batched

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, IssueAppearance, IssueUniverse
from pullbox.models import LibrarySubject as Subject
from pullbox.models import SubjectMembership as Link
from pullbox.models.metadata_identity import IssueExternalIdentity as Child
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent
from pullbox.schemas.issue import SubjectIssueRead
from pullbox.schemas.issue_subjects import SavedSubject
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.schemas.pagination import PaginatedResponse
from pullbox.services import locg_editions, subject_registry
from pullbox.services.credited_issues import issue_page
from pullbox.services.editor_observations import Binding
from pullbox.services.metadata_baselines import (
    MetadataBaselineConflictError,
    SavedMetadataBaseline,
    load_metadata_baselines,
)
from pullbox.services.subject_evidence import FIELDS, Proof, collect


@dataclass(frozen=True)
class Member:
    issue_id: int
    kind: str
    name: str
    designation: str | None
    position: int
    source: str | None
    resource_id: str | None
    membership_id: int | None
    subject: Subject | None

    def reference(self, worlds: dict[int, tuple[str, str]]) -> tuple[str, str] | None:
        if self.kind == "universes":
            return worlds.get(self.position)
        return (self.source, self.resource_id) if self.source and self.resource_id else None


class Resolver:
    """A provider-supplied ID and a manual confirmation have different proof requirements."""

    def __init__(self, proof: Proof, snapshot: MetadataSnapshot | None):
        self.proof = proof
        self.worlds = subject_registry.world_refs(snapshot)
        self.native = proof.native_ids(snapshot)
        self.choices = {
            (c.field, c.source, c.external_id, c.universe_id) for c in proof.candidates if snapshot
        }

    def resolve(self, row: Member) -> SavedSubject:
        s = row.subject
        profile = None
        ref = row.reference(self.worlds)
        if s and s.kind == row.kind and s.source:
            if ref:
                expected = self.native.get((row.kind, row.position))
                if expected == (row.name, row.designation, *ref) and self.proof.matches_native(
                    s, *ref
                ):
                    profile = s.id
            elif (row.kind, s.source, s.external_id, s.universe_id) in self.choices:
                profile = s.id
        return SavedSubject(
            kind=row.kind,
            name=row.name,
            designation=row.designation,
            profile_id=profile,
            stale=profile is None and (not s or s.kind != row.kind or bool(s.source or ref)),
        )


async def members(db: AsyncSession, ids: Sequence[int]) -> list[Member]:
    a, u = IssueAppearance, IssueUniverse
    result = []
    for i, k, n, p, src, rid, mid, s in await db.execute(
        select(a.issue_id, a.kind, a.name, a.position, a.source, a.resource_id, Link.id, Subject)
        .select_from(a)
        .outerjoin(Link, Link.appearance_id == a.id)
        .outerjoin(Subject, Subject.id == Link.subject_id)
        .where(a.issue_id.in_(ids), a.kind.in_(FIELDS))
        .order_by(a.issue_id, a.kind.desc(), a.position)
        .execution_options(populate_existing=True)
    ):
        result.append(Member(i, k, n, None, p, src, rid, mid, s))
    for i, n, z, p, mid, s in await db.execute(
        select(u.issue_id, u.name, u.designation, u.position, Link.id, Subject)
        .select_from(u)
        .outerjoin(Link, Link.universe_id == u.id)
        .outerjoin(Subject, Subject.id == Link.subject_id)
        .where(u.issue_id.in_(ids))
        .order_by(u.issue_id, u.position)
        .execution_options(populate_existing=True)
    ):
        result.append(Member(i, "universes", n, z, p, None, None, mid, s))
    return result


async def _snapshots(db: AsyncSession, ids: tuple[int, ...]) -> dict[int, MetadataSnapshot]:
    try:
        saved = await load_metadata_baselines(db, MetadataEntityKind.ISSUE, set(ids))
    except MetadataBaselineConflictError:
        if len(ids) <= 1:
            return {}
        half = len(ids) // 2
        return await _snapshots(db, ids[:half]) | await _snapshots(db, ids[half:])
    return {iid: row.snapshot for iid, row in saved.items()}


async def _proofs(
    db: AsyncSession, ids: set[int], evidence: set[int], manual: set[int]
) -> dict[int, Proof]:
    proofs = {i: Proof() for i in ids}
    if not ids:
        return proofs
    editions = set()
    query = (
        select(Issue.id, Issue.series_id, Child, Parent)
        .select_from(Issue)
        .join(Child, Child.issue_id == Issue.id)
        .outerjoin(
            Parent,
            (Parent.series_id == Issue.series_id)
            & (Parent.identity_namespace == Child.identity_namespace),
        )
        .where(Issue.id.in_(ids), Child.verification_state == IdentityVerificationState.VERIFIED)
        .execution_options(populate_existing=True)
    )
    for iid, sid, c, p in await db.execute(query):
        proof = proofs[iid]
        ns = c.identity_namespace
        proof.links[ns] = c.external_id
        if p and p.verification_state == IdentityVerificationState.VERIFIED:
            proof.parents[ns] = p.external_id
            proof.bindings[ns] = Binding(c.id, c.revision, p.id, p.revision)
        elif not p and ns == IdentityNamespace.LOCG and iid in manual:
            editions.add(sid)
    if editions:
        for edition in (await locg_editions.linked_editions(db, tuple(editions))).values():
            linked = proofs.get(edition.issue_id)
            if linked and linked.links.get(IdentityNamespace.LOCG) == edition.external_id:
                linked.parents[IdentityNamespace.LOCG] = edition.parent_id
    await collect(db, {i: proofs[i] for i in evidence}, manual)
    return proofs


async def read(
    db: AsyncSession,
    ids: Sequence[int],
    *,
    baselines: dict[int, SavedMetadataBaseline] | None = None,
) -> dict[int, list[SavedSubject]]:
    result: dict[int, list[SavedSubject]] = {i: [] for i in ids}
    for batch in batched(result, 200):
        saved = await members(db, batch)
        linked = {m.issue_id for m in saved if m.subject and m.subject.source}
        if baselines is not None:
            snapshots = {i: baselines[i].snapshot for i in linked if i in baselines}
        else:
            snapshots = await _snapshots(db, tuple(linked)) if linked else {}
        worlds = {i: subject_registry.world_refs(s) for i, s in snapshots.items()}
        manual = {
            m.issue_id
            for m in saved
            if m.subject and m.subject.source and not m.reference(worlds.get(m.issue_id, {}))
        }
        evidence = manual | {
            m.issue_id
            for m in saved
            if m.kind == "teams" and m.source == "gcd_local" and m.issue_id in linked
        }
        proofs = await _proofs(db, linked, evidence, manual)
        resolvers = {i: Resolver(p, snapshots.get(i)) for i, p in proofs.items()}
        local = Resolver(Proof(), None)
        for row in saved:
            result[row.issue_id].append(resolvers.get(row.issue_id, local).resolve(row))
    return result


class SubjectPage(PaginatedResponse[SubjectIssueRead]):
    origin: SavedSubject | None


async def list_issues(
    db: AsyncSession, profile_id: int, *, limit: int, offset: int, issue_id: int | None = None
) -> SubjectPage | None:
    a, u = IssueAppearance, IssueUniverse
    candidates = (
        select(a.issue_id)
        .join(Link, Link.appearance_id == a.id)
        .where(Link.subject_id == profile_id)
        .union(
            select(u.issue_id)
            .join(Link, Link.universe_id == u.id)
            .where(Link.subject_id == profile_id)
        )
    )
    rows = await read(db, (await db.scalars(candidates)).all())
    labels = {
        i: [r.label for r in entries if r.profile_id == profile_id] for i, entries in rows.items()
    }
    ids = [i for i, names in labels.items() if names]
    if not ids or (issue_id is not None and issue_id not in ids):
        return None
    origin = (
        next((r for r in rows[issue_id] if r.profile_id == profile_id), None)
        if issue_id is not None
        else None
    )
    page = await issue_page(db, select(Issue.id).where(Issue.id.in_(ids)), limit, offset)
    return SubjectPage(
        origin=origin,
        items=[SubjectIssueRead(**r.model_dump(), saved_names=labels[r.id]) for r in page],
        total=len(ids),
        offset=offset,
        limit=limit,
        has_more=offset + len(page) < len(ids),
    )
