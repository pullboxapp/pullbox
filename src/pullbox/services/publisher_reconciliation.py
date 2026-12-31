"""Preview exact, library-only publisher changes without merging publisher records."""

import hashlib
import json
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from itertools import batched

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.core.publisher_names import BUILTINS, key
from pullbox.models import Issue, Publisher, Series, StoryArc
from pullbox.models.metadata_baseline import SeriesMetadataBaseline, StoryArcMetadataBaseline
from pullbox.models.story_arc import StoryArcLifecycle
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    save_metadata_baselines,
    verified_baseline_identities,
)
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.publisher_registry import lock_registry, publisher_names


@dataclass(frozen=True)
class Target:
    kind: Kind
    id: int
    title: str
    publisher: str
    revision: int | None
    arc_revision: int | None
    snapshot_hash: str
    reason: str = ""
    locked: bool = False


@dataclass(frozen=True)
class Change:
    code: str
    source_id: int
    target_id: int
    source: str
    name: str
    source_cv: int | None
    target_cv: int | None
    records: tuple[Target, ...]

    @property
    def locked(self) -> tuple[Target, ...]:
        return tuple(record for record in self.records if record.locked)


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="reconcile-publishers-v1")


@dataclass(frozen=True)
class Preview:
    changes: tuple[Change, ...]
    held: tuple[Target, ...]
    spellings: tuple[Change, ...] = ()

    @property
    def ready(self) -> int:
        return sum(len(change.records) for change in self.changes)

    @property
    def requiring_confirmation(self) -> int:
        return sum(len(change.records) for change in self.spellings)

    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()

    def confirmation(self, user_id: int) -> str:
        return _signer().dumps([user_id, self.fingerprint()])


type Snapshots = dict[tuple[Kind, int], MetadataSnapshot]


async def _references(
    session: AsyncSession,
    owners: dict[int, Publisher],
    snapshots: Snapshots | None,
    *,
    casing_only: set[int],
) -> dict[int, list[Target]]:
    refs: dict[int, list[Target]] = defaultdict(list)
    if not owners:
        return refs
    issue_imprint = (
        select(Issue.id).where(Issue.series_id == Series.id, Issue.imprint_id.is_not(None)).exists()
    )
    arcs = (
        select(
            StoryArc.id,
            StoryArc.publisher_id,
            StoryArc.name,
            StoryArc.revision,
            StoryArc.lifecycle,
            StoryArcMetadataBaseline.revision,
            StoryArcMetadataBaseline.snapshot_json,
        )
        .outerjoin(StoryArcMetadataBaseline, StoryArcMetadataBaseline.story_arc_id == StoryArc.id)
        .where(StoryArc.publisher_id.in_(owners))
        .order_by(StoryArc.id)
    )
    series = (
        select(
            Series.id,
            Series.publisher_id,
            Series.title,
            Series.imprint_id.is_not(None) | issue_imprint,
            SeriesMetadataBaseline.revision,
            SeriesMetadataBaseline.snapshot_json,
        )
        .outerjoin(SeriesMetadataBaseline, SeriesMetadataBaseline.series_id == Series.id)
        .where(Series.publisher_id.in_(owners))
        .order_by(Series.id)
    )
    if snapshots is not None:
        arcs = arcs.with_for_update(of=StoryArc)
        series = series.with_for_update(of=Series)
    for kind, query in ((Kind.STORY_ARC, arcs), (Kind.SERIES, series)):
        rows = await session.stream(query.execution_options(yield_per=200))
        async for chunk in rows.partitions(200):
            verified = await verified_baseline_identities(session, kind, [r[0] for r in chunk])
            for row in chunk:
                local_id, owner_id, title = row[:3]
                revision, raw = row[-2:]
                name = owners[owner_id].name
                reason = ""
                locked = False
                if kind is Kind.STORY_ARC and row[4] != StoryArcLifecycle.ACTIVE:
                    reason = "Archived Story Arc."
                elif kind is Kind.SERIES and row[3] and owner_id not in casing_only:
                    reason = "Review the series or issue imprint separately."
                elif not raw:
                    reason = "No saved metadata to compare."
                else:
                    try:
                        saved = MetadataSnapshot.model_validate_json(raw)
                    except ValueError:
                        reason = "The saved metadata could not be verified."
                    else:
                        origin = next((o for o in saved.origins if o.field == "publisher"), None)
                        if (
                            saved.entity_kind != kind
                            or saved.values.publisher != name
                            or not origin
                        ):
                            reason = (
                                "Publisher differs from the saved metadata or has no source record."
                            )
                        elif set(saved.identities) != verified[local_id]:
                            reason = "The provider links changed. Check the links before updating."
                        else:
                            locked = origin.user_override
                            if snapshots is not None:
                                snapshots[kind, local_id] = saved
                refs[owner_id].append(
                    Target(
                        kind,
                        local_id,
                        title,
                        name,
                        revision,
                        row[3] if kind is Kind.STORY_ARC else None,
                        hashlib.sha256((raw or "").encode()).hexdigest(),
                        reason,
                        locked,
                    )
                )
    return refs


async def preview(session: AsyncSession) -> Preview:
    return await _plan(session, None)


