"""Reconcile explicit imprint references without renaming shared rows or copying defaults."""

import hashlib
import json
from dataclasses import asdict, dataclass, replace
from itertools import batched

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import literal, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.issue_numbers import format_issue_number
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.publisher_names import PublisherNames
from pullbox.core.publisher_relationships import is_imprint_label
from pullbox.models import Imprint, Issue, Publisher, Series
from pullbox.models.metadata_baseline import IssueMetadataBaseline, SeriesMetadataBaseline
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services import publisher_relationships
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    save_metadata_baselines,
    verified_baseline_identities,
)
from pullbox.services.metadata_imprints import accepted_imprint, ensure_imprints
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.publisher_registry import lock_registry, publisher_names
from pullbox.services.publisher_relationships import Relationship, Report


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="reconcile-imprints-v1")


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
    publisher_id: int | None = None
    state_hash: str = ""

    @property
    def code(self) -> str:
        return f"{self.kind.value}:{self.id}"

    @property
    def ready(self) -> bool:
        return bool(
            self.publisher_id
            and self.proposed
            and not self.requires_relationship
            and not self.reason
        )


@dataclass(frozen=True)
class Preview:
    compared: int
    records: tuple[Change, ...]

    @property
    def ready_codes(self) -> tuple[str, ...]:
        return tuple(item.code for item in self.records if item.ready)

    def fingerprint(self) -> str:
        changes = [asdict(item) for item in self.records if item.ready]
        return hashlib.sha256(json.dumps(changes, sort_keys=True).encode()).hexdigest()

    def confirmation(self, user_id: int) -> str:
        return _signer().dumps([user_id, self.fingerprint()])


@dataclass(frozen=True)
class _Reference:
    series_id: int
    title: str
    publisher: str | None
    series_imprint: str | None
    owner: str
    imprint: str
    publisher_id: int | None
    owner_id: int
    imprint_id: int
    series_imprint_id: int | None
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
            or row.owner_id != row.publisher_id
            or not label
            or label != relationship.imprint
        ):
            return replace(item, reason="The publisher relationship does not verify this imprint.")
    elif row.owner_id != row.publisher_id:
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
    return replace(
        item,
        proposed_publisher=parent,
        proposed=label,
        requires_relationship=pending,
        publisher_id=row.publisher_id,
        state_hash=hashlib.sha256(json.dumps(asdict(row)).encode()).hexdigest(),
    )


async def _check_saved(
    session: AsyncSession,
    kind: Kind,
    candidates: list[Change],
    writes: dict[str, MetadataBaselineWrite] | None,
) -> list[Change]:
    """Load snapshots and identities only for actual differences, in bounded batches."""
    model: type[SeriesMetadataBaseline] | type[IssueMetadataBaseline]
    if kind == Kind.SERIES:
        target, model = SeriesMetadataBaseline.series_id, SeriesMetadataBaseline
    else:
        target, model = IssueMetadataBaseline.issue_id, IssueMetadataBaseline
    records = []
    for batch in batched(candidates, 200):
        ids = [item.id for item in batch]
        links = await verified_baseline_identities(session, kind, ids)
        saved = {
            local_id: (revision, raw)
            for local_id, revision, raw in await session.execute(
                select(target, model.revision, model.snapshot_json).where(target.in_(ids))
            )
        }
        for item in batch:
            revision, raw = saved.get(item.id, (0, ""))
            try:
                baseline = MetadataSnapshot.model_validate_json(raw)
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
            elif item.ready:
                state = hashlib.sha256(json.dumps([item.state_hash, revision, raw]).encode())
                item = replace(item, state_hash=state.hexdigest())
                if writes is not None:
                    writes[item.code] = MetadataBaselineWrite(item.id, baseline, revision)
            records.append(item)
    return records


async def preview(session: AsyncSession, relationships: Report) -> Preview:
    return await _plan(session, relationships)


