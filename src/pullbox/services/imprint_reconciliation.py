"""Read-only comparison of stored imprints, never inherited series defaults."""

from dataclasses import dataclass, replace
from itertools import batched

from sqlalchemy import literal, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pullbox.core.issue_numbers import format_issue_number
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.publisher_names import PublisherNames
from pullbox.core.publisher_relationships import is_imprint_label
from pullbox.models import Imprint, Issue, Publisher, Series
from pullbox.models.metadata_baseline import IssueMetadataBaseline, SeriesMetadataBaseline
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.metadata_baselines import verified_baseline_identities
from pullbox.services.publisher_registry import publisher_names
from pullbox.services.publisher_relationships import Relationship, Report


@dataclass(frozen=True)
class Change:
    kind: Kind
    id: int
    title: str
    publisher: str
    imprint: str
    proposed_publisher: str = ""
    proposed: str = ""
    requires_relationship: bool = False
    reason: str = ""


@dataclass(frozen=True)
class Preview:
    compared: int
    records: tuple[Change, ...]


@dataclass(frozen=True)
class _Reference:
    series_id: int
    title: str
    publisher: str | None
    series_imprint: str | None
    owner: str
    imprint: str
    same_owner: bool
    issue_id: int | None
    number: float | None
    designation: str | None


def _compare(
    row: _Reference, names: PublisherNames, relationship: Relationship | None
) -> Change | None:
    item = Change(Kind.SERIES, row.series_id, row.title, row.owner, row.imprint)
    if row.issue_id is not None and row.number is not None:
        number = row.designation or format_issue_number(row.number)
        item = replace(item, kind=Kind.ISSUE, id=row.issue_id, title=f"{row.title} #{number}")

    if not row.publisher:
        return replace(item, reason="The series has no publisher.")
    pending = relationship is not None and not names.same(row.publisher, relationship.publisher)
    parent = relationship.publisher if relationship and pending else row.publisher
    label = names.standard_imprint(parent, row.imprint)
    if pending:
        if (
            not relationship
            or not relationship.verified
            or not row.same_owner
            or not label
            or label != relationship.imprint
        ):
            return replace(item, reason="The publisher relationship does not verify this imprint.")
    elif not row.same_owner:
        # A series-only correction leaves explicit issue values on the old publisher.
        # Require the reviewed parent/imprint pair, not just a similar label.
        if (
            not label
            or label != row.series_imprint
            or not is_imprint_label(names, parent, label, row.owner)
        ):
            return replace(item, reason="The imprint belongs to a different publisher.")
    elif not label:
        if names.split(row.imprint)[1]:
            return replace(item, reason="The series publisher does not verify this imprint.")
        return None
    elif label == row.imprint:
        return None
    return replace(item, proposed_publisher=parent, proposed=label, requires_relationship=pending)


async def _check_saved(session: AsyncSession, kind: Kind, candidates: list[Change]) -> list[Change]:
    """Load snapshots and identities only for actual differences, in bounded batches."""
    if kind == Kind.SERIES:
        target, snapshot = SeriesMetadataBaseline.series_id, SeriesMetadataBaseline.snapshot_json
    else:
        target, snapshot = IssueMetadataBaseline.issue_id, IssueMetadataBaseline.snapshot_json
    records = []
    for batch in batched(candidates, 200):
        ids = [item.id for item in batch]
        links = await verified_baseline_identities(session, kind, ids)
        saved = dict(
            (await session.execute(select(target, snapshot).where(target.in_(ids)))).tuples().all()
        )
        for item in batch:
            try:
                baseline = MetadataSnapshot.model_validate_json(saved.get(item.id, ""))
            except ValueError:
                records.append(replace(item, reason="No verifiable saved metadata."))
                continue
            origin = next((o for o in baseline.origins if o.field == "imprint"), None)
            if origin and origin.user_override:
                item = replace(item, reason="The imprint is locked.")
            elif (
                baseline.entity_kind != kind
                or not origin
                or baseline.values.imprint != item.imprint
            ):
                item = replace(
                    item, reason="The imprint differs from the saved metadata or has no source."
                )
            elif set(baseline.identities) != links[item.id]:
                item = replace(item, reason="The verified provider links have changed.")
            records.append(item)
    return records


async def preview(session: AsyncSession, relationships: Report) -> Preview:
    names = await publisher_names(session)
    pairs = {item.id: item for item in relationships.records}
    owner = aliased(Publisher)
    series_label = aliased(Imprint)
    compared = 0
    records = []
    for kind in (Kind.SERIES, Kind.ISSUE):
        issue = kind == Kind.ISSUE
        query = select(
            Series.id,
            Series.title,
            Publisher.name,
            series_label.name,
            owner.name,
            Imprint.name,
            Imprint.publisher_id == Series.publisher_id,
            Issue.id if issue else literal(None),
            Issue.issue_number if issue else literal(None),
            Issue.issue_number_text if issue else literal(None),
        ).select_from(Series)
        if issue:
            query = query.join(Issue, Issue.series_id == Series.id)
        query = (
            query.join(Imprint, Imprint.id == (Issue.imprint_id if issue else Series.imprint_id))
            .join(owner, owner.id == Imprint.publisher_id)
            .outerjoin(Publisher, Publisher.id == Series.publisher_id)
            .outerjoin(
                series_label,
                (series_label.id == Series.imprint_id)
                & (series_label.publisher_id == Series.publisher_id),
            )
            .order_by(Series.sort_title, Series.id)
        )
        if issue:
            query = query.order_by(Issue.issue_number, Issue.id)
        rows = await session.stream(query.execution_options(yield_per=200))
        candidates = []
        async for values in rows:
            compared += 1
            row = _Reference(*tuple(values))
            if item := _compare(row, names, pairs.get(row.series_id)):
                candidates.append(item)
        records.extend(await _check_saved(session, kind, candidates))
    return Preview(compared, tuple(records))
