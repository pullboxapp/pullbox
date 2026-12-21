"""Publisher-scoped imprint choices for issues and series."""

from sqlalchemy import select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.publisher_names import PublisherNames, key
from pullbox.models import Imprint, Issue, Publisher, Series
from pullbox.schemas.metadata_snapshot import MetadataSnapshot
from pullbox.services.publisher_registry import (
    PublisherMatch,
    lock_registry,
    publisher_names,
    resolve_publisher,
)


async def series_labels(
    session: AsyncSession,
    publisher: str,
    imprint: str | None,
    *,
    current_id: int | None = None,
    allow_split: bool = True,
    comicvine_id: int | None = None,
    create: bool = False,
) -> tuple[PublisherMatch, str | None]:
    """Project the persisted spellings before generating snapshots and file previews."""
    owner = await resolve_publisher(
        session, publisher, current_id=current_id, comicvine_id=comicvine_id, create=create
    )
    name = imprint or (owner.imprint if allow_split else None)
    if not name:
        return owner, None
    names = await publisher_names(session)
    if standard := names.standard_imprint(owner.name, name):
        # ensure_imprints reuses the matching row, not its legacy spelling.
        return owner, standard
    canonical = names.imprint(owner.name, name)
    if owner.id:
        existing = list(
            await session.scalars(select(Imprint.name).where(Imprint.publisher_id == owner.id))
        )
        matches = [
            value for value in existing if key(names.imprint(owner.name, value)) == key(canonical)
        ]
        if len(matches) == 1:
            canonical = matches[0]
    return owner, canonical


def saved_imprint(
    names: PublisherNames,
    publisher: str | None,
    stored: str | None,
    baseline: MetadataSnapshot | None,
) -> str | None:
    """A reused legacy row must not look like an out-of-editor change on refresh."""
    saved = baseline.values.imprint if baseline else None
    if (
        publisher
        and stored
        and saved
        and saved != stored
        and key(names.imprint(publisher, saved)) == key(names.imprint(publisher, stored))
    ):
        return saved
    return stored


def accepted_imprint(snapshot: MetadataSnapshot) -> str | None:
    if snapshot.values.imprint and any(
        origin.field == "imprint"
        and (origin.user_override or origin.provider_managed or origin.copied_from or origin.source)
        for origin in snapshot.origins
    ):
        return snapshot.values.imprint
    return None


async def write_imprints(session: AsyncSession, changes: dict[int, str | None]) -> None:
    if not changes:
        return
    requested: dict[int, tuple[int, str]] = {}
    for issue_id, publisher_id in await session.execute(
        select(Issue.id, Series.publisher_id)
        .join(Series, Issue.series_id == Series.id)
        .where(Issue.id.in_(list(changes)))
    ):
        if name := changes[issue_id]:
            if publisher_id is None:
                raise ValueError("Set the series publisher before assigning an imprint.")
            requested[issue_id] = (publisher_id, name)

    ids = await ensure_imprints(session, set(requested.values()))
    await session.execute(
        update(Issue),
        [
            {"id": issue_id, "imprint_id": ids[requested[issue_id]] if name else None}
            for issue_id, name in changes.items()
        ],
    )


async def ensure_imprints(
    session: AsyncSession, requested: set[tuple[int, str]], *, canonical_only: bool = False
) -> dict[tuple[int, str], int]:
    if not requested:
        return {}
    # Concurrent edits to siblings may both be the publisher's first use of the name.
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    await lock_registry(session)
    names = await publisher_names(session)
    owners = {owner for owner, _ in requested}
    parents = dict(
        (
            await session.execute(
                select(Publisher.id, Publisher.name).where(Publisher.id.in_(owners))
            )
        )
        .tuples()
        .all()
    )
    existing: dict[tuple[int, str], list[str]] = {}
    # Reconciliation must not reuse a legacy spelling or rename it for unselected records.
    if not canonical_only:
        for parent, name in await session.execute(
            select(Imprint.publisher_id, Imprint.name).where(Imprint.publisher_id.in_(owners))
        ):
            canonical = names.imprint(parents[parent], name)
            existing.setdefault((parent, key(canonical)), []).append(name)
    mapped: dict[tuple[int, str], tuple[int, str]] = {}
    for owner, original in sorted(requested):
        target = names.imprint(parents[owner], original)
        candidates = existing.setdefault((owner, key(target)), [target])
        if len(candidates) > 1 and target not in candidates:
            raise ValueError("Multiple imprints match this publisher and name.")
        mapped[owner, original] = (owner, target if target in candidates else candidates[0])
    pairs = sorted(set(mapped.values()))
    await session.execute(
        insert(Imprint)
        .values([{"publisher_id": p, "name": n} for p, n in pairs])
        .on_conflict_do_nothing(index_elements=[Imprint.publisher_id, Imprint.name])
    )
    rows = await session.execute(
        select(Imprint.publisher_id, Imprint.name, Imprint.id).where(
            tuple_(Imprint.publisher_id, Imprint.name).in_(pairs)
        )
    )
    ids = {(owner, name): pk for owner, name, pk in rows}
    return {pair: ids[canonical] for pair, canonical in mapped.items()}
