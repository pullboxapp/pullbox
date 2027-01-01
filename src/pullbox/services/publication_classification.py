"""Accept verified publication evidence on writes. Resolve inheritance on reads."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import String, cast, func, literal, select, union_all
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from pullbox.core.import_file_edition import saved_publication
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.publication import (
    INHERITABLE_PUBLICATION_FIELDS,
    PUBLICATION_FIELDS,
    comicvine_label,
    legacy_publication,
    normalize,
)
from pullbox.models.issue import Issue
from pullbox.models.issue_edition import IssueEdition
from pullbox.models.library import LibraryFile
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.publication import PublicationClassification as Record
from pullbox.schemas.metadata_sources import (
    MetadataDomain,
    PrioritySource,
    ProviderIssueRead,
    ProviderSeriesRead,
)
from pullbox.schemas.publication import PublicationFacts, PublicationRead
from pullbox.services.metadata_assembly import FieldPriority
from pullbox.services.metadata_baselines import load_metadata_baselines
from pullbox.services.metadata_sources import read_source_policies

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from typing import Any

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.series import Series
    from pullbox.providers.metadata.locg import IssueDetails, Publication, SeriesHit
    from pullbox.services.metadata_baselines import SavedMetadataBaseline

type Link = SeriesExternalIdentity | IssueExternalIdentity


def _facts(labels: dict[str, str]) -> PublicationFacts:
    # Replay the original labels for older rows, including distribution markers
    # which are retained in raw_labels rather than separate catalog columns.
    facts = normalize(
        title=labels.get("title"),
        label=labels.get("label"),
        publication=labels.get("publication"),
        publishing=labels.get("publishing"),
        binding=labels.get("binding"),
        construction=labels.get("construction"),
        dimensions=labels.get("dimensions"),
    )
    # Replaying an entire label (e.g. Omnibus) would infer unselected fields.
    # Only supplement the original provider labels with explicitly accepted facts.
    if saved := labels.get("reconciled"):
        accepted = PublicationFacts.model_validate_json(saved).model_dump(exclude_defaults=True)
        return facts.model_copy(update={k: v for k, v in accepted.items() if not getattr(facts, k)})
    return facts


def fill_missing(row: Record, values: dict[str, object]) -> None:
    """Add normalized facts to one current observation without replacing its raw labels."""
    current = _facts(row.raw_labels)
    if any(getattr(current, key) or getattr(row, key, None) for key in values):
        raise ValueError("The selected publication field is no longer empty.")
    saved = row.raw_labels.get("reconciled", "{}")
    previous = PublicationFacts.model_validate_json(saved).model_dump(exclude_defaults=True)
    accepted = PublicationFacts.model_validate({**previous, **values})
    for key, value in values.items():
        if key != "distribution":
            setattr(row, key, value)
    row.raw_labels = {
        **row.raw_labels,
        "reconciled": accepted.model_dump_json(exclude_defaults=True),
    }


def _refresh_reconciled(row: Record, labels: dict[str, str], fresh: PublicationFacts) -> None:
    # An omission isn't a correction. Retire an accepted value only when this
    # same provider supplies a different one, so it can't resurface later.
    accepted = PublicationFacts.model_validate_json(row.raw_labels["reconciled"])
    retained = accepted.model_dump(exclude_defaults=True)
    for key, value in fresh.model_dump(exclude_defaults=True).items():
        if key in retained and retained[key] != value:
            if key in {"volume_designation", "volume_number"}:
                retained.pop("volume_designation", None)
                retained.pop("volume_number", None)
            else:
                del retained[key]
    if retained:
        labels["reconciled"] = PublicationFacts(**retained).model_dump_json(exclude_defaults=True)
    if row.raw_labels != labels:
        row.raw_labels = labels
        for key, value in _facts(labels).model_dump(mode="json", exclude={"distribution"}).items():
            setattr(row, key, value)


async def _accept_order(
    session: AsyncSession, link: Link, source: PrioritySource, *, can_refresh: bool
) -> str:
    """Keep the decision with the active observations, separate from their provider labels."""
    issue = isinstance(link, IssueExternalIdentity)
    local_id = link.issue_id if isinstance(link, IssueExternalIdentity) else link.series_id
    rows = (await _observations(session, {local_id}, issue=issue, lock=True)).get(local_id, [])
    if not can_refresh and any(row.source == source for row in rows):
        return ""
    contenders = {row.source for row in rows} | {str(source)}
    if len(contenders) == 1:
        return ""
    priority = FieldPriority(await read_source_policies(session))

    def rank(name: str) -> tuple[int, bool, str]:
        return priority.rank(
            "locg" if name == "locg" else MetadataSource(name), MetadataDomain.CORE
        )

    order = ",".join(sorted(contenders, key=rank))
    # Each surviving link must retain the decision if another is unlinked.
    changed = []
    for row in rows:
        if row.source != source and row.raw_labels.get("accepted_order") != order:
            row.raw_labels = {**row.raw_labels, "accepted_order": order}
            changed.append(row)
    if changed:
        await session.flush(changed)
    return order


async def _record(
    session: AsyncSession, link: Link, source: PrioritySource, **labels: str | None
) -> None:
    if link.verification_state != IdentityVerificationState.VERIFIED:
        return
    owner = (
        Record.series_identity_id
        if isinstance(link, SeriesExternalIdentity)
        else Record.issue_identity_id
    )
    values = {k: v for k, v in labels.items() if v and v.isprintable() and len(v) <= 500}
    if not values:
        return
    facts = _facts(values)
    if not any(facts.model_dump().values()) and not values.get("publication"):
        return
    # Listing a volume again must not replace the full detail from the same link.
    can_refresh = bool(
        source != "locg"
        or not isinstance(link, IssueExternalIdentity)
        or labels.get("label")
        or labels.get("construction")
    )
    if order := await _accept_order(session, link, source, can_refresh=can_refresh):
        values["accepted_order"] = order
    payload = {
        **facts.model_dump(mode="json", exclude={"distribution"}),
        "external_id": link.external_id,
        "identity_revision": link.revision,
        "raw_labels": values,
    }
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(Record).values({owner.key: link.id, "source": source, **payload})
    changed = (Record.external_id != link.external_id) | (Record.identity_revision != link.revision)
    reconciled = Record.raw_labels["reconciled"].as_string().is_not(None)
    if can_refresh:
        changed = changed | (
            ~reconciled
            & (cast(Record.raw_labels, String) != cast(statement.excluded.raw_labels, String))
        )
    # The guarded upsert locks an existing observation before we read its
    # accepted fields. A replacement identity always starts from scratch.
    written = await session.scalar(
        statement.on_conflict_do_update(
            index_elements=[owner, Record.source],
            set_={**payload, "updated_at": func.now()},
            where=changed,
        )
        .returning(Record)
        .execution_options(populate_existing=True)
    )
    if written is not None or not can_refresh:
        return
    row = await session.scalar(
        select(Record)
        .where(owner == link.id, Record.source == source, reconciled)
        .execution_options(populate_existing=True)
    )
    if row is not None:
        _refresh_reconciled(row, values, facts)
        await session.flush([row])


async def record_series(
    session: AsyncSession,
    series_id: int,
    profiles: Iterable[ProviderSeriesRead],
    *,
    reviewed_gcd: bool = False,
) -> None:
    links = {
        link.identity_namespace: link
        for link in await session.scalars(
            select(SeriesExternalIdentity).where(SeriesExternalIdentity.series_id == series_id)
        )
    }
    for profile in profiles:
        namespace = profile.source.identity_namespace
        link = links.get(namespace)
        if (
            not link
            or profile.identity_namespace != namespace
            or link.external_id != profile.external_id
            or (reviewed_gcd and namespace is IdentityNamespace.GCD)
        ):
            continue
        binding = profile.publication_choices.get("binding")
        dimensions = profile.publication_choices.get("dimensions")
        await _record(
            session,
            link,
            profile.source,
            title=profile.title,
            label=profile.series_type,
            publication=profile.publication_type,
            publishing=profile.publishing_format,
            binding=binding if isinstance(binding, str) else None,
            dimensions=dimensions if isinstance(dimensions, str) else None,
        )


async def record_issue(session: AsyncSession, issue_id: int, profile: ProviderIssueRead) -> None:
    # Only Comic Vine uses the issue name itself as an edition/ordinal label.
    # Do not interpret arbitrary story titles, e.g. "The Last Annual".
    if (
        profile.source.identity_namespace != IdentityNamespace.COMICVINE
        or profile.identity_namespace != IdentityNamespace.COMICVINE
    ):
        return
    title = comicvine_label(profile.title)
    if not title:
        return
    link = await session.scalar(
        select(IssueExternalIdentity)
        .join(Issue, Issue.id == IssueExternalIdentity.issue_id)
        .join(SeriesExternalIdentity, SeriesExternalIdentity.series_id == Issue.series_id)
        .where(
            IssueExternalIdentity.issue_id == issue_id,
            IssueExternalIdentity.identity_namespace == IdentityNamespace.COMICVINE,
            IssueExternalIdentity.external_id == profile.external_id,
            SeriesExternalIdentity.identity_namespace == IdentityNamespace.COMICVINE,
            SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
            SeriesExternalIdentity.external_id == profile.series_external_id,
        )
    )
    if link:
        await _record(session, link, profile.source, title=title)


async def record_locg_series(
    session: AsyncSession, link: SeriesExternalIdentity, hit: SeriesHit
) -> None:
    if link.identity_namespace == IdentityNamespace.LOCG and link.external_id == str(hit.id):
        await _record(
            session,
            link,
            "locg",
            title=hit.title,
            publishing=hit.overview.archive_format if hit.overview else None,
        )


async def record_locg_issue(
    session: AsyncSession,
    link: IssueExternalIdentity,
    publication: Publication | None,
    detail: IssueDetails | None = None,
) -> None:
    if link.identity_namespace != IdentityNamespace.LOCG or (
        publication and (publication.variant_of or link.external_id != str(publication.id))
    ):
        return
    await _record(
        session,
        link,
        "locg",
        title=publication.title if publication else None,
        label=detail.edition_format if detail else None,
        construction=detail.cover_type if detail else None,
    )


async def _observations(
    session: AsyncSession, local_ids: set[int], *, issue: bool, lock: bool = False
) -> dict[int, list[Record]]:
    if not local_ids:
        return {}
    owner = IssueExternalIdentity if issue else SeriesExternalIdentity
    key = IssueExternalIdentity.issue_id if issue else SeriesExternalIdentity.series_id
    query = (
        select(key, Record)
        .select_from(Record)
        .join(owner)
        .where(
            key.in_(local_ids),
            owner.verification_state == IdentityVerificationState.VERIFIED,
            owner.external_id == Record.external_id,
            owner.revision == Record.identity_revision,
        )
    )
    if lock:
        # A sibling may have gained reconciled fields since the last read.
        query = (
            query.order_by(Record.id)
            .with_for_update(of=Record)
            .execution_options(populate_existing=True)
        )
    rows = await session.execute(query)
    result: dict[int, list[Record]] = {}
    for local_id, record in rows:
        result.setdefault(local_id, []).append(record)
    return result


async def import_publications(
    session: AsyncSession, issue_ids: set[int], *, include_series: bool = True
) -> dict[int, dict[str, dict[str, object]]]:
    """Read verified publication labels for the requested issues in one round trip."""
    result: dict[int, dict[str, dict[str, object]]] = {}
    if not issue_ids:
        return result
    queries = []
    for scope, owner, condition in (
        ("series", SeriesExternalIdentity, SeriesExternalIdentity.series_id == Issue.series_id),
        ("issue", IssueExternalIdentity, IssueExternalIdentity.issue_id == Issue.id),
    ):
        if scope == "series" and not include_series:
            continue
        queries.append(
            select(Issue.id, Record.source, Record.raw_labels, literal(scope))
            .select_from(Issue)
            .join(owner, condition)
            .join_from(owner, Record)
            .where(
                Issue.id.in_(issue_ids),
                owner.verification_state == IdentityVerificationState.VERIFIED,
                owner.external_id == Record.external_id,
                owner.revision == Record.identity_revision,
            )
        )
    rows = await session.execute(union_all(*queries))
    for iid, source, labels, scope in rows:
        facts = _facts(labels).model_dump(mode="json", exclude_defaults=True)
        if facts:
            result.setdefault(iid, {})[f"{source}_{scope}"] = facts
    return result


class _Resolved:
    def __init__(self) -> None:
        self.values: dict[str, object] = {}
        self.sources: dict[str, str] = {}
        self.conflicts: set[str] = set()
        self.inherited: set[str] = set()
        self.series_distribution: tuple[object, str] | None = None

    def apply(self, rows: list[Record], *, issue: bool) -> None:
        # Older observations predate recorded priority. Never infer their decision
        # from today's settings or the database's incidental result ordering.
        orders = {r.raw_labels["accepted_order"] for r in rows if "accepted_order" in r.raw_labels}
        order = next(iter(orders)).split(",") if len(orders) == 1 else []
        rows.sort(key=lambda r: (order.index(r.source) if r.source in order else len(order), r.id))
        observations = [(row.source, _facts(row.raw_labels)) for row in rows]
        for key in PublicationFacts.model_fields:
            evidence = [(source, getattr(r, key)) for source, r in observations if getattr(r, key)]
            if not evidence:
                continue
            source, value = evidence[0]
            if key in {"edition_types", "distribution"}:
                value = tuple(dict.fromkeys(t for _, types in evidence for t in types))
            elif any(item != value for _, item in evidence[1:]):
                self.conflicts.add(key)
            if not order and len(evidence) > 1 and all(v == value for _, v in evidence):
                source = "corroborated"
            self.values[key] = value
            self.sources[key] = source
            if issue:
                self.inherited.discard(key)

    def physical(
        self,
        baseline: SavedMetadataBaseline | None,
        field: str,
        saved: str | None,
        *,
        cover_type: str | None = None,
    ) -> None:
        kind = MetadataEntityKind.SERIES if field == "binding" else MetadataEntityKind.ISSUE
        origins = {o.field: o for o in baseline.snapshot.origins} if baseline else {}
        facts = normalize(binding=saved)
        construction = normalize(construction=cover_type).construction
        for canonical, key in PUBLICATION_FIELDS.items():
            # A field-level decision supersedes only its part of a compound label.
            # An unlocked issue clear resumes inheritance; a locked blank does not.
            if baseline and (decision := origins.get(canonical)):
                selected = getattr(baseline.snapshot.values, canonical)
                if (
                    key == "distribution"
                    and not selected
                    and not decision.user_override
                    and self.series_distribution
                ):
                    self.values[key], self.sources[key] = self.series_distribution
                    self.inherited.add(key)
                    continue
                # Clearing an issue override releases the field to verified evidence.
                # Never replace a known physical issue value with a blank decision.
                if (
                    kind == MetadataEntityKind.ISSUE
                    and canonical in INHERITABLE_PUBLICATION_FIELDS
                    and not selected
                    and not decision.user_override
                    and self.values.get(key)
                ):
                    continue
                if selected or decision.user_override or key not in self.inherited:
                    self.values[key] = (
                        ((selected,) if selected else ())
                        if key in {"edition_types", "distribution"}
                        else selected
                    )
                    self.sources[key] = str(decision.copied_from or decision.source or "library")
                    self.inherited.discard(key)
                continue
            if key not in {"binding", "construction", "publishing_format"}:
                continue
            origin = origins.get(field)
            value = getattr(facts, key)
            if key == "publishing_format":
                if (
                    kind != MetadataEntityKind.SERIES
                    or not baseline
                    or baseline.snapshot.values.archive_format != "Limited Series"
                ):
                    continue
                origin = origins.get("archive_format")
                value = "limited_series"
            if key == "construction" and kind == MetadataEntityKind.ISSUE and construction:
                value, origin = construction, origins.get("cover_type")
            if (origin and origin.user_override) or (
                value
                and (
                    key not in self.values
                    or key in self.inherited
                    or not origin
                    or not origin.managed_source
                )
            ):
                self.values[key] = value
                self.sources[key] = (
                    str(origin.copied_from or origin.source or "library") if origin else "library"
                )
                self.inherited.discard(key)

    def legacy_defaults(self, kind: str | None, *, issue: bool = False) -> None:
        defaults = legacy_publication(kind)
        for key in PUBLICATION_FIELDS.values():
            value = getattr(defaults, key)
            if not value or value == self.values.get(key):
                continue
            if key in self.values and not (
                issue
                and key in self.inherited
                and kind != "issue"
                and self.sources.get(key) == "legacy"
            ):
                continue
            self.values[key] = value
            self.sources[key] = "legacy"
            self.inherited.discard(key)

    def legacy_designation(self, issue_type: str | None, series_type: str) -> None:
        # Generic issue records also exist in book, one-shot and dedicated annual runs.
        if "issue_designation" in self.values:
            return
        kind = series_type if issue_type == "issue" else issue_type
        if kind in {"annual", "special"}:
            value = kind
        elif (
            kind == "standard"
            and self.conflicts.isdisjoint({"publication_type", "publishing_format"})
            and self.values.get("publication_type") == "single_issue"
            and self.values.get("publishing_format") != "one_shot"
            and not any(self.values.get(k) for k in ("binding", "edition_types", "volume_number"))
        ):
            value = "regular"
        else:
            return
        self.values["issue_designation"] = value
        self.sources["issue_designation"] = "legacy"

    def read(self) -> PublicationRead:
        # Wait until issue evidence and tracking fallbacks have been considered.
        # Removing the series choice earlier could let a legacy guess fill the gap.
        withheld = self.inherited & self.conflicts
        return PublicationRead.model_validate(
            {
                **{k: v for k, v in self.values.items() if k not in withheld},
                "sources": {k: v for k, v in self.sources.items() if k not in withheld},
                "conflicts": sorted(self.conflicts),
                "inherited": sorted(self.inherited - withheld),
            }
        )


@dataclass(frozen=True)
class PublicationTarget:
    series_id: int
    series_type: str
    binding: str | None
    issue_id: int | None = None
    issue_type: str | None = None


async def classification(
    session: AsyncSession,
    series: Series,
    issue_id: int | None = None,
    *,
    editor: bool = False,
    issue_type: str | None = None,
) -> PublicationRead:
    target = PublicationTarget(series.id, series.series_type, series.binding, issue_id, issue_type)
    return (await classifications(session, [target], editor=editor))[0]


async def classifications(
    session: AsyncSession,
    targets: Sequence[PublicationTarget],
    *,
    editor: bool,
    series_values: dict[int, SavedMetadataBaseline] | None = None,
    issue_values: dict[int, SavedMetadataBaseline] | None = None,
    include_registered_file: bool = True,
) -> list[PublicationRead]:
    """Resolve a page in input order, with no per-issue queries or provider requests."""
    if not targets:
        return []
    series_ids = {t.series_id for t in targets}
    issue_ids = {t.issue_id for t in targets if t.issue_id is not None}
    series_rows = await _observations(session, series_ids, issue=False)
    issue_rows = await _observations(session, issue_ids, issue=True)
    if series_values is None:
        series_values = await load_metadata_baselines(
            session, MetadataEntityKind.SERIES, series_ids
        )
    if issue_values is None:
        issue_values = await load_metadata_baselines(session, MetadataEntityKind.ISSUE, issue_ids)
    files: dict[int, dict[str, Any]] = {}
    editions = {}
    if issue_ids and include_registered_file:
        for iid, snapshot in await session.execute(
            select(LibraryFile.issue_id, LibraryFile.naming_snapshot)
            .where(LibraryFile.issue_id.in_(issue_ids))
            .order_by(LibraryFile.id)
        ):
            if iid is not None:
                files.setdefault(iid, snapshot)
    if issue_ids:
        for iid, label, cover in await session.execute(
            select(
                IssueEdition.issue_id, IssueEdition.edition_format, IssueEdition.cover_type
            ).where(IssueEdition.issue_id.in_(issue_ids), IssueEdition.edition_key == "library")
        ):
            editions[iid] = (label, cover)

    runs: dict[int, _Resolved] = {}
    results: list[PublicationRead] = []
    for target in targets:
        sid, issue_id = target.series_id, target.issue_id
        if sid not in runs:
            run = _Resolved()
            run.apply(series_rows.get(sid, []), issue=False)
            run.physical(series_values.get(sid), "binding", target.binding)
            if editor:
                run.legacy_defaults(target.series_type)
            runs[sid] = run
        run = runs[sid]
        if issue_id is None:
            results.append(run.read())
            continue
        result = _Resolved()
        result.values = run.values.copy()
        result.sources = run.sources.copy()
        # A run's volume is not the sequence number of an individual book.
        for key in ("volume_number", "volume_designation"):
            result.values.pop(key, None)
            result.sources.pop(key, None)
        result.inherited.update(result.values)
        # Issue observations and import evidence can both replace the run default.
        # An explicit unlocked clear must still be able to return to it.
        if "distribution" in result.values:
            result.series_distribution = (
                result.values["distribution"],
                result.sources["distribution"],
            )
        result.apply(issue_rows.get(issue_id, []), issue=True)
        if placed := saved_publication(files.get(issue_id), issue_id):
            for key in PublicationFacts.model_fields:
                value = getattr(placed, key)
                if value and (key in result.inherited or not result.values.get(key)):
                    result.values[key] = value
                    result.sources[key] = "import"
                    result.inherited.discard(key)
        label, cover = editions.get(issue_id, (None, None))
        result.physical(issue_values.get(issue_id), "edition_format", label, cover_type=cover)
        result.conflicts.update(run.conflicts & result.inherited)
        if editor:
            result.legacy_defaults(target.issue_type, issue=True)
            result.legacy_designation(target.issue_type, target.series_type)
        results.append(result.read())
    return results
