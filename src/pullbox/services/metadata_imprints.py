"""Publisher-scoped imprint choices for issues and series."""

from sqlalchemy import select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import Imprint, Issue, Series
from pullbox.schemas.metadata_snapshot import MetadataSnapshot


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
    session: AsyncSession, requested: set[tuple[int, str]]
) -> dict[tuple[int, str], int]:
    if not requested:
        return {}
    # Concurrent edits to siblings may both be the publisher's first use of the name.
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    pairs = sorted(requested)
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
    return {(owner, name): pk for owner, name, pk in rows}