async def _plan(session: AsyncSession, snapshots: Snapshots | None) -> Preview:
    rules = await publisher_names(session)
    query = select(Publisher).order_by(Publisher.id).execution_options(populate_existing=True)
    if snapshots is not None:
        query = query.with_for_update()
    groups: dict[str, list[Publisher]] = defaultdict(list)
    sources: dict[int, Publisher] = {}
    for publisher in await session.scalars(query):
        # Custom aliases apply to future lookups, not mass changes. Never split an imprint.
        token = key(publisher.name)
        standard = BUILTINS.get(token)
        if not standard or token in rules.aliases or key(standard) in rules.aliases:
            continue
        groups[standard].append(publisher)
        if publisher.name != standard:
            sources[publisher.id] = publisher

    # An in-place capitalization fix keeps both the owner ID and every
    # publisher-scoped imprint intact. Never extend this to reassignment.
    casing_only = {
        group[0].id
        for name, group in groups.items()
        if len(group) == 1 and group[0].name.casefold() == name.casefold()
    }
    targets = await _references(session, sources, snapshots, casing_only=casing_only)
    changes: list[Change] = []
    spellings: list[Change] = []
    held: list[Target] = []
    for name, group in sorted(groups.items()):
        exact = [p for p in group if p.name == name]
        for source in group:
            refs = targets.get(source.id)
            if not refs:
                continue
            reason = ""
            if len(group) > 1 and len(exact) != 1:
                reason = "Multiple publishers match. Review the publisher records."
            elif exact and source.comicvine_id is not None:
                reason = "Reassigning would detach a Comic Vine publisher ID."
            elif not exact and any(t.reason for t in refs):
                reason = "Another record using this publisher prevents a shared rename."
            ready = []
            for ref in refs:
                if exact and ref.locked:
                    held.append(
                        replace(
                            ref,
                            reason="Publisher is locked. Unlock it in Edit metadata to include it.",
                        )
                    )
                elif ref.reason or reason:
                    held.append(replace(ref, reason=ref.reason or reason))
                else:
                    ready.append(ref)
            if not ready:
                continue
            target = exact[0] if exact else source
            # Renaming a shared row is indivisible. Reassignments can leave locked arcs behind.
            batches: dict[str, list[Target]] = defaultdict(list)
            for ref in ready:
                if not exact:
                    code = f"rename:{source.id}"
                elif ref.kind is Kind.STORY_ARC:
                    code = f"arc:{ref.id}"
                else:
                    code = f"series:{source.id}"
                batches[code].append(ref)
            for code, records in batches.items():
                # Only an indivisible built-in spelling change on the same publisher
                # can include protected records. Never include it in Select all.
                destination = spellings if any(r.locked for r in records) else changes
                destination.append(
                    Change(
                        code,
                        source.id,
                        target.id,
                        source.name,
                        name,
                        source.comicvine_id,
                        target.comicvine_id,
                        tuple(records),
                    )
                )
    return Preview(tuple(changes), tuple(held), tuple(spellings))


async def apply(
    session: AsyncSession,
    user_id: int,
    token: str,
    selected: list[str],
    *,
    confirmed_spelling: str | None = None,
) -> int:
    """Re-read under lock and publish only the reviewed targets in the caller's transaction."""
    try:
        proof = _signer().loads(token, max_age=900)
    except BadSignature as exc:
        raise ValueError("Invalid or expired preview.") from exc
    wanted = set(selected)
    if not wanted or len(wanted) != len(selected):
        raise ValueError("Invalid selection.")
    async with metadata_write_scope(session):
        await lock_registry(session)
        snapshots: Snapshots = {}
        plan = await _plan(session, snapshots)
        if proof != [user_id, plan.fingerprint()]:
            raise ValueError("The preview changed.")
        options = plan.changes
        if confirmed_spelling is not None:
            if selected != [confirmed_spelling]:
                raise ValueError("Confirm one protected publisher spelling at a time.")
            options = plan.spellings
        if not wanted.issubset(c.code for c in options):
            raise ValueError("The preview changed.")
        writes = []
        for change in options:
            if change.code not in wanted:
                continue
            if change.source_id == change.target_id:
                await session.execute(
                    update(Publisher)
                    .where(Publisher.id == change.source_id)
                    .values(name=change.name)
                )
            for group in batched(change.records, 200):
                series_ids = [r.id for r in group if r.kind is Kind.SERIES]
                arc_ids = [r.id for r in group if r.kind is Kind.STORY_ARC]
                if series_ids and change.source_id != change.target_id:
                    await session.execute(
                        update(Series)
                        .where(Series.id.in_(series_ids))
                        .values(publisher_id=change.target_id)
                    )
                if arc_ids:
                    await session.execute(
                        update(StoryArc)
                        .where(StoryArc.id.in_(arc_ids))
                        .values(publisher_id=change.target_id, revision=StoryArc.revision + 1)
                    )
                for ref in group:
                    saved = snapshots[ref.kind, ref.id]
                    values = saved.values.model_copy(update={"publisher": change.name})
                    writes.append(
                        MetadataBaselineWrite(
                            ref.id, saved.model_copy(update={"values": values}), ref.revision or 0
                        )
                    )
        for batch in batched(writes, 200):
            await save_metadata_baselines(session, batch, workflow="reconcile")
    return len(writes)
