"""Preview the missing publication fields supported by current provider evidence."""

from dataclasses import dataclass, replace
from itertools import batched

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from pullbox.core.metadata_identity import IdentityNamespace as Namespace
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.publication import PUBLICATION_FIELDS, normalize
from pullbox.core.publication import publication_label as _label
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueType
from pullbox.models.issue_edition import IssueEdition
from pullbox.models.library import LibraryFile
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.publication import PublicationClassification
from pullbox.models.series import IssueCatalogState
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.schemas.metadata_sources import MetadataDomain, PrioritySource
from pullbox.schemas.publication import PublicationFacts, PublicationRead
from pullbox.services import publication_evidence
from pullbox.services.metadata_assembly import FieldPriority
from pullbox.services.metadata_baselines import (
    MetadataBaselineConflictError,
    SavedMetadataBaseline,
    load_metadata_baselines,
)
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.publication_classification import PublicationTarget, classifications
from pullbox.services.publication_evidence import Catalogs, ComparisonGap, Evidence, SeriesEvidence
from pullbox.services.publication_title_proof import EditionProof

PAGE_SIZE = 20
_FIELDS = {
    "publication_type": "Publication type",
    "publishing_format": "Publishing format",
    "issue_designation": "Issue designation",
    "edition_types": "Edition",
    "binding": "Binding",
    "construction": "Construction",
    "volume_designation": "Numbering",
    "distribution": "Distribution",
}
_SOURCES = {
    "comicvine_local": "Comic Vine Local",
    "comicvine_api": "Comic Vine API",
    "gcd_local": "GCD Local",
    "gcd_api_v2": "GCD API",
    "metron_api": "Metron",
    "locg": "LOCG",
    "import": "Imported copy",
    "library": "Library",
}
_PRINT = {"binding", "construction", "edition_types"}
_PROVIDERS = {
    Namespace.COMICVINE: "Comic Vine",
    Namespace.METRON: "Metron",
    Namespace.GCD: "GCD",
    Namespace.LOCG: "LOCG",
}


def _display(facts: PublicationFacts, key: str) -> str:
    value = getattr(facts, key)
    if not value:
        return ""
    if isinstance(value, tuple):
        return ", ".join(_label(v) for v in sorted(value))
    if key == "volume_designation" and facts.volume_number:
        return f"{_label(value)} {facts.volume_number}"
    return _label(value)


@dataclass(frozen=True)
class Change:
    kind: Kind
    local_id: int
    series_id: int
    key: str
    source: PrioritySource
    identity: tuple[int, str, int]
    values: dict[str, object]

    @property
    def code(self) -> str:
        return f"{self.kind.value}:{self.local_id}:{self.key}"


@dataclass(frozen=True)
class Field:
    label: str
    current: str
    proposed: str
    evidence: tuple[str, ...]
    reason: str
    via_series: bool = False
    note: str = ""
    key: str = ""
    change: Change | None = None

    @property
    def verified(self) -> bool:
        return bool(self.proposed and not self.current and not self.reason and not self.via_series)


@dataclass(frozen=True)
class Record:
    id: int
    title: str
    legacy: str
    fields: tuple[Field, ...]
    reason: str = ""
    revision: int = 0
    identities: tuple[tuple[int, str, int], ...] = ()

    @property
    def verified_fields(self) -> tuple[Field, ...]:
        # A stale baseline or a changing catalog invalidates every field on this record.
        if self.reason:
            return ()
        return tuple(f for f in self.fields if f.verified)

    @property
    def status(self) -> str:
        if self.reason:
            return "Needs review"
        if not self.fields:
            return "Not enough evidence"
        if any(f.reason for f in self.fields):
            return "Partially verified" if self.verified_fields else "Needs review"
        if self.verified_fields:
            return "Verified"
        if any(f.via_series for f in self.fields):
            return "Via series"
        if any(f.note for f in self.fields):
            return "Information only"
        return "Already current"


@dataclass(frozen=True)
class ComparisonNotice:
    provider: str
    reason: ComparisonGap

    @property
    def message(self) -> str:
        if self.reason == "disabled":
            return f"{self.provider} is disabled in Settings > Metadata. No saved comparison."
        if self.reason == "configuration":
            return f"{self.provider}: check the provider configuration in Settings > Metadata."
        if self.reason == "catalog":
            return f"{self.provider}: the local catalog could not verify this series."
        if self.reason == "conflict":
            return (
                f"{self.provider}: provider IDs disagree. Review the link under Metadata Sources."
            )
        reason = {
            "missing": "No saved comparison.",
            "expired": "The cached response expired. No saved comparison.",
            "changed": "The link changed since the last comparison.",
            "invalid": "The saved response could not be verified.",
        }[self.reason]
        return f"{self.provider}: {reason} Open Edit metadata and choose Fetch provider values."


