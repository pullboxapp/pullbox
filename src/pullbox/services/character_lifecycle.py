"""Retire only profiles whose last credit was removed in this transaction."""

import asyncio
import hashlib
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from itertools import batched
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import Select, delete, event, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.models import (
    CharacterOccurrence,
    CreatorCredit,
    Issue,
    IssueCoverListing,
    IssueVariantCredit,
    IssueVariantSource,
    LibraryCharacter,
)
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.services import character_checks, cover_files, cover_resolver
from pullbox.services.creator_registry import retire_profiles

logger = structlog.get_logger(__name__)
_PENDING = "pullbox_retired_portraits"


def portrait_stem(source: str, external_id: str, universe_id: str) -> str:
    return hashlib.sha256(repr((source, external_id, universe_id)).encode()).hexdigest()


def creator_stem(namespace: str, external_id: str) -> str:
    return portrait_stem(namespace, external_id, "")


def _snapshots(folder: Path, stems: list[str]) -> list[tuple[Path, str]]:
    files = []
    for directory in (folder, folder / "thumbnails"):
        if not cover_files.safe_dir(directory) or not directory.is_dir():
            continue
        for stem in stems:
            path = directory / f"{stem}.jpg"
            try:
                stamp = cover_files.fingerprint(path)
                if stamp not in ("protected", "missing"):
                    files.append((path, stamp))
            except OSError:
                logger.warning("character_portrait_unavailable")
    return files


async def retire_portraits(db: AsyncSession, identities: Iterable[tuple[str, str, str]]) -> None:
    stems = [portrait_stem(*key) for key in identities if key[0] in ("locg", "metron_api")]
    await _retire_files(db, "characters", stems)


async def retire_creator_portraits(db: AsyncSession, identities: Iterable[tuple[str, str]]) -> None:
    stems = [creator_stem(ns, key) for ns, key in identities if ns in ("locg", "metron")]
    await _retire_files(db, "creators", stems)


async def _retire_files(db: AsyncSession, directory: str, stems: list[str]) -> None:
    if not stems:
        return
    folder = await cover_resolver.resolve_covers_dir(db) / directory
    files = await asyncio.to_thread(_snapshots, folder, stems)
    if files:
        session = db.sync_session
        txn = session.get_nested_transaction() or session.get_transaction()
        assert txn is not None
        session.info.setdefault(_PENDING, {}).setdefault(txn, []).extend(files)


@event.listens_for(AsyncSession.sync_session_class, "after_rollback")
def _discard(session: Any) -> None:
    if pending := session.info.get(_PENDING):
        pending.pop(session.get_nested_transaction() or session.get_transaction(), None)


@event.listens_for(AsyncSession.sync_session_class, "after_commit")
def _finish(session: Any) -> None:
    if not (pending := session.info.get(_PENDING)):
        return
    # Releasing a savepoint is not a durable commit. Its parent can still roll back.
    if nested := session.get_nested_transaction():
        if files := pending.pop(nested, None):
            pending.setdefault(nested.parent, []).extend(files)
        return
    session.info.pop(_PENDING)
    for path, stamp in pending.get(session.get_transaction(), ()):
        try:
            if cover_files.safe_dir(path.parent) and cover_files.fingerprint(path) == stamp:
                path.unlink(missing_ok=True)
        except OSError:
            logger.warning("character_portrait_cleanup_failed")


async def retire_unused(db: AsyncSession, candidates: set[int]) -> None:
    person = LibraryCharacter
    credited = (
        select(CharacterOccurrence.id).where(CharacterOccurrence.character_id == person.id).exists()
    )
    for group in batched(sorted(candidates), 400):
        # Serialize competing final unlinks before checking for references again.
        await db.execute(
            select(person.id).where(person.id.in_(group)).order_by(person.id).with_for_update()
        )
        removed = await db.execute(
            delete(person)
            .where(person.id.in_(group), ~credited)
            .returning(person.source, person.external_id, person.universe_id)
        )
        await retire_portraits(db, removed.tuples())


def series_links(series_ids: list[int]) -> Select[int]:
    return (
        select(Link.id)
        .join(Issue, Issue.id == Link.issue_id)
        .where(Issue.series_id.in_(series_ids))
    )


@asynccontextmanager
async def removing_links(db: AsyncSession, links: Select[int]) -> AsyncIterator[None]:
    creators = set(
        await db.scalars(
            select(CreatorCredit.profile_id).where(CreatorCredit.identity_id.in_(links)).distinct()
        )
    )
    creators.update(
        await db.scalars(
            select(IssueVariantCredit.profile_id)
            .join(IssueVariantSource)
            .outerjoin(IssueCoverListing)
            .where(
                IssueVariantSource.identity_id.in_(links) | IssueCoverListing.identity_id.in_(links)
            )
            .distinct()
        )
    )
    candidates = set(
        await db.scalars(
            select(CharacterOccurrence.character_id)
            .where(CharacterOccurrence.identity_id.in_(links))
            .distinct()
        )
    )
    await character_checks.forget(
        db, await db.scalars(links.where(Link.identity_namespace == "gcd"))
    )
    yield
    await db.flush()
    await retire_unused(db, candidates)
    retired = await retire_profiles(db, creators)
    await retire_creator_portraits(db, retired)
