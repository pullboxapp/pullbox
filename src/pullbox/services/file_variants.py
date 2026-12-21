"""Identify the cover on a single registered digital file, independent of acquisition."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from sqlalchemy import select

from pullbox.models import Issue, IssueVariant, IssueVariantSource, LibraryFile, LibraryFileVariant
from pullbox.models.issue import IssueStatus
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
from pullbox.services.variant_catalog import catalog

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


class CoverChangedError(Exception):
    """The displayed file, decision or provider evidence is no longer current."""


@dataclass(frozen=True)
class Option:
    id: int
    name: str
    providers: str


@dataclass(frozen=True)
class Review:
    revision: str
    options: list[Option]
    choice: str
    status: Literal["manual", "unidentified", "review"]
    name: str | None
    variant_id: int | None


@dataclass(frozen=True)
class _State:
    view: Review
    placement: str
    evidence: dict[int, str]
    decision: LibraryFileVariant | None


def _digest(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _placement(file: LibraryFile) -> str:
    # Replacement can reuse the database ID. Verified XML edits, on the other
    # hand, update the archive hash without changing its original placement.
    signature = file.source_signature or (
        file.file_hash,
        file.file_size,
        str(file.file_modified_at),
    )
    return _digest((file.id, file.issue_id, str(file.created_at), signature))


async def _state(db: AsyncSession, iid: int, fid: int, *, lock: bool = False) -> _State | None:
    # The current reader and replacement flow both use one file. Never
    # silently use the first file if the library already contains two.
    file_query = (
        select(LibraryFile)
        .join(Issue, Issue.id == LibraryFile.issue_id)
        .where(Issue.id == iid, Issue.status == IssueStatus.OWNED)
        .limit(2)
        .execution_options(populate_existing=True)
    )
    if lock:
        await db.scalar(select(Issue.id).where(Issue.id == iid).with_for_update())
        file_query = file_query.with_for_update()
    files = (await db.scalars(file_query)).all()
    if len(files) != 1 or files[0].id != fid:
        return None
    file = files[0]
    decision = await db.scalar(
        select(LibraryFileVariant)
        .where(LibraryFileVariant.library_file_id == fid)
        .execution_options(populate_existing=True)
    )
    placement = _placement(file)
    active = decision if decision and decision.placement == placement else None
    members: dict[int, set[int]] = defaultdict(set)
    variants: dict[int, IssueVariant] = {}
    for variant, lid in await db.execute(
        select(IssueVariant, IssueVariantSource.listing_id)
        .outerjoin(IssueVariantSource, IssueVariantSource.variant_id == IssueVariant.id)
        .where(IssueVariant.issue_id == iid)
        .execution_options(populate_existing=True)
    ):
        variants[variant.id] = variant
        if lid is not None:
            members[variant.id].add(lid)
    if not members and not active:
        return None

    # Only accept complete, current groups. A reused registry ID after a
    # provider split is not evidence that the user chose either new cover.
    groups = (await catalog(db, None, issue_ids=[iid])).get(iid, [])
    live = {frozenset(r.id for r in g.rows): g for g in groups}
    options: list[Option] = []
    evidence: dict[int, str] = {}
    listings: dict[int, str] = {}
    for vid, variant in variants.items():
        if variant.variant_key == "primary":
            if not groups:
                continue
            providers = ""
            keys: list[str] = []
        else:
            group = live.get(frozenset(members[vid]))
            if not group:
                continue
            keys = sorted({row.key for row in group.rows})
            providers = ", ".join(
                "Metron" if name == "metron" else name.upper()
                for name in sorted({row.provider for row in group.rows})
            )
        options.append(Option(vid, variant.name, providers))
        # Membership guards stale forms. The stable registry identity, not the
        # changing list of corroborating providers, binds a saved selection.
        listings[vid] = _digest((variant.variant_key, keys))
        evidence[vid] = _digest(variant.variant_key)
    options.sort(key=lambda o: (variants[o.id].variant_key != "primary", o.name.casefold(), o.id))
    if not options and not active:
        return None

    revision = _digest(
        (
            placement,
            listings,
            [(o.id, o.name, o.providers) for o in options],
            decision.revision if decision else None,
        )
    )
    identified = None
    choice, name = "unidentified", None
    status: Literal["manual", "unidentified", "review"] = "unidentified"
    if active and active.evidence:
        if active.variant_id is not None and active.evidence in (
            evidence.get(active.variant_id),
            listings.get(active.variant_id),
        ):
            identified = active.variant_id
            choice, name = str(active.variant_id), variants[active.variant_id].name
            status = "manual"
        else:
            status = "review"
    return _State(
        Review(revision, options, choice, status, name, identified),
        placement,
        evidence,
        decision,
    )


async def review(db: AsyncSession, iid: int, fid: int) -> Review | None:
    state = await _state(db, iid, fid)
    return state.view if state else None


async def choose(db: AsyncSession, iid: int, fid: int, revision: str, choice: str) -> Review | None:
    await lock_file_mutation_admission(db)
    state = await _state(db, iid, fid, lock=True)
    if not state or state.view.revision != revision:
        raise CoverChangedError
    decision = state.decision
    if choice == "unidentified":
        if decision:
            await db.delete(decision)
    else:
        vid = next((key for key in state.evidence if str(key) == choice), None)
        if vid is None:
            raise CoverChangedError
        if not decision:
            decision = LibraryFileVariant(library_file_id=fid)
            db.add(decision)
        decision.placement = state.placement
        decision.revision = uuid4().hex
        decision.variant_id = vid
        decision.evidence = state.evidence[vid]
    await db.flush()
    result = await review(db, iid, fid)
    # Removing the last decision after a provider unlink leaves no cover UI.
    if not result and (choice != "unidentified" or state.view.options):
        raise CoverChangedError
    return result