@dataclass(frozen=True)
class Group:
    series: Record
    issues: tuple[Record, ...]
    checked: int
    notices: tuple[ComparisonNotice, ...]
    unclassified: tuple[str, ...]
    edition: EditionProof | None = None

    @property
    def unavailable(self) -> tuple[str, ...]:
        return tuple(n.provider for n in self.notices)


@dataclass(frozen=True)
class Preview:
    groups: tuple[Group, ...]
    total: int
    page: int
    query: str
    notices: tuple[str, ...]
    applied: frozenset[int] = frozenset()

    @property
    def pages(self) -> int:
        return (self.total + PAGE_SIZE - 1) // PAGE_SIZE

    @property
    def changes(self) -> tuple[Change, ...]:
        return tuple(
            field.change
            for group in self.groups
            if group.series.id not in self.applied
            for record in (group.series, *group.issues)
            for field in record.verified_fields
            if field.change is not None
        )

    @property
    def ready_codes(self) -> tuple[str, ...]:
        return tuple(change.code for change in self.changes)

    @property
    def counts(self) -> dict[str, int]:
        counts = dict.fromkeys(
            (
                "Verified",
                "Partially verified",
                "Via series",
                "Needs review",
                "Information only",
                "Not enough evidence",
                "Already current",
            ),
            0,
        )
        for group in self.groups:
            if group.series.id in self.applied:
                counts["Already applied"] = counts.get("Already applied", 0) + 1
                counts["Needs review"] += sum(
                    item.status in ("Needs review", "Partially verified")
                    for item in (group.series, *group.issues)
                )
                continue
            for item in (group.series, *group.issues):
                counts[item.status] += 1
        return counts

    @property
    def verified_field_count(self) -> int:
        return sum(
            len(record.verified_fields)
            for group in self.groups
            if group.series.id not in self.applied
            for record in (group.series, *group.issues)
        )


def _compare(
    current: PublicationRead,
    legacy: str,
    offers: list[Evidence],
    protected: set[str],
    *,
    printing: bool,
    reviewed: bool,
    parent: Record | None = None,
) -> tuple[Field, ...]:
    previous = normalize(label=legacy)
    defaults = {f.label: f.proposed for f in parent.verified_fields} if parent else {}
    fields = []
    for key, label in _FIELDS.items():
        present = _display(current, key)
        values: dict[str, list[str]] = {}
        reasons = []
        for item in offers:
            if value := _display(item.facts, key):
                source = _SOURCES[item.source]
                sources = values.setdefault(value, [])
                if source not in sources:
                    sources.append(source)
                if item.reason:
                    reasons.append(f"{source}: {item.reason}")
        if not values and not present and key not in current.conflicts:
            continue
        old = _display(previous, key)
        proposed = next(iter(values), present) if len(values) <= 1 else ""
        disagreement = len(values) > 1 or key in current.conflicts
        if disagreement:
            reasons.append("Providers disagree. Compare their values before deciding.")
        elif (old and old != proposed) or (present and present != proposed):
            reasons.append("The saved classification or legacy label differs.")
        if key in protected and present != proposed:
            reasons.append("This field is protected, including when empty.")
        if reviewed and any(
            s in ("GCD Local", "GCD API") for names in values.values() for s in names
        ):
            reasons.append("GCD was confirmed for identity only, not for this printing.")
        if not printing and key in _PRINT and proposed and proposed != present:
            reasons.append("No independent identifier confirms this printing.")
        evidence = [f"{', '.join(names)}: {value}" for value, names in values.items()]
        if any(o.edition and _display(o.facts, key) for o in offers):
            evidence.append(
                "Edition verified despite a title difference. The library title stays unchanged."
            )
        if present:
            source = current.sources.get(key, "library")
            origin = _SOURCES.get(source, source)
            evidence.append(
                f"{'Inherited from series' if key in current.inherited else 'Saved'}: {origin}"
            )
        # Blank with no consensus is a conflict, not an unchanged value.
        message = " ".join(dict.fromkeys(reasons))
        unchanged = bool(present and proposed == present and not disagreement)
        # A book's ordinal is never inherited from the series volume.
        via_series = (
            not reasons
            and not present
            and key != "volume_designation"
            and defaults.get(label) == proposed
        )
        fields.append(
            Field(
                label,
                present,
                proposed,
                tuple(evidence),
                reason="" if unchanged else message,
                via_series=via_series,
                note=message if unchanged else "",
                key=key,
            )
        )
    return tuple(fields)


