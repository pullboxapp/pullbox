"""Accept complete lists for one revalidated issue, independently per story and kind."""

from collections import defaultdict
from itertools import batched

from sqlalchemy import delete, insert, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import CharacterOccurrence, CharacterTeam, ContentAppearance
from pullbox.schemas.metadata_sources import MAX_CONTENT_VALUES, IndexedAppearance, IndexedContent


def _complete(saved: list[ContentAppearance], wanted: list[IndexedAppearance]) -> bool:
    incoming = {item.external_id: item for item in wanted}
    if len(incoming) != len(wanted) or len(wanted) > MAX_CONTENT_VALUES:
        return False
    for prior in saved:
        item = incoming.get(prior.external_id)
        if item is None or item.resource_external_id != prior.resource_external_id:
            return False
        for key in ("name_external_id", "role_external_id", "universe_external_id"):
            if getattr(prior, key) is not None and getattr(item, key) != getattr(prior, key):
                return False
        if any(
            getattr(prior, key) is not None and getattr(item, key) is None
            for key in (
                "designation",
                "disambiguation",
                "notes",
                "role",
                "image_url",
                "resource_url",
                "alternate_name",
                "is_flashback",
                "is_origin",
                "is_death",
            )
        ):
            return False
    return True


async def save_content_appearances(
    session: AsyncSession, entries: dict[int, IndexedContent], *, missing_only: bool = False
) -> set[int]:
    """Return prior profile IDs for a last-reference check after reindexing."""
    wanted: dict[tuple[int, str], list[IndexedAppearance]] = defaultdict(list)
    for content_id, entry in entries.items():
        for item in entry.appearances:
            wanted[content_id, item.kind].append(item)
    if not wanted:
        return set()
    existing: dict[tuple[int, str], list[ContentAppearance]] = defaultdict(list)
    for record in await session.scalars(
        select(ContentAppearance)
        .where(ContentAppearance.content_id.in_(entries.keys()))
        .order_by(ContentAppearance.content_id, ContentAppearance.kind, ContentAppearance.position)
    ):
        existing[record.content_id, record.kind].append(record)
    # Replacing a roster deletes its attached team rows by cascade. Do not let
    # a partial snapshot silently remove a previously recorded affiliation.
    teams: dict[int, set[tuple[str, str | None]]] = defaultdict(set)
    if any(kind == "characters" for _, kind in existing):
        for link in await session.scalars(
            select(CharacterTeam)
            .join(ContentAppearance)
            .where(ContentAppearance.content_id.in_(entries.keys()))
        ):
            teams[link.appearance_id].add((link.external_id, link.universe_id))
    changes = []
    rows: list[dict[str, object]] = []
    for key, appearances in wanted.items():
        prior = existing[key]
        if (missing_only and prior) or not _complete(prior, appearances):
            continue
        if teams and key[1] == "characters":
            current = {a.external_id: a for a in appearances}
            if any(
                not teams[old.id]
                <= {(team.external_id, team.universe_id) for team in current[old.external_id].teams}
                for old in prior
            ):
                continue
        values = [a.model_dump() for a in appearances]
        if len(values) == len(prior) and all(
            all(getattr(record, name) == value for name, value in fields.items())
            for record, fields in zip(prior, values, strict=True)
        ):
            continue
        changes.append(key)
        rows.extend(
            dict(content_id=key[0], position=position, **fields)
            for position, fields in enumerate(values)
        )
    previous: set[int] = set()
    for keys in batched(changes, 400):
        replaced = [cid for cid, kind in keys if kind == "characters" and existing[cid, kind]]
        if replaced:
            previous.update(
                await session.scalars(
                    select(CharacterOccurrence.character_id)
                    .join(ContentAppearance)
                    .where(ContentAppearance.content_id.in_(replaced))
                    .distinct()
                )
            )
        await session.execute(
            delete(ContentAppearance).where(
                tuple_(ContentAppearance.content_id, ContentAppearance.kind).in_(keys)
            )
        )
    for batch in batched(rows, 500):
        await session.execute(
            insert(ContentAppearance).execution_options(render_nulls=True), list(batch)
        )
    return previous
