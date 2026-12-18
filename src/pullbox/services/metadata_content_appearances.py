"""Accept complete lists for one revalidated issue, independently per story and kind."""

from collections import defaultdict
from itertools import batched

from sqlalchemy import delete, insert, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import ContentAppearance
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
    session: AsyncSession, entries: dict[int, IndexedContent]
) -> None:
    wanted: dict[tuple[int, str], list[IndexedAppearance]] = defaultdict(list)
    for content_id, entry in entries.items():
        for item in entry.appearances:
            wanted[content_id, item.kind].append(item)
    if not wanted:
        return
    existing: dict[tuple[int, str], list[ContentAppearance]] = defaultdict(list)
    for record in await session.scalars(
        select(ContentAppearance)
        .where(ContentAppearance.content_id.in_(entries.keys()))
        .order_by(ContentAppearance.content_id, ContentAppearance.kind, ContentAppearance.position)
    ):
        existing[record.content_id, record.kind].append(record)
    changes = []
    rows: list[dict[str, object]] = []
    for key, appearances in wanted.items():
        prior = existing[key]
        if not _complete(prior, appearances):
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
    for keys in batched(changes, 400):
        await session.execute(
            delete(ContentAppearance).where(
                tuple_(ContentAppearance.content_id, ContentAppearance.kind).in_(keys)
            )
        )
    for batch in batched(rows, 500):
        await session.execute(
            insert(ContentAppearance).execution_options(render_nulls=True), list(batch)
        )
