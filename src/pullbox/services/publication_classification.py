"""Verified observations follow their links. Resolve defaults only on detail reads."""

from __future__ import annotations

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
from pullbox.services.metadata_baselines import load_metadata_baseline
from pullbox.services.metadata_sources import read_source_policies

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.models.series import Series
    from pullbox.providers.metadata.locg import IssueDetails, Publication, SeriesHit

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
    payload = {
        **facts.model_dump(mode="json", exclude={"distribution"}),
        "external_id": link.external_id,
        "identity_revision": link.revision,
        "raw_labels": values,
    }
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(Record).values({owner.key: link.id, "source": source, **payload})
    changed = (Record.external_id != link.external_id) | (Record.identity_revision != link.revision)
    # Listing a volume again must not replace the full detail from the same link.
    can_refresh = (
        source != "locg"
        or not isinstance(link, IssueExternalIdentity)
        or labels.get("label")
        or labels.get("construction")
    )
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


async def _observations(session: AsyncSession, local_id: int, *, issue: bool) -> list[Record]:
    owner = IssueExternalIdentity if issue else SeriesExternalIdentity
    key = IssueExternalIdentity.issue_id if issue else SeriesExternalIdentity.series_id
    return list(
        await session.scalars(
            select(Record)
            .join(owner)
            .where(
                key == local_id,
                owner.verification_state == IdentityVerificationState.VERIFIED,
                owner.external_id == Record.external_id,
                owner.revision == Record.identity_revision,
            )
        )
    )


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
    def __init__(self, priority: FieldPriority):
        self.priority = priority
        self.values: dict[str, object] = {}
        self.sources: dict[str, str] = {}
        self.conflicts: set[str] = set()
        self.inherited: set[str] = set()
        self.series_distribution: tuple[object, str] | None = None

    def apply(self, rows: list[Record], *, issue: bool) -> None:
        def rank(row: Record) -> tuple[int, bool, str]:
            source: PrioritySource = "locg" if row.source == "locg" else MetadataSource(row.source)
            return self.priority.rank(source, MetadataDomain.CORE)

        rows.sort(key=rank)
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
            self.values[key] = value
            self.sources[key] = source
            if issue:
                self.inherited.discard(key)

    async def physical(
        self,
        session: AsyncSession,
        local_id: int,
        field: str,
        saved: str | None,
        *,
        cover_type: str | None = None,
    ) -> None:
        kind = MetadataEntityKind.SERIES if field == "binding" else MetadataEntityKind.ISSUE
        baseline = await load_metadata_baseline(session, kind, local_id)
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


async def classification(
    session: AsyncSession,
    series: Series,
    issue_id: int | None = None,
    *,
    editor: bool = False,
    issue_type: str | None = None,
) -> PublicationRead:
    result = _Resolved(FieldPriority(await read_source_policies(session)))
    result.apply(await _observations(session, series.id, issue=False), issue=False)
    await result.physical(session, series.id, "binding", series.binding)
    if editor:
        result.legacy_defaults(series.series_type)
    if issue_id is not None:
        # A run's volume is not the sequence number of an individual book.
        for key in ("volume_number", "volume_designation"):
            result.values.pop(key, None)
            result.sources.pop(key, None)
            result.conflicts.discard(key)
        result.inherited.update(result.values)
        # A disagreement on the series does not invalidate independent issue evidence.
        series_conflicts = result.conflicts
        result.conflicts = set()
        # Issue observations and import evidence can both replace the run default.
        # An explicit unlocked clear must still be able to return to it.
        if "distribution" in result.values:
            result.series_distribution = (
                result.values["distribution"],
                result.sources["distribution"],
            )
        result.apply(await _observations(session, issue_id, issue=True), issue=True)
        snapshot = await session.scalar(
            select(LibraryFile.naming_snapshot).where(LibraryFile.issue_id == issue_id)
        )
        if placed := saved_publication(snapshot, issue_id):
            for key in PublicationFacts.model_fields:
                value = getattr(placed, key)
                if value and (key in result.inherited or not result.values.get(key)):
                    result.values[key] = value
                    result.sources[key] = "import"
                    result.inherited.discard(key)
        edition = (
            await session.execute(
                select(IssueEdition.edition_format, IssueEdition.cover_type).where(
                    IssueEdition.issue_id == issue_id, IssueEdition.edition_key == "library"
                )
            )
        ).one_or_none()
        await result.physical(
            session,
            issue_id,
            "edition_format",
            edition.edition_format if edition else None,
            cover_type=edition.cover_type if edition else None,
        )
        result.conflicts.update(series_conflicts & result.inherited)
        if editor:
            result.legacy_defaults(issue_type, issue=True)
            result.legacy_designation(issue_type, series.series_type)
    return result.read()