def _protected(snapshot: MetadataSnapshot | None) -> set[str]:
    locked = (
        {origin.field for origin in snapshot.origins if origin.user_override} if snapshot else set()
    )
    fields = {PUBLICATION_FIELDS[key] for key in locked & PUBLICATION_FIELDS.keys()}
    if locked & {"binding", "edition_format"}:
        fields.update(_PRINT)
    if (
        snapshot
        and "cover_type" in locked
        and normalize(construction=snapshot.values.cover_type).construction
    ):
        fields.add("construction")
    if "archive_format" in locked:
        fields.add("publishing_format")
    if locked & {"series_type", "issue_type"}:
        fields.update(
            {"publication_type", "issue_designation", "edition_types", "publishing_format"}
        )
    return fields


type _Current = tuple[PublicationRead, SavedMetadataBaseline | None]


async def _read_current(
    db: AsyncSession, targets: tuple[PublicationTarget, ...]
) -> dict[tuple[int, int | None], _Current]:
    """Isolate bad baselines without withholding unrelated records on the page."""
    try:
        parents = await load_metadata_baselines(db, Kind.SERIES, {t.series_id for t in targets})
        children = await load_metadata_baselines(
            db, Kind.ISSUE, {t.issue_id for t in targets if t.issue_id is not None}
        )
    except MetadataBaselineConflictError:
        if len(targets) == 1:
            return {}
        mid = len(targets) // 2
        return await _read_current(db, targets[:mid]) | await _read_current(db, targets[mid:])
    facts = await classifications(
        db, targets, editor=False, series_values=parents, issue_values=children
    )
    return {
        (t.series_id, t.issue_id): (
            fact,
            parents.get(t.series_id) if t.issue_id is None else children.get(t.issue_id),
        )
        for t, fact in zip(targets, facts, strict=True)
    }


async def _record(
    db: AsyncSession,
    catalogs: Catalogs,
    series: Series,
    data: SeriesEvidence,
    saved: _Current | None,
    issue: Issue | None = None,
    parent: Record | None = None,
) -> Record:
    kind = Kind.ISSUE if issue else Kind.SERIES
    legacy = issue.issue_type if issue else series.series_type
    local_id = issue.id if issue else series.id
    title = series.title
    if issue:
        title = f"{title} #{issue.effective_issue_number_text}"
    elif series.year_start:
        title = f"{title} ({series.year_start})"
    if saved is None:
        return Record(
            local_id, title, legacy.display_name, (), "The saved metadata could not be verified."
        )
    current, baseline = saved
    snapshot = baseline.snapshot if baseline else None
    offers = data.issues.get(local_id, []) if issue else data.series
    reason = ""
    if series.issue_catalog_state == IssueCatalogState.HYDRATING:
        reason = "The initial catalog is still loading."
    if snapshot:
        links = (
            {ns: c.external_id for ns, c in data.claims.get(local_id, {}).items()}
            if issue
            else {ns: v[1] for ns, v in data.links.items()}
        )
        saved_links = {ref.namespace: ref.external_id for ref in snapshot.identities}
        if saved_links != links:
            changed = ", ".join(
                name for ns, name in _PROVIDERS.items() if saved_links.get(ns) != links.get(ns)
            )
            reason = (
                f"Verified links differ from the last saved metadata: {changed}. "
                "Review the links under Metadata Sources."
            )
    priority = FieldPriority(catalogs.policies)
    offers.sort(key=lambda row: priority.rank(row.source, MetadataDomain.CORE))
    printing = not issue
    if issue and any(
        _display(o.facts, k) and _display(o.facts, k) != _display(current, k)
        for k in _PRINT
        for o in offers
    ):
        printing = await publication_evidence.verified_printing(
            db,
            series,
            issue,
            snapshot,
            data,
            catalogs,
        )
    reviewed = local_id in data.reviewed if issue else bool(data.reviewed)
    fields = _compare(
        current,
        legacy.value,
        offers,
        _protected(snapshot),
        printing=printing,
        reviewed=reviewed,
        parent=parent if not reason else None,
    )
    targets = (
        data.links
        if not issue
        else {
            ns: (claim.id, claim.external_id, claim.revision)
            for ns, claim in data.claims.get(local_id, {}).items()
        }
    )
    planned = []
    for field in fields:
        if field.verified and not reason:
            # Keep typed values from the highest priority agreeing source, not display text.
            offer = next(item for item in offers if getattr(item.facts, field.key))
            namespace = (
                Namespace.LOCG if offer.source == "locg" else offer.source.identity_namespace
            )
            keys = {field.key}
            if field.key == "volume_designation":
                keys.add("volume_number")
            change = Change(
                kind,
                local_id,
                series.id,
                field.key,
                offer.source,
                targets[namespace],
                offer.facts.model_dump(mode="json", include=keys),
            )
            field = replace(field, change=change)
        planned.append(field)
    return Record(
        local_id,
        title,
        legacy.display_name or "Issue",
        tuple(planned),
        reason,
        baseline.revision if baseline else 0,
        tuple(sorted(targets.values())),
    )


