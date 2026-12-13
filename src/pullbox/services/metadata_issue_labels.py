"""Independent issue and series labels, plus issue story and reprint titles."""

from itertools import batched

from sqlalchemy import delete, insert, select, tuple_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import IssueLabel, IssueLabelName, IssueTitleEntry, SeriesLabel
from pullbox.schemas.metadata_snapshot import MetadataSnapshot

LABEL_FIELDS = ("genres", "tags", "keywords")
SERIES_LABEL_FIELDS = ("genres", "keywords")
TITLE_FIELDS = ("story_titles", "reprints")


def accepted_labels(snapshot: MetadataSnapshot | None, field: str) -> tuple[str, ...]:
    if snapshot and any(
        origin.field == field and (origin.user_override or origin.provider_managed)
        for origin in snapshot.origins
    ):
        return getattr(snapshot.values, field) or ()
    return ()


async def label_ids(session: AsyncSession, names: set[str]) -> dict[str, int]:
    ids: dict[str, int] = {}
    # Different owners can acquire the same spelling concurrently. Never rename a shared row.
    upsert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    for chunk in batched(sorted(names), 500):
        await session.execute(
            upsert(IssueLabelName)
            .values([{"name": name} for name in chunk])
            .on_conflict_do_nothing(index_elements=[IssueLabelName.name])
        )
        for name, key in await session.execute(
            select(IssueLabelName.name, IssueLabelName.id).where(IssueLabelName.name.in_(chunk))
        ):
            ids[name] = key
    return ids


async def write_labels(
    session: AsyncSession, changes: dict[tuple[int, str], tuple[str, ...]], *, series: bool
) -> None:
    if not changes:
        return
    ids = await label_ids(session, {s for values in changes.values() for s in values})
    model, owner = (
        (SeriesLabel, SeriesLabel.series_id) if series else (IssueLabel, IssueLabel.issue_id)
    )
    for keys in batched(changes, 400):
        await session.execute(delete(model).where(tuple_(owner, model.kind).in_(keys)))
    rows = (
        {owner.key: identifier, "kind": kind, "position": pos, "label_id": ids[name]}
        for (identifier, kind), values in changes.items()
        for pos, name in enumerate(values)
    )
    for chunk_rows in batched(rows, 500):
        await session.execute(insert(model), list(chunk_rows))


async def read_labels(
    session: AsyncSession, owner_ids: list[int], *, series: bool
) -> dict[tuple[int, str], list[str]]:
    results: dict[tuple[int, str], list[str]] = {}
    model, owner = (
        (SeriesLabel, SeriesLabel.series_id) if series else (IssueLabel, IssueLabel.issue_id)
    )
    for chunk in batched(owner_ids, 500):
        for identifier, kind, name in await session.execute(
            select(owner, model.kind, IssueLabelName.name)
            .join(IssueLabelName, IssueLabelName.id == model.label_id)
            .where(owner.in_(chunk))
            .order_by(owner, model.kind, model.position)
        ):
            results.setdefault((identifier, kind), []).append(name)
    return results


async def write_title_entries(
    session: AsyncSession, changes: dict[tuple[int, str], tuple[str, ...]]
) -> None:
    # Replacing one list must not change the other, even when titles coincide.
    for keys in batched(changes, 400):
        await session.execute(
            delete(IssueTitleEntry).where(
                tuple_(IssueTitleEntry.issue_id, IssueTitleEntry.kind).in_(keys)
            )
        )
    rows = (
        dict(issue_id=issue, kind=kind, position=i, title=title)
        for (issue, kind), values in changes.items()
        for i, title in enumerate(values)
    )
    for chunk in batched(rows, 500):
        await session.execute(insert(IssueTitleEntry), list(chunk))


async def read_title_entries(
    session: AsyncSession, issue_ids: list[int]
) -> dict[tuple[int, str], list[str]]:
    results: dict[tuple[int, str], list[str]] = {}
    row = IssueTitleEntry
    for chunk in batched(issue_ids, 500):
        query = (
            select(row.issue_id, row.kind, row.position, row.title)
            .where(row.issue_id.in_(chunk))
            .order_by(row.issue_id, row.kind, row.position)
        )
        for issue, kind, position, title in await session.execute(query):
            entries = results.setdefault((issue, kind), [])
            if position != len(entries):
                raise ValueError(
                    "Story titles or reprints changed. Review the issue before saving."
                )
            entries.append(title)
    return results