async def _plan(
    session: AsyncSession,
    relationships: Report,
    selected: tuple[Change, ...] = (),
    writes: dict[str, MetadataBaselineWrite] | None = None,
) -> Preview:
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
            Series.publisher_id,
            Imprint.publisher_id,
            Imprint.id,
            Series.imprint_id,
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
        )
        if writes is not None:
            ids = [item.id for item in selected if item.kind == kind]
            if not ids:
                continue
            if issue:
                query = (
                    query.where(Issue.id.in_(ids))
                    .order_by(Series.id, Issue.id)
                    .with_for_update(of=[Series, Issue])
                )
            else:
                query = (
                    query.where(Series.id.in_(ids)).order_by(Series.id).with_for_update(of=Series)
                )
        else:
            query = query.order_by(Series.sort_title, Series.id)
            if issue:
                query = query.order_by(Issue.issue_number, Issue.id)
        rows = await session.stream(query.execution_options(yield_per=200))
        candidates = []
        async for (
            series_id,
            title,
            publisher,
            series_imprint,
            owner_name,
            imprint,
            publisher_id,
            owner_id,
            imprint_id,
            series_imprint_id,
            issue_id,
            number,
            designation,
        ) in rows:
            compared += 1
            row = _Reference(
                series_id,
                title,
                publisher,
                series_imprint,
                owner_name,
                imprint,
                publisher_id,
                owner_id,
                imprint_id,
                series_imprint_id,
                issue_id,
                number,
                designation,
            )
            if item := _compare(row, names, pairs.get(row.series_id)):
                candidates.append(item)
        records.extend(await _check_saved(session, kind, candidates, writes))
    return Preview(compared, tuple(records))


async def apply(session: AsyncSession, user_id: int, token: str, selected: list[str]) -> int:
    try:
        proof = _signer().loads(token, max_age=900)
    except BadSignature as exc:
        raise ValueError("Invalid or expired imprint preview.") from exc
    wanted = set(selected)
    if not wanted or len(wanted) != len(selected) or proof[0] != user_id:
        raise ValueError("Invalid imprint selection.")

    # Finish catalog reads before taking any write locks. A proposed publisher
    # is never a valid owner until the separate relationship change is saved.
    relationships = await publisher_relationships.preview(session)
    plan = await preview(session, relationships)
    if proof != [user_id, plan.fingerprint()] or not wanted.issubset(plan.ready_codes):
        raise ValueError("The imprint preview changed.")
    # Check children before their parents: updating a series imprint would
    # otherwise invalidate the parent evidence for an issue in a later batch.
    approved = (item for item in reversed(plan.records) if item.code in wanted)
    async with metadata_write_scope(session):
        await lock_registry(session)
        for batch in batched(approved, 200):
            writes: dict[str, MetadataBaselineWrite] = {}
            checked = await _plan(session, relationships, batch, writes)
            if set(checked.records) != set(batch) or len(writes) != len(batch):
                raise ValueError("The selected imprints changed.")
            await _publish(session, batch, writes)
    return len(wanted)


async def _publish(
    session: AsyncSession, batch: tuple[Change, ...], writes: dict[str, MetadataBaselineWrite]
) -> None:
    targets = {
        (item.publisher_id, item.proposed) for item in batch if item.publisher_id is not None
    }
    ids = await ensure_imprints(session, targets, canonical_only=True)
    saved = []
    for item in batch:
        assert item.publisher_id is not None
        write = writes[item.code]
        previous = write.snapshot
        values = previous.values.model_copy(update={"imprint": item.proposed})
        snapshot = previous.model_copy(update={"values": values})
        saved.append(replace(write, snapshot=snapshot))
        # Baseline publication already updates changed explicit issue values.
        # Series and owner-only moves need their reference updated directly.
        if item.kind == Kind.ISSUE and accepted_imprint(previous) != accepted_imprint(snapshot):
            continue
        model = Issue if item.kind == Kind.ISSUE else Series
        await session.execute(
            update(model)
            .where(model.id == item.id)
            .values(imprint_id=ids[item.publisher_id, item.proposed])
        )
    await save_metadata_baselines(session, saved, workflow="reconcile")
