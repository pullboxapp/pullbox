"""Identify the cover on a single registered digital file, independent of acquisition."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from sqlalchemy import delete, func, select, update

from pullbox.core.exceptions import ConfigurationError
from pullbox.core.library_file_ownership import resolve_referenced_library_root
from pullbox.models import Issue, IssueVariant, IssueVariantSource, LibraryFile, LibraryFileVariant
from pullbox.models.issue import IssueStatus
from pullbox.models.issue_variant import IssueCoverRecovery
from pullbox.models.library import LibraryFileStorageMode
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
from pullbox.services.variant_catalog import catalog

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.variant_catalog import Group


class CoverChangedError(Exception):
    """The displayed file, decision or provider evidence is no longer current."""


@dataclass(frozen=True)
class Option:
    id: int
    name: str
    providers: str
    printing: int | None
    is_reprint: bool


@dataclass(frozen=True)
class Review:
    revision: str
    options: list[Option]
    choice: str
    status: Literal["manual", "unidentified", "review"]
    name: str | None
    variant_id: int | None
    printing: int | None
    is_reprint: bool | None


@dataclass(frozen=True)
class _State:
    view: Review
    placement: str
    evidence: dict[int, str]
    decision: LibraryFileVariant | None


def _digest(data: object) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def placement(file: LibraryFile) -> str:
    # Replacement can reuse the database ID. Verified XML edits, on the other
    # hand, update the archive hash without changing its original placement.
    signature = file.source_signature or (
        file.file_hash,
        file.file_size,
        str(file.file_modified_at),
    )
    owner = file.issue_id if file.copy_issue_id is None else ("copy", file.copy_issue_id)
    return _digest((file.id, owner, str(file.created_at), signature))


async def follow_verified_conversion(db: AsyncSession, file: LibraryFile, previous: str) -> None:
    """Only carry an active choice across a verified rewrite of this same file."""
    if file.source_signature or file.issue_id is None:
        return
    await follow_verified_placement(db, file, previous)


async def follow_verified_placement(db: AsyncSession, file: LibraryFile, previous: str) -> None:
    """Move only the decision still bound to the proven prior placement."""
    current = placement(file)
    if current == previous:
        return
    # Keep the file update pending for the caller's registration transaction.
    with db.no_autoflush:
        await db.execute(
            update(LibraryFileVariant)
            .where(
                LibraryFileVariant.library_file_id == file.id,
                LibraryFileVariant.placement == previous,
            )
            .values(placement=current, revision=uuid4().hex)
        )


async def _states(
    db: AsyncSession,
    iid: int,
    *,
    lock_fid: int | None = None,
    refresh_files: bool = True,
    restore_variant_id: int | None = None,
) -> dict[int, _State]:
    # Additional copies never disambiguate conflicting primary registrations.
    file_query = (
        select(LibraryFile)
        .join(Issue, (Issue.id == LibraryFile.issue_id) | (Issue.id == LibraryFile.copy_issue_id))
        .where(Issue.id == iid, Issue.status == IssueStatus.OWNED)
        .execution_options(populate_existing=refresh_files)
    )
    if lock_fid is not None:
        await db.scalar(select(Issue.id).where(Issue.id == iid).with_for_update())
        file_query = file_query.with_for_update()
    files = (await db.scalars(file_query)).all()
    if sum(f.issue_id == iid for f in files) != 1:
        return {}
    for file in files:
        if file.id != lock_fid or file.copy_issue_id is None:
            continue
        try:
            _, path, signature = await resolve_referenced_library_root(
                db, Path(file.file_path), file.library_root_id
            )
            if (
                signature != file.source_signature
                or (await asyncio.to_thread(path.stat)).st_nlink != 1
            ):
                raise CoverChangedError
        except (ConfigurationError, OSError, ValueError) as exc:
            raise CoverChangedError from exc
    decisions = {
        decision.library_file_id: decision
        for decision in await db.scalars(
            select(LibraryFileVariant)
            .where(LibraryFileVariant.library_file_id.in_([f.id for f in files]))
            .execution_options(populate_existing=True)
        )
    }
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
    if not members and not decisions and restore_variant_id is None:
        return {}

    groups = (await catalog(db, None, issue_ids=[iid])).get(iid, [])
    return catalog_states(
        files, decisions, variants, members, groups, restore_variant_id=restore_variant_id
    )[1]


def catalog_states(
    files: Sequence[LibraryFile],
    decisions: dict[int, LibraryFileVariant],
    variants: dict[int, IssueVariant],
    members: dict[int, set[int]],
    groups: list[Group],
    *,
    restore_variant_id: int | None = None,
) -> tuple[dict[int, Group], dict[int, _State]]:
    """Validate a single issue's registry and decisions against its current listings."""
    # Only accept complete, current groups. A reused registry ID after a
    # provider split is not evidence that the user chose either new cover.
    live = {frozenset(r.id for r in g.rows): g for g in groups}
    matched: dict[int, Group] = {}
    options: list[Option] = []
    evidence: dict[int, str] = {}
    listings: dict[int, str] = {}
    for vid, variant in variants.items():
        if variant.variant_key == "primary":
            # Cover A belongs to the issue, not to a particular alternate listing.
            if (
                not groups
                and restore_variant_id != vid
                and not any(
                    (d := decisions.get(f.id))
                    and d.variant_id == vid
                    and d.placement == placement(f)
                    for f in files
                )
            ):
                continue
            providers = ""
            keys: list[str] = []
        else:
            group = live.get(frozenset(members.get(vid, ())))
            if not group:
                continue
            matched[vid] = group
            keys = sorted({row.key for row in group.rows})
            providers = ", ".join(
                "Metron" if name == "metron" else name.upper()
                for name in sorted({row.provider for row in group.rows})
            )
        options.append(Option(vid, variant.name, providers, variant.printing, variant.is_reprint))
        # Membership guards stale forms. The stable registry identity, not the
        # changing list of corroborating providers, binds a saved selection.
        listings[vid] = _digest((variant.variant_key, keys))
        evidence[vid] = _digest(variant.variant_key)
    options.sort(key=lambda o: (variants[o.id].variant_key != "primary", o.name.casefold(), o.id))
    states = {}
    for file in files:
        state = _file_state(file, decisions.get(file.id), options, listings, evidence, variants)
        if state:
            states[file.id] = state
    return matched, states


