"""Batch descriptive credits inside the caller's locked metadata transaction."""

from collections.abc import Mapping, Sequence

from sqlalchemy import delete, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models.creator import Creator, IssueCreator, IssueCreatorDecision
from pullbox.schemas.metadata_credits import MAX_CREDITS, MetadataCredit, parse_credits

_BATCH = 200


class AmbiguousCreatorError(ValueError):
    """The editor's descriptive credit cannot identify an individual creator."""


def _credit_links(
    rows: Sequence[tuple[int, int, str, str]],
    changed: Mapping[int, tuple[MetadataCredit, ...]],
) -> dict[tuple[int, str], list[tuple[int, str]]]:
    links: dict[tuple[int, str], list[tuple[int, str]]] = {}
    for issue_id, creator_id, name, role in rows:
        if issue_id in changed:
            links.setdefault((issue_id, name.strip()), []).append((creator_id, role))
    # A single displayed credit can represent several distinct people. Only
    # the original links tell us which roles belong to each of them.
    sizes = {issue_id: len(credits) for issue_id, credits in changed.items()}
    for (issue_id, name), people in links.items():
        if len(people) < 2:
            continue
        original = parse_credits([MetadataCredit(name=name, role=role) for _, role in people])
        if original[0] not in changed[issue_id]:
            raise AmbiguousCreatorError(
                f"Multiple creators have the same name ({name}). Keep their existing "
                "roles or undo the creator credit change before saving."
            )
        sizes[issue_id] += len(people) - 1
        if sizes[issue_id] > MAX_CREDITS:
            raise AmbiguousCreatorError(
                f"Keeping creators with the same name separate exceeds {MAX_CREDITS} credits."
            )
    return links


async def _rows(session: AsyncSession, issue_ids: Sequence[int]) -> list[tuple[int, int, str, str]]:
    rows = list(
        (
            await session.execute(
                select(IssueCreator.issue_id, Creator.id, Creator.name, IssueCreator.role)
                .join(Creator, Creator.id == IssueCreator.creator_id)
                .where(IssueCreator.issue_id.in_(issue_ids))
                .order_by(IssueCreator.issue_id, Creator.id)
                .limit(len(issue_ids) * MAX_CREDITS + 1)
            )
        )
        .tuples()
        .all()
    )
    if len(rows) > len(issue_ids) * MAX_CREDITS:
        raise ValueError("Stored creator credits exceed the bounded metadata limit.")
    return rows


def _group(rows: Sequence[tuple[int, int, str, str]]) -> dict[int, tuple[MetadataCredit, ...]]:
    grouped: dict[int, list[MetadataCredit]] = {}
    for issue_id, _, name, role in rows:
        grouped.setdefault(issue_id, []).append(MetadataCredit(name=name, role=role))
    return {issue_id: parse_credits(values) for issue_id, values in grouped.items()}


async def read_issue_credits(
    session: AsyncSession, issue_ids: Sequence[int]
) -> dict[int, tuple[MetadataCredit, ...]]:
    result = {}
    for offset in range(0, len(issue_ids), _BATCH):
        result.update(_group(await _rows(session, issue_ids[offset : offset + _BATCH])))
    return result


async def check_archive_credits(
    session: AsyncSession,
    issue_id: int,
    current: tuple[MetadataCredit, ...] | None,
    proposed: tuple[MetadataCredit, ...] | None,
) -> None:
    """Reject ambiguous changes before writing bytes, not just during finalization."""
    if current and proposed is not None and proposed != current:
        _credit_links(await _rows(session, [issue_id]), {issue_id: proposed})


async def replace_credit_links(
    session: AsyncSession,
    desired: Mapping[tuple[int, int], str],
    current: Mapping[tuple[int, int], str],
) -> None:
    # Deleting an unchanged junction row also deletes its issue-only decision.
    removed = [key for key, role in current.items() if desired.get(key) != role]
    for offset in range(0, len(removed), _BATCH):
        # SQLite can reuse a cascaded decision's ID in this same transaction.
        # Explicitly retire loaded decisions so the ORM won't return a stale one.
        if any(isinstance(row, IssueCreatorDecision) for row in session.identity_map.values()):
            await session.execute(
                delete(IssueCreatorDecision)
                .where(
                    tuple_(IssueCreatorDecision.issue_id, IssueCreatorDecision.creator_id).in_(
                        removed[offset : offset + _BATCH]
                    )
                )
                .execution_options(synchronize_session="fetch")
            )
        await session.execute(
            delete(IssueCreator).where(
                tuple_(IssueCreator.issue_id, IssueCreator.creator_id).in_(
                    removed[offset : offset + _BATCH]
                )
            )
        )
    session.add_all(
        IssueCreator(issue_id=iid, creator_id=cid, role=role)
        for (iid, cid), role in desired.items()
        if current.get((iid, cid)) != role
    )


async def write_issue_credits(
    session: AsyncSession, values: Mapping[int, tuple[MetadataCredit, ...] | None]
) -> None:
    """Persist assembled values, never assign foreign creator IDs by name.

    Existing issue links retain their creator IDs where possible. Generic
    descriptive names can be reused, but a name alone cannot adopt another
    issue's ComicVine-identified creator or rename a shared creator row.
    None means no evidence; an empty tuple is an intentional local clear.
    """
    if len(values) > _BATCH:
        raise ValueError("Write creator credits in batches of at most 200 issues.")
    incoming = {key: value for key, value in values.items() if value is not None}
    if not incoming:
        return
    rows = await _rows(session, list(incoming))
    current = _group(rows)
    changed = {key: value for key, value in incoming.items() if current.get(key, ()) != value}
    if not changed:
        return
    existing = _credit_links(rows, changed)
    names = sorted({credit.name for credits in changed.values() for credit in credits})
    generic: dict[str, int] = {}
    for offset in range(0, len(names), _BATCH):
        generic.update(
            (
                await session.execute(
                    select(Creator.name, func.min(Creator.id))
                    .where(
                        Creator.name.in_(names[offset : offset + _BATCH]),
                        Creator.comicvine_id.is_(None),
                    )
                    .group_by(Creator.name)
                )
            )
            .tuples()
            .all()
        )
    needed = {
        credit.name
        for issue_id, credits in changed.items()
        for credit in credits
        if credit.name not in generic and (issue_id, credit.name) not in existing
    }
    pending = {name: Creator(name=name) for name in sorted(needed)}
    session.add_all(pending.values())
    await session.flush()
    generic.update({name: creator.id for name, creator in pending.items()})
    previous = {(iid, cid): role for iid, cid, _, role in rows if iid in changed}
    desired = {}
    for issue_id, credits in changed.items():
        for credit in credits:
            people = existing.get((issue_id, credit.name))
            if not people:
                people = [(generic[credit.name], credit.role)]
            elif len(people) == 1:
                people = [(people[0][0], credit.role)]
            for creator_id, role in people:
                key = issue_id, creator_id
                raw = previous.get(key)
                if raw is not None and MetadataCredit(name=credit.name, role=raw).role == role:
                    role = raw
                desired[key] = role
    await replace_credit_links(session, desired, previous)
    await session.flush()
