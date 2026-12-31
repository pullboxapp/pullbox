"""Refresh ordered attribution only for the revalidated issue's own occurrences."""

from collections import defaultdict
from itertools import batched

from sqlalchemy import delete, insert, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import ContentCredit, ContentLabel, IssueLabelName
from pullbox.schemas.metadata_sources import ContentAttribution, IndexedContent
from pullbox.services.metadata_issue_labels import label_ids


def _credit_key(
    item: ContentCredit | ContentAttribution,
) -> tuple[str | None, str | None, str | None]:
    # Free-text evidence has no provider identity. Keep it under the role it came from.
    return (
        item.external_id,
        item.creator_external_id or item.linked_person_id,
        item.role_external_id if item.external_id else item.role,
    )


def _complete_credits(saved: list[ContentCredit], new: tuple[ContentAttribution, ...]) -> bool:
    incoming = {_credit_key(c): c for c in new}
    for prior in saved:
        match = incoming.get(_credit_key(prior))
        if match is None:
            return False
        if prior.linked_person_id and match.credit_scope != prior.credit_scope:
            return False
        if any(
            getattr(prior, key) is not None and getattr(match, key) is None
            for key in (
                "credited_as",
                "signed_as",
                "signature_external_id",
                "credit_name",
                "sourced_by",
            )
        ):
            return False
    return True


async def _save_credits(
    session: AsyncSession, entries: dict[int, IndexedContent], *, missing_only: bool
) -> None:
    wanted = {key: entry.credits for key, entry in entries.items() if entry.credits}
    if not wanted:
        return
    existing: dict[int, list[ContentCredit]] = defaultdict(list)
    for saved in await session.scalars(
        select(ContentCredit)
        .where(ContentCredit.content_id.in_(wanted.keys()))
        .order_by(ContentCredit.content_id, ContentCredit.position)
    ):
        existing[saved.content_id].append(saved)
    changed = []
    rows: list[dict[str, object]] = []
    for key, credits in wanted.items():
        prior = existing[key]
        if (missing_only and prior) or not _complete_credits(prior, credits):
            continue
        # Profile URLs travel in the cached billing, not on individual story credit rows.
        values = [item.model_dump(exclude={"person_url", "portrait_url"}) for item in credits]
        if len(values) == len(prior) and all(
            all(getattr(record, name) == value for name, value in data.items())
            for data, record in zip(values, prior, strict=True)
        ):
            continue
        changed.append(key)
        rows.extend(
            dict(content_id=key, position=position, **data) for position, data in enumerate(values)
        )
    if changed:
        await session.execute(delete(ContentCredit).where(ContentCredit.content_id.in_(changed)))
        for batch in batched(rows, 500):
            await session.execute(
                insert(ContentCredit).execution_options(render_nulls=True), list(batch)
            )


async def save_content_attribution(
    session: AsyncSession, entries: dict[int, IndexedContent], *, missing_only: bool = False
) -> None:
    await _save_credits(session, entries, missing_only=missing_only)
    wanted: dict[tuple[int, str], list[tuple[str | None, str]]] = {}
    for key, entry in entries.items():
        if entry.genres:
            wanted[key, "genres"] = [(None, name) for name in entry.genres]
        if entry.keywords:
            wanted[key, "keywords"] = [(k.external_id, k.name) for k in entry.keywords]
    if not wanted:
        return
    existing: dict[tuple[int, str], list[tuple[str | None, str]]] = defaultdict(list)
    for owner, kind, external, name in await session.execute(
        select(
            ContentLabel.content_id,
            ContentLabel.kind,
            ContentLabel.external_id,
            IssueLabelName.name,
        )
        .join(IssueLabelName, ContentLabel.label_id == IssueLabelName.id)
        .where(ContentLabel.content_id.in_(entries.keys()))
        .order_by(ContentLabel.content_id, ContentLabel.kind, ContentLabel.position)
    ):
        existing[owner, kind].append((external, name))
    changes = {}
    for key_kind, labels in wanted.items():
        prior = existing[key_kind]
        if (missing_only and prior) or prior == labels or len(prior) > len(labels):
            continue
        if not {i for i, _ in prior} <= {i for i, _ in labels}:
            continue
        changes[key_kind] = labels
    if not changes:
        return
    ids = await label_ids(session, {name for labels in changes.values() for _, name in labels})
    for keys in batched(changes, 400):
        await session.execute(
            delete(ContentLabel).where(tuple_(ContentLabel.content_id, ContentLabel.kind).in_(keys))
        )
    new_rows = (
        dict(content_id=content, kind=kind, position=pos, label_id=ids[name], external_id=external)
        for (content, kind), labels in changes.items()
        for pos, (external, name) in enumerate(labels)
    )
    for batch in batched(new_rows, 500):
        await session.execute(
            insert(ContentLabel).execution_options(render_nulls=True), list(batch)
        )