def _file_state(
    file: LibraryFile,
    decision: LibraryFileVariant | None,
    options: list[Option],
    listings: dict[int, str],
    evidence: dict[int, str],
    variants: dict[int, IssueVariant],
) -> _State | None:
    binding = placement(file)
    active = decision if decision and decision.placement == binding else None
    if not options and not active:
        return None

    revision = _digest(
        (
            binding,
            listings,
            [(o.id, o.name, o.providers, o.printing, o.is_reprint) for o in options],
            decision.revision if decision else None,
        )
    )
    selected = None
    status: Literal["manual", "unidentified", "review"] = "unidentified"
    if active and active.evidence:
        if active.variant_id is not None and active.evidence in (
            evidence.get(active.variant_id),
            listings.get(active.variant_id),
        ):
            selected = variants[active.variant_id]
            status = "manual"
        else:
            status = "review"
    return _State(
        Review(
            revision=revision,
            options=options,
            choice=str(selected.id) if selected else "unidentified",
            status=status,
            name=selected.name if selected else None,
            variant_id=selected.id if selected else None,
            printing=selected.printing if selected else None,
            is_reprint=selected.is_reprint if selected else None,
        ),
        binding,
        evidence,
        decision,
    )


async def remember_cover_choices(db: AsyncSession, checksums: dict[int, str]) -> None:
    """Snapshot only active, catalog-backed choices for verified managed deletions."""
    for ids in batched(checksums, 400):
        pairs = await db.execute(
            select(LibraryFile.id, LibraryFile.issue_id)
            .join(LibraryFileVariant, LibraryFileVariant.library_file_id == LibraryFile.id)
            .where(
                LibraryFile.id.in_(ids),
                LibraryFile.issue_id.is_not(None),
                LibraryFileVariant.variant_id.is_not(None),
            )
        )
        for fid, iid in pairs:
            if iid is None:
                continue
            state = (await _states(db, iid)).get(fid)
            if not state or state.view.status != "manual" or state.view.variant_id is None:
                continue
            vid = state.view.variant_id
            db.add(
                IssueCoverRecovery(
                    issue_id=iid,
                    variant_id=vid,
                    file_hash=checksums[fid],
                    evidence=state.evidence[vid],
                )
            )


