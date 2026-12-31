"""One disk-backed image per corroborated issue variant, never a main cover."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit
from weakref import WeakValueDictionary

from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.core.metadata_proxy import locg_enabled
from pullbox.models import Issue, IssueCoverListing, IssueVariant
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.services import cover_files, cover_resolver
from pullbox.services import gcd_variant_artwork as gcd
from pullbox.services.cover_sources import Choice, ordered
from pullbox.services.locg_budget import ArtworkDeferredError
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.provider_artwork import ProviderArtworkClient, allowed_artwork_url
from pullbox.services.variant_catalog import Group, Listing, catalog
from pullbox.services.variant_confidence import IdentifierEvidence, identifier_confidence
from pullbox.services.variant_presentation import (
    REGROUPED_PREFIX,
    CoverCredit,
    cover_credits,
    registered,
)

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.schemas.metadata_sources import SourcePolicyRead
    from pullbox.services.cover_sources import LocgFetch

_locks: WeakValueDictionary[tuple[Path, int], asyncio.Lock] = WeakValueDictionary()


@dataclass(frozen=True)
class SourceRef:
    provider: str
    external_id: str | None
    name: str
    sku: str | None
    barcode: str | None


@dataclass(frozen=True)
class VariantView:
    key: str
    name: str
    sources: list[SourceRef]
    cover_url: str | None
    variant_id: int | None
    artwork_status: str
    artwork_source: str | None
    identifiers: tuple[IdentifierEvidence, ...] = ()
    credits: tuple[CoverCredit, ...] = ()


@dataclass(frozen=True)
class _CoverIdentity:
    value: str
    name: str
    allow_legacy: bool


def _key(variant: IssueVariant) -> _CoverIdentity:
    # Stable across corroboration and priority changes, retired on a split or merge.
    value = hashlib.sha256(f"variant:{variant.issue_id}:{variant.variant_key}".encode()).hexdigest()
    return _CoverIdentity(value, variant.name, not variant.variant_key.startswith(REGROUPED_PREFIX))


def _member_key(iid: int, group: Group) -> tuple[int, frozenset[int]]:
    return iid, frozenset(r.id for r in group.rows)


async def variants(db: AsyncSession, iid: int) -> list[VariantView]:
    sid = await db.scalar(select(Issue.series_id).where(Issue.id == iid))
    if sid is None:
        return []
    groups = await catalog(db, sid, iid=iid)
    if not groups.get(iid):
        return []
    registry = await registered(db, [iid])
    credits = await cover_credits(db, [v.id for v in registry.values()])
    evidence = await identifier_confidence(db, iid) if registry else {}
    folder = await cover_resolver.resolve_covers_dir(db) / str(sid) / "variants"
    policies = await read_source_policies(db)
    locg = locg_enabled()
    result = []
    for group in groups[iid]:
        variant = registry.get(_member_key(iid, group))
        cache_key = _key(variant) if variant else None
        key = cache_key.value if cache_key else group.anchor.key
        status, source = await asyncio.to_thread(
            _status, folder, iid, group, policies, locg, cache_key
        )
        variant_id = variant.id if variant else None
        result.append(
            VariantView(
                key,
                variant.name if variant else group.anchor.name,
                [SourceRef(r.source, r.external_id, r.name, r.sku, r.barcode) for r in group.rows],
                f"/api/v1/issues/{iid}/variants/{key}/cover"
                if status in {"cached", "on_demand"}
                else None,
                variant_id,
                status,
                source,
                evidence.get(variant_id, ()) if variant_id is not None else (),
                tuple(credits.get(variant_id, ())) if variant_id is not None else (),
            )
        )
    return result


def _choices(group: Group, policies: list[SourcePolicyRead], locg: bool) -> tuple[Choice, ...]:
    options: list[Choice] = []
    for row in group.rows:
        if row.provider == "gcd" and row.external_id and get_settings().metadata_gcd_api_v2_enabled:
            options.append(gcd.GcdChoice("gcd_api_v2", row.external_id, row.series, row.base))
        elif (
            row.provider == "metron"
            and row.image_url
            and allowed_artwork_url(row.image_url)
            and urlsplit(row.image_url).hostname in {"static.metron.cloud", "metron.cloud"}
        ):
            options.append(Choice("metron_api", row.image_url))
        elif (
            row.provider == "locg"
            and locg
            and row.external_id
            and row.image_url
            == f"https://s3.amazonaws.com/comicgeeks/comics/covers/medium-{row.external_id}.jpg"
        ):
            options.append(Choice("locg", row.external_id))
    return ordered(options, policies)


@dataclass(frozen=True)
class Target:
    iid: int
    group: Group
    path: Path
    reason: str
    stamp: str
    sources: tuple[Choice, ...]
    name: str


def _stem(iid: int, row: Listing) -> str:
    if row.provider == "gcd":
        return f"gcd-{iid}-{row.series}-{row.base}-{row.external_id}"
    return f"{row.provider}-{iid}-{row.key}"


def _inspect(
    folder: Path,
    iid: int,
    group: Group,
    policies: list[SourcePolicyRead],
    locg: bool,
    *,
    requested_only: bool,
    cache_key: _CoverIdentity | None = None,
) -> Target | None:
    # Reuse an older filename even when the group gains a higher-priority provider.
    stems = [f"variant-{iid}-{cache_key.value}"] if cache_key else []
    if not cache_key or cache_key.allow_legacy:
        stems.extend(dict.fromkeys(_stem(iid, r) for r in group.rows))
    existing = None
    for stem in stems:
        path = folder / f"{stem}.jpg"
        reason, stamp = cover_files.audit(folder, stem, None, None, True)
        if reason == "Missing" and not (folder / "thumbnails" / path.name).is_file():
            continue
        if not existing or reason == "Ready":
            existing = (path, reason, stamp)
        if reason == "Ready":
            break
    if not existing and requested_only:
        return None
    path, reason, stamp = existing or (folder / f"{stems[0]}.jpg", "Missing", "missing")
    name = cache_key.name if cache_key else group.anchor.name
    return Target(iid, group, path, reason, stamp, _choices(group, policies, locg), name)


def _status(
    folder: Path,
    iid: int,
    group: Group,
    policies: list[SourcePolicyRead],
    locg: bool,
    cache_key: _CoverIdentity | None,
) -> tuple[str, str | None]:
    if folder.is_dir():
        target = _inspect(
            folder, iid, group, policies, locg, requested_only=True, cache_key=cache_key
        )
        if target:
            if target.reason == "Ready":
                return "cached", cover_files.provenance(target.path)
            if target.reason != "Missing":
                return "needs_repair", None
    return ("on_demand" if _choices(group, policies, locg) else "unavailable"), None


async def reading_keys(
    db: AsyncSession, selected: dict[int, tuple[int, IssueVariant, Group]]
) -> dict[int, str]:
    if not selected:
        return {}
    root = await cover_resolver.resolve_covers_dir(db)
    policies = await read_source_policies(db)
    locg = locg_enabled()
    keys = {}
    for iid, (sid, variant, group) in selected.items():
        key = _key(variant)
        status, _ = await asyncio.to_thread(
            _status, root / str(sid) / "variants", iid, group, policies, locg, key
        )
        if status in {"cached", "on_demand"}:
            keys[iid] = key.value
    return keys


async def repairs(
    db: AsyncSession, sid: int, locg: bool, listing_id: int | None = None
) -> list[Target]:
    folder = await cover_resolver.resolve_covers_dir(db) / str(sid) / "variants"
    if not await asyncio.to_thread(folder.is_dir):
        return []
    iid = None
    if listing_id is not None:
        iid = await db.scalar(
            select(IssueExternalIdentity.issue_id)
            .join(IssueCoverListing, IssueCoverListing.identity_id == IssueExternalIdentity.id)
            .where(IssueCoverListing.id == listing_id)
        )
        if iid is None:
            return []
    groups = await catalog(db, sid, iid=iid)
    registry = await registered(db, list(groups))
    cache_keys = {members: _key(variant) for members, variant in registry.items()}
    policies = await read_source_policies(db)

    def inspect() -> list[Target]:
        return [
            item
            for issue_id, items in groups.items()
            for group in items
            if (listing_id is None or group.anchor.id == listing_id)
            and (
                item := _inspect(
                    folder,
                    issue_id,
                    group,
                    policies,
                    locg,
                    requested_only=True,
                    cache_key=cache_keys.get(_member_key(issue_id, group)),
                )
            )
        ]

    return await asyncio.to_thread(inspect)


async def download(
    db: AsyncSession, locg: LocgFetch | None, choices: tuple[Choice, ...]
) -> tuple[bytes, str] | None:
    """Only fall back inside this verified group. No provider search or owned-file fallback."""
    deferred = None
    for choice in choices:
        data = None
        if choice.provider == "locg" and locg and locg_enabled():
            try:
                data = await locg(int(choice.key))
            except ArtworkDeferredError as error:
                deferred = error
        elif choice.provider == "metron_api":
            async with ProviderArtworkClient() as client:
                data = await client.fetch_cover(choice.key)
        elif isinstance(choice, gcd.GcdChoice):
            data = await gcd.download(db, choice)
            await db.rollback()
        if data:
            jpeg = await asyncio.to_thread(cover_files.clean_jpeg, data, require_full_size=True)
            if jpeg:
                return jpeg, choice.provider
    if deferred:
        raise deferred
    return None


async def _target(
    db: AsyncSession, sid: int, iid: int, key: str | int, locg: bool
) -> Target | None:
    groups = await catalog(db, sid, iid=iid)
    registry = await registered(db, [iid])
    for group in groups.get(iid, []):
        variant = registry.get(_member_key(iid, group))
        cache_key = _key(variant) if variant else None
        if not (cache_key and key == cache_key.value) and not any(
            r.key == key
            if isinstance(key, str)
            else r.provider == "gcd" and r.external_id == str(key)
            for r in group.rows
        ):
            continue
        folder = await cover_resolver.resolve_covers_dir(db) / str(sid) / "variants"
        policies = await read_source_policies(db)
        return await asyncio.to_thread(
            _inspect, folder, iid, group, policies, locg, requested_only=False, cache_key=cache_key
        )
    return None


async def artwork(
    db: AsyncSession, iid: int, key: str | int, locg: LocgFetch | None, *, thumbnail: bool = False
) -> bytes | None:
    sid = await db.scalar(select(Issue.series_id).where(Issue.id == iid))
    if sid is None:
        return None
    folder = await cover_resolver.resolve_covers_dir(db) / str(sid) / "variants"
    await db.rollback()
    # Serialize aliases of the same cover without retaining locks for the whole library.
    async with _locks.setdefault((folder, iid), asyncio.Lock()):
        target = await _target(db, sid, iid, key, locg is not None and locg_enabled())
        if target is None or target.reason not in {"Ready", "Missing"}:
            return None
        path = target.path
        try:
            if target.reason == "Missing":
                if not target.sources:
                    return None
                await db.rollback()
                result = await download(db, locg, target.sources)
                if not result or target != await _target(
                    db, sid, iid, key, locg is not None and locg_enabled()
                ):
                    return None
                data, source = result
                await asyncio.to_thread(
                    cover_files.install, path, data, target.stamp, source=source
                )
                if not thumbnail:
                    return data
            if thumbnail:
                path = await asyncio.to_thread(cover_files.grid_file, path, path.parent, path.stem)
            return await asyncio.to_thread(cover_files.read, path)
        except (ArtworkDeferredError, OSError, ValueError):
            return None
