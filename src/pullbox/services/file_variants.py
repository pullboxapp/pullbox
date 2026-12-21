"""Identify the cover on a single registered digital file, independent of acquisition."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from sqlalchemy import select

from pullbox.core.issue_barcodes import exact_cover_code
from pullbox.models import Issue, IssueVariant, IssueVariantSource, LibraryFile, LibraryFileVariant
from pullbox.models.issue import IssueStatus
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
from pullbox.services.variant_catalog import catalog
from pullbox.services.variant_confidence import Confidence, identifier_confidence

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
    status: Literal["manual", "automatic", "unidentified", "review"]
    name: str | None
    automatic: str | None
    variant_id: int | None


@dataclass(frozen=True)
class _State:
    view: Review
    placement: str
    evidence: dict[int, str]
    decision: LibraryFileVariant | None


def _digest(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _original_upc(file: LibraryFile) -> str | None:
    # A renamed destination or XML written from issue metadata can echo Cover A.
    # Only the original basename is independent of the library's edition values.
    source = (file.naming_snapshot or {}).get("source_path")
    if not isinstance(source, str):
        return None
    name = source.replace("\\", "/").rsplit("/", 1)[-1]
    codes = set(re.findall(r"(?<![a-zA-Z0-9])[0-9]{12}[ +\-]?[0-9]{5}(?![a-zA-Z0-9])", name))
    return exact_cover_code(codes.pop()) if len(codes) == 1 else None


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
        evidence[vid] = _digest((variant.variant_key, keys))
    options.sort(key=lambda o: (variants[o.id].variant_key != "primary", o.name.casefold(), o.id))
    if not options and not active:
        return None

    automatic_id = None
    upc = _original_upc(file)
    if upc and len(live) == len(members) and len(options) == len(live) + 1:
        codes = await identifier_confidence(db, iid)
        matches = [
            vid
            for vid, records in codes.items()
            for record in records
            if record.scheme == "upc"
            and record.confidence == Confidence.CORROBORATED
            and record.normalized + (record.supplement or "") == upc
        ]
        if len(matches) == 1 and matches[0] in evidence:
            automatic_id = matches[0]

    automatic = variants[automatic_id].name if automatic_id is not None else None
    revision = _digest(
        (
            placement,
            evidence,
            [(o.id, o.name) for o in options],
            upc,
            automatic_id,
            decision.revision if decision else None,
        )
    )
    identified = automatic_id
    choice, name = "automatic", automatic
    status: Literal["manual", "automatic", "unidentified", "review"] = (
        "automatic" if automatic else "unidentified"
    )
    if active:
        identified = None
        choice, name = "unidentified", None
        if active.evidence is None:
            status = "unidentified"
        elif active.variant_id is not None and evidence.get(active.variant_id) == active.evidence:
            identified = active.variant_id
            choice, name = str(active.variant_id), variants[active.variant_id].name
            status = "manual"
        else:
            status = "review"
    return _State(
        Review(revision, options, choice, status, name, automatic, identified),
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
    if choice == "automatic":
        if decision:
            await db.delete(decision)
    else:
        vid = next((key for key in state.evidence if str(key) == choice), None)
        if vid is None and choice != "unidentified":
            raise CoverChangedError
        if not decision:
            decision = LibraryFileVariant(library_file_id=fid)
            db.add(decision)
        decision.placement = state.placement
        decision.revision = uuid4().hex
        decision.variant_id = vid
        decision.evidence = state.evidence[vid] if vid is not None else None
    await db.flush()
    result = await review(db, iid, fid)
    # Removing the last decision after a provider unlink leaves no cover UI.
    if not result and (choice != "automatic" or state.view.options):
        raise CoverChangedError
    return result
