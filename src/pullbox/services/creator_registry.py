"""Index verified provider evidence without modifying descriptive or archive credits."""

from __future__ import annotations

import hashlib
from dataclasses import asdict
from itertools import batched
from typing import TYPE_CHECKING

from sqlalchemy import delete, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from pullbox.core.content_classification import locg_kind
from pullbox.core.issue_barcodes import exact_cover_code as exact_cover_code
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Creator, IssueVariantCredit
from pullbox.models import CreatorCredit as Credit
from pullbox.models import CreatorProfile as Person
from pullbox.providers.metadata.gcd_local_credits import page_assignment
from pullbox.schemas.creator import CreatorEvidence, billing
from pullbox.schemas.metadata_credits import previous_roles
from pullbox.services import registry_owner

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.metadata_sources import IndexedContent


# Existing library credits with a Comic Vine ID are not a fresh API observation.
LEGACY_CV = "comicvine_legacy"


def locg_stories(entries: tuple[IndexedContent, ...]) -> tuple[CreatorEvidence, ...]:
    result: list[CreatorEvidence] = []
    for entry in entries:
        kind = locg_kind(entry.content_type)
        for c in entry.credits:
            if c.credit_scope == "story" and c.linked_person_id:
                result.extend(
                    billing(
                        c.linked_person_id,
                        c.literal_text,
                        c.role,
                        # Keep unclassified credits on their entry, never in the main credits.
                        scope="supplement" if kind == "unclassified" else kind,
                        content=entry.external_id,
                        url=c.person_url,
                        image=c.portrait_url,
                    )
                )
    return tuple(result)


def credit_key(item: CreatorEvidence) -> str:
    # Stable across reordering; distinguish multiple jobs by one person on the same page.
    identity = (
        item.content_external_id,
        item.scope,
        item.person_id,
        item.credit_id,
        item.role_id,
        item.role,
    )
    return hashlib.sha256(repr(identity).encode()).hexdigest()


def keyed(entries: tuple[CreatorEvidence, ...]) -> dict[str, CreatorEvidence]:
    return {credit_key(c): c for c in entries}


async def ensure_profiles(
    db: AsyncSession, namespace: str, items: dict[str, CreatorEvidence]
) -> dict[str, int]:
    profiles = {}
    for batch in batched(sorted(items), 80):
        legacy = {}
        if namespace == "comicvine":
            ids = [int(key) for key in batch if int(key) <= 2147483647]
            legacy = {
                str(key): cid
                for key, cid in await db.execute(
                    select(Creator.comicvine_id, Creator.id).where(Creator.comicvine_id.in_(ids))
                )
            }
        values = [
            dict(
                namespace=namespace,
                external_id=key,
                name=items[key].name,
                creator_id=legacy.get(key),
                resource_url=items[key].resource_url,
                image_url=items[key].image_url,
            )
            for key in batch
        ]
        statement = (
            sqlite_insert(Person) if db.get_bind().dialect.name == "sqlite" else pg_insert(Person)
        )
        await db.execute(
            statement.values(values).on_conflict_do_nothing(
                index_elements=[Person.namespace, Person.external_id]
            )
        )
        for person in await db.scalars(
            select(Person)
            .where(Person.namespace == namespace, Person.external_id.in_(batch))
            .order_by(Person.id)
            .with_for_update()
        ):
            profiles[person.external_id] = person.id
            if not person.creator_id and person.external_id in legacy:
                person.creator_id = legacy[person.external_id]
            if not person.resource_url and items[person.external_id].resource_url:
                person.resource_url = items[person.external_id].resource_url
            if not person.image_url and items[person.external_id].image_url:
                person.image_url = items[person.external_id].image_url
    return profiles


async def _exact_page_splits(
    db: AsyncSession, missing: dict[str, Credit], incoming: dict[str, CreatorEvidence]
) -> bool:
    """Only supersede the complete, reproducible output of the old GCD parser."""
    expected: dict[str, CreatorEvidence] = {}
    for item in incoming.values():
        note = item.page_assignment
        if not (
            note and page_assignment(note) and item.credit_id and item.name_id and item.role_id
        ):
            continue
        parts = billing(item.person_id, item.credited_as, note, scope=item.scope)
        old = keyed(
            tuple(
                item.model_copy(update={"role": part.role, "raw_role": part.raw_role})
                for part in parts
            )
        )
        if old.keys() & missing.keys():
            expected.update(old)
    if expected.keys() != missing.keys():
        return False

    people: dict[int, str] = {}
    for batch in batched(sorted({row.profile_id for row in missing.values()}), 400):
        people.update(
            (
                await db.execute(
                    select(Person.id, Person.external_id)
                    .where(Person.namespace == "gcd", Person.id.in_(batch))
                    .with_for_update()
                )
            )
            .tuples()
            .all()
        )
    for key, row in missing.items():
        item = expected[key]
        if not (
            people.get(row.profile_id) == item.person_id
            and row.name_id == item.name_id
            and row.credited_as == item.credited_as
            and row.raw_role == item.raw_role
            and row.role == item.role
            and row.role_id == item.role_id
            and row.credit_id == item.credit_id
            and row.scope == item.scope
            and row.content_external_id == item.content_external_id
        ):
            return False
    return True