async def _groups(db: AsyncSession, page: list[Series], catalogs: Catalogs) -> list[Group]:
    if not page:
        return []
    numbers: dict[int, dict[int, str]] = {s.id: {} for s in page}
    rows = (
        await db.execute(
            select(Issue, IssueEdition.edition_format, IssueEdition.cover_type)
            .options(
                load_only(
                    Issue.id,
                    Issue.series_id,
                    Issue.issue_type,
                    Issue.issue_number,
                    Issue.issue_number_text,
                    Issue.store_date,
                    Issue.release_date,
                )
            )
            .outerjoin(
                IssueEdition,
                (IssueEdition.issue_id == Issue.id) & (IssueEdition.edition_key == "library"),
            )
            .where(Issue.series_id.in_(numbers))
            .order_by(Issue.series_id, Issue.issue_number, Issue.id)
            .execution_options(populate_existing=True)
        )
    ).all()
    for issue, _, _ in rows:
        numbers[issue.series_id][issue.id] = issue.effective_issue_number_text
    evidence = await publication_evidence.collect_page(db, page, numbers, catalogs)
    # A stored observation or import snapshot can outlive its provider response.
    link = IssueExternalIdentity
    fact = PublicationClassification
    recorded = (
        select(link.issue_id)
        .join(Issue)
        .join(fact, fact.issue_identity_id == link.id)
        .where(
            Issue.series_id.in_(numbers),
            link.verification_state == IdentityVerificationState.VERIFIED,
            link.external_id == fact.external_id,
            link.revision == fact.identity_revision,
        )
    )
    imported = (
        select(LibraryFile.issue_id)
        .join(Issue, Issue.id == LibraryFile.issue_id)
        .where(
            Issue.series_id.in_(numbers),
            LibraryFile.naming_snapshot["publication"]["issue_id"].as_string().is_not(None),
        )
    )
    separate = set(await db.scalars(recorded.union_all(imported)))
    members: dict[int, list[Issue]] = {s.id: [] for s in page}
    for issue, saved_format, cover_type in rows:
        if (
            issue.issue_type != IssueType.ISSUE
            or saved_format
            or cover_type
            or issue.id in evidence[issue.series_id].issues
            or issue.id in separate
        ):
            members[issue.series_id].append(issue)

    targets = [
        PublicationTarget(s.id, s.series_type, s.binding, iid)
        for s in page
        for iid in [None, *(i.id for i in members[s.id])]
    ]
    current = {}
    for batch in batched(targets, 200):
        current.update(await _read_current(db, batch))
    groups = []
    for series in page:
        sid = series.id
        data = evidence[sid]
        parent = await _record(db, catalogs, series, data, current.get((sid, None)))
        issues = [
            await _record(db, catalogs, series, data, current.get((sid, issue.id)), issue, parent)
            for issue in members[sid]
        ]
        groups.append(_report(catalogs, data, parent, issues, len(numbers[sid])))
    return groups


def _report(
    catalogs: Catalogs, data: SeriesEvidence, parent: Record, issues: list[Record], total: int
) -> Group:
    available: set[Namespace] = set()
    classified: set[Namespace] = set()
    for offer in data.series:
        ns = Namespace.LOCG if offer.source == "locg" else offer.source.identity_namespace
        available.add(ns)
        if any(offer.facts.model_dump().values()):
            classified.add(ns)
    return Group(
        parent,
        tuple(issues),
        total,
        tuple(
            ComparisonNotice(_PROVIDERS[n], data.gaps.get(n) or catalogs.missing_reason(n))
            for n in sorted(data.links.keys() - available, key=_PROVIDERS.__getitem__)
        ),
        tuple(sorted(_PROVIDERS[n] for n in available - classified)),
        next((o.edition for o in data.series if o.edition), None),
    )


async def preview(db: AsyncSession, *, query: str = "", page: int = 1) -> Preview:
    """Compare a page of series without repeating series proposals for ordinary issues."""
    with db.no_autoflush:
        matched = Series.title.icontains(query.strip(), autoescape=True)
        total = await db.scalar(select(func.count(Series.id)).where(matched)) or 0
        catalogs = await Catalogs.open(db, await read_source_policies(db))
        selected = await db.scalars(
            select(Series)
            .where(matched)
            .order_by(Series.sort_title, Series.id)
            .limit(PAGE_SIZE)
            .offset((page - 1) * PAGE_SIZE)
        )
        groups = await _groups(db, list(selected), catalogs)
        return Preview(tuple(groups), total, page, query, tuple(sorted(catalogs.notices)))