async def recover_cover_choice(
    db: AsyncSession, file: LibraryFile, *, verified_restore_digest: str | None = None
) -> None:
    """Consume the receipt on the next primary registration, even for different bytes."""
    if file.issue_id is None:
        return
    saved = (
        await db.execute(
            delete(IssueCoverRecovery)
            .where(IssueCoverRecovery.issue_id == file.issue_id)
            .returning(
                IssueCoverRecovery.file_hash,
                IssueCoverRecovery.variant_id,
                IssueCoverRecovery.evidence,
            )
        )
    ).one_or_none()
    if (
        not saved
        or file.storage_mode is not LibraryFileStorageMode.MANAGED
        # Restoring an older registration must not promote an observed checksum.
        or saved.file_hash != (file.file_hash or verified_restore_digest)
    ):
        return
    # The just-flushed placement is authoritative. Reloading it expires original XML.
    state = (
        await _states(db, file.issue_id, refresh_files=False, restore_variant_id=saved.variant_id)
    ).get(file.id)
    if not state or state.decision or state.evidence.get(saved.variant_id) != saved.evidence:
        return
    db.add(
        LibraryFileVariant(
            library_file_id=file.id,
            variant_id=saved.variant_id,
            evidence=saved.evidence,
            placement=state.placement,
            revision=uuid4().hex,
        )
    )


async def reading_cover_keys(db: AsyncSession, issue_ids: set[int]) -> dict[int, str]:
    """Only a current manual decision on a unique primary can override the issue cover."""
    from pullbox.services.variant_artwork import reading_keys

    if not issue_ids:
        return {}
    unique = (
        select(LibraryFile.issue_id)
        .where(LibraryFile.issue_id.in_(issue_ids))
        .group_by(LibraryFile.issue_id)
        .having(func.count() == 1)
    )
    selected = {
        file.issue_id: (file, decision, sid)
        for file, decision, sid in await db.execute(
            select(LibraryFile, LibraryFileVariant, Issue.series_id)
            .join(LibraryFileVariant, LibraryFileVariant.library_file_id == LibraryFile.id)
            .join(Issue, Issue.id == LibraryFile.issue_id)
            .where(
                LibraryFile.issue_id.in_(unique),
                Issue.status == IssueStatus.OWNED,
                LibraryFileVariant.variant_id.is_not(None),
            )
        )
        if file.issue_id is not None and decision.placement == placement(file)
    }
    if not selected:
        return {}
    variants: dict[int, dict[int, IssueVariant]] = defaultdict(dict)
    members: dict[int, set[int]] = defaultdict(set)
    for variant, lid in await db.execute(
        select(IssueVariant, IssueVariantSource.listing_id)
        .outerjoin(IssueVariantSource, IssueVariantSource.variant_id == IssueVariant.id)
        .where(IssueVariant.issue_id.in_(selected.keys()))
    ):
        variants[variant.issue_id][variant.id] = variant
        if lid is not None:
            members[variant.id].add(lid)
    groups = await catalog(db, None, issue_ids=list(selected))
    covers = {}
    for iid, (file, decision, sid) in selected.items():
        matched, states = catalog_states(
            [file], {file.id: decision}, variants[iid], members, groups.get(iid, [])
        )
        state = states.get(file.id)
        if state and (vid := state.view.variant_id) is not None and vid in matched:
            covers[iid] = (sid, variants[iid][vid], matched[vid])
    return await reading_keys(db, covers)


async def reviews(db: AsyncSession, iid: int) -> dict[int, Review]:
    """Build the catalog once, with separate placement and decision evidence per file."""
    return {fid: state.view for fid, state in (await _states(db, iid)).items()}


async def review(db: AsyncSession, iid: int, fid: int) -> Review | None:
    return (await reviews(db, iid)).get(fid)


async def choose(db: AsyncSession, iid: int, fid: int, revision: str, choice: str) -> Review | None:
    await lock_file_mutation_admission(db)
    state = (await _states(db, iid, lock_fid=fid)).get(fid)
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
    # Clearing the last decision hides the selector when no alternates remain.
    if not result and (choice != "unidentified" or any(o.providers for o in state.view.options)):
        raise CoverChangedError
    return result
