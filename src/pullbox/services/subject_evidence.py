"""Current issue and series evidence for the editor and saved relationships."""

from collections import defaultdict
from dataclasses import dataclass
from dataclasses import field as factory

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.featured_names import resource_id
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.models import ContentAppearance, IssueContent
from pullbox.models import LibrarySubject as Subject
from pullbox.models import SubjectMembership as Link
from pullbox.models.metadata_identity import IssueProviderObservation
from pullbox.schemas.issue_subjects import SubjectOption
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.schemas.metadata_sources import ProviderIssueRead
from pullbox.services import editor_observations, subject_registry
from pullbox.services.issue_creator_links import fingerprint
from pullbox.services.metadata_issue_appearances import accepted_appearances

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
type NativeIds = dict[tuple[str, int], tuple[str, str | None, str, str]]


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


@dataclass
class Proof:
    links: dict[IdentityNamespace, str] = factory(default_factory=dict)
    parents: dict[IdentityNamespace, str] = factory(default_factory=dict)
    bindings: editor_observations.Bindings = factory(default_factory=dict)
    candidates: list[Candidate] = factory(default_factory=list)
    groups: dict[str, set[int]] = factory(default_factory=lambda: defaultdict(set))

    def native_ids(self, snapshot: MetadataSnapshot | None) -> NativeIds:
        rows: NativeIds = {
            (kind, pos): (name, None, source, rid)
            for kind, names in accepted_appearances(snapshot).items()
            if kind in FIELDS
            for pos, name, source, rid in names
            if source and rid
        }
        if snapshot:
            worlds = subject_registry.world_refs(snapshot)
            for pos, world in enumerate(snapshot.values.universes or ()):
                if pos in worlds:
                    rows["universes", pos] = (world.name, world.designation, *worlds[pos])
            external = {ref.namespace: ref.external_id for ref in snapshot.identities}
            for key, (_, _, src, _) in list(rows.items()):
                ns = MetadataSource(src).identity_namespace
                if (
                    ns not in self.parents
                    or ns not in self.links
                    or self.links[ns] != external.get(ns)
                ):
                    del rows[key]
        return rows

    def matches_native(self, subject: Subject, source: str, rid: str) -> bool:
        if source == "gcd_local" and subject.kind == "teams":
            return self.groups.get(rid) == {subject.id}
        return (subject.source, subject.external_id, subject.universe_id) == (source, rid, "")


def _from_comparisons(proof: Proof, rows: list[IssueProviderObservation]) -> None:
    observed = editor_observations.validated(rows, proof.bindings, ProviderIssueRead)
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
            or proof.links.get(ns) != profile.external_id
            or proof.parents.get(ns) != profile.series_external_id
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
                proof.candidates.append(Candidate(field, source.value, rid, "", name, z))


async def collect(db: AsyncSession, proofs: dict[int, Proof], comparisons: set[int]) -> None:
    if not proofs:
        return
    a, c = ContentAppearance, IssueContent
    # A character's affiliation, preview or other supplement isn't an issue appearance.
    query = (
        select(
            c.issue_id,
            Subject,
            a.name_external_id,
            c.issue_external_id,
            c.series_external_id,
            a.name,
            a.designation,
        )
        .join(Link, Link.subject_id == Subject.id)
        .join(a, Link.content_appearance_id == a.id)
        .join(c, c.id == a.content_id)
        .where(
            c.issue_id.in_(proofs),
            c.content_kind == "story",
            Subject.kind == a.kind,
            Subject.source == c.source,
            Subject.external_id == a.resource_external_id,
            Subject.universe_id == func.coalesce(a.universe_external_id, ""),
        )
        .order_by(a.id)
        .execution_options(populate_existing=True)
    )
    for iid, s, alias, ext, parent, name, z in await db.execute(query):
        if not s.external_id or s.source not in _LABEL or s.source == "gcd_group_name":
            continue
        namespace = (
            IdentityNamespace.LOCG
            if s.source == "locg"
            else MetadataSource(s.source).identity_namespace
        )
        proof = proofs[iid]
        if proof.links.get(namespace) != ext or proof.parents.get(namespace) != parent:
            continue
        if s.source == "gcd_local" and s.kind == "teams" and alias:
            proof.groups[alias].add(s.id)
        proof.candidates.append(
            Candidate(s.kind, s.source, s.external_id, s.universe_id, name, z, s.disambiguation)
        )

    owners = {b.id: i for i in comparisons for b in proofs[i].bindings.values()}
    if owners:
        by_issue: dict[int, list[IssueProviderObservation]] = defaultdict(list)
        for row in await db.scalars(
            select(IssueProviderObservation)
            .where(IssueProviderObservation.identity_id.in_(owners))
            .execution_options(populate_existing=True)
        ):
            by_issue[owners[row.identity_id]].append(row)
        for iid, rows in by_issue.items():
            _from_comparisons(proofs[iid], rows)