async def index_credits(
    db: AsyncSession,
    issue_id: int,
    source: str,
    external_id: str,
    series_external_id: str,
    entries: tuple[CreatorEvidence, ...],
    *,
    cover_upc: str | None = None,
    missing_content_only: bool = False,
) -> None:
    """Caller owns transaction and source revision recheck. Never replace a shortened list."""
    if not entries:
        return
    if source == LEGACY_CV:
        namespace = "comicvine"
    else:
        namespace = "locg" if source == "locg" else MetadataSource(source).identity_namespace.value
    owner = await registry_owner.resolve(db, issue_id, namespace, external_id, series_external_id)
    if owner is None:
        return
    binding = asdict(owner)
    by_key = keyed(entries)
    # LOCG supplies story and issue billing independently. Never compare one
    # against the other, or let a truncated scope replace its saved evidence.
    for content in (True, False):
        if missing_content_only and not content:
            continue
        group = {k: c for k, c in by_key.items() if (c.content_external_id is not None) == content}
        if not group:
            continue
        existing = {
            row.credit_key: row
            for row in await db.scalars(
                select(Credit)
                .where(
                    Credit.identity_id == owner.identity_id,
                    Credit.source == source,
                    Credit.content_external_id.is_not(None)
                    if content
                    else Credit.content_external_id.is_(None),
                )
                .with_for_update()
            )
        }
        if any(getattr(row, k) != v for row in existing.values() for k, v in binding.items()):
            continue
        missing = {k: row for k, row in existing.items() if k not in group}
        start = 0
        if missing_content_only:
            # A recovered occurrence can supply new billing, not change the scope,
            # name, position or cover association of any previously indexed credit.
            if missing:
                continue
            known = {row.content_external_id for row in existing.values()}
            group = {k: c for k, c in group.items() if c.content_external_id not in known}
            if not group:
                continue
            start = max((row.position for row in existing.values()), default=-1) + 1
        if missing:
            # Reproduce the entire historic key, changing just the spelling.
            # Don't rekey rows until the whole response passes the truncation check.
            for key, item in group.items():
                if key in existing:
                    continue
                for old in previous_roles(item.role):
                    legacy = credit_key(item.model_copy(update={"role": old}))
                    if legacy in missing and missing[legacy].role == old:
                        existing[key] = missing.pop(legacy)
                        break
        if missing:
            if source != "gcd_local" or not await _exact_page_splits(db, missing, group):
                continue
            for row in missing.values():
                await db.delete(row)
        people = await ensure_profiles(db, namespace, {c.person_id: c for c in group.values()})
        added = []
        for position, (key, c) in enumerate(group.items(), start):
            values = c.model_dump(
                exclude={"name", "person_id", "resource_url", "image_url", "page_assignment"}
            )
            # A shared series barcode without the printing/variant add-on is not evidence.
            edition = exact_cover_code(cover_upc) if c.scope == "cover" else None
            if key in existing:
                row = existing[key]
                if row.credit_key != key:
                    row.credit_key = key
                    row.role = c.role
                row.cover_upc = edition
                row.position = position
                row.credited_as = c.credited_as
                row.raw_role = c.raw_role
                if c.name_id:
                    row.name_id = c.name_id
                continue
            added.append(
                dict(
                    **binding,
                    source=source,
                    credit_key=key,
                    position=position,
                    profile_id=people[c.person_id],
                    cover_upc=edition,
                    **values,
                )
            )
        for chunk in batched(added, 50):
            await db.execute(insert(Credit).execution_options(render_nulls=True), list(chunk))


async def retire_profiles(db: AsyncSession, candidates: set[int]) -> list[tuple[str, str]]:
    retired: list[tuple[str, str]] = []
    for batch in batched(sorted(candidates), 400):
        await db.execute(
            select(Person.id).where(Person.id.in_(batch)).order_by(Person.id).with_for_update()
        )
        removed = await db.execute(
            delete(Person)
            .where(
                Person.id.in_(batch),
                ~select(Credit.id).where(Credit.profile_id == Person.id).exists(),
                ~select(IssueVariantCredit.id)
                .where(IssueVariantCredit.profile_id == Person.id)
                .exists(),
            )
            .returning(Person.namespace, Person.external_id)
        )
        retired.extend((namespace, key) for namespace, key in removed)
    return retired
