"""Find artwork from saved metadata, never by searching titles or guessing issue numbers."""

from __future__ import annotations

import asyncio
import hashlib
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import load_only

from pullbox.config import get_settings
from pullbox.core.exceptions import ConfigurationError
from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.page_sources import PageSourceError, ReaderResourceLimits, open_page_source
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.provider_cache import MetadataProviderCacheEntry as Entry
from pullbox.providers.metadata.gcd_thumbnail import fetch_thumbnail
from pullbox.schemas.metadata_sources import MetadataDomain, SourcePolicyRead
from pullbox.services.cover_files import clean_jpeg, fingerprint
from pullbox.services.locg_cache import missing_primary_covers
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_source_reads import read_gcd_cover
from pullbox.services.metadata_sources import load_source_runtime, read_source_policies
from pullbox.services.provider_artwork import ProviderArtworkClient, allowed_artwork_url
from pullbox.services.reader_content_service import (
    ReaderSourceRecord,
    load_reader_source_record,
    resolve_reader_source,
)
from pullbox.services.rescan_checksums import digest_evidence

type Factory = async_sessionmaker[AsyncSession]
type LocgFetch = Callable[[int], Awaitable[bytes | None]]


@dataclass(frozen=True)
class Choice:
    provider: str
    key: str
    parent: str = ""
    from_skipped: bool = field(default=False, repr=False, compare=False, kw_only=True)

    @property
    def label(self) -> str:
        return {
            "comicvine_local": "Comic Vine Local",
            "comicvine_api": "Comic Vine",
            "metron_api": "Metron",
            "gcd_api_v2": "GCD API",
            "locg": "LOCG",
            "comic": "Comic file",
        }[self.provider]


class ComicChangedError(Exception):
    """Do not substitute a provider download for an identity failure."""


@dataclass(frozen=True, kw_only=True)
class ComicChoice(Choice):
    digest: str
    size: int
    stamp: str


def _comic_stamp(path: Path) -> str:
    if path.resolve(strict=True) != path or (state := fingerprint(path)) in {
        "protected",
        "missing",
    }:
        raise ComicChangedError
    return hashlib.sha256(f"{path}:{state}".encode()).hexdigest()


def _local_choices(
    files: list[tuple[LibraryFile, LibraryRoot]], digests: dict[int, str | None]
) -> dict[int, ComicChoice | None]:
    result: dict[int, ComicChoice | None] = {}
    for file, root in files:
        iid = file.issue_id
        if iid is None:
            continue
        if iid in result:
            result[iid] = None
            continue
        result[iid] = None
        digest = digests.get(file.id)
        if not digest or not root.enabled:
            continue
        if (
            file.storage_mode == LibraryFileStorageMode.REFERENCED
            and not root.allow_referenced_registrations
        ):
            continue
        path = Path(file.file_path)
        try:
            if not path.is_relative_to(Path(root.path).resolve(strict=True)):
                continue
            stamp = _comic_stamp(path)
        except (ComicChangedError, OSError, RuntimeError):
            continue
        result[iid] = ComicChoice(
            "comic", str(file.id), digest=digest, size=file.file_size, stamp=stamp
        )
    return result


def ordered(choices: list[Choice], policies: list[SourcePolicyRead]) -> tuple[Choice, ...]:
    rank = {
        p.source.value: p.domain_priorities.get(MetadataDomain.ARTWORK, p.priority)
        for p in policies
        if p.enabled
    }
    locg = next((p.locg_priority for p in policies if p.locg_priority), None)
    rank.update(comic=-1, locg=locg.rank(MetadataDomain.ARTWORK) if locg else 1001)
    result = []
    used = set()
    for candidate in sorted(choices, key=lambda c: (rank.get(c.provider, 1002), c.provider)):
        if candidate.provider not in rank:
            continue
        key = (
            (candidate.provider, candidate.key)
            if not candidate.key.startswith("https:")
            else ("url", candidate.key)
        )
        if key not in used:
            result.append(candidate)
            used.add(key)
    return tuple(result)


async def _cached_urls(
    db: AsyncSession, policies: list[SourcePolicyRead], identifiers: set[str]
) -> dict[tuple[str, str, str], list[Choice]]:
    """Only use an unexpired, configured revision with the exact issue AND its parent."""
    out: dict[tuple[str, str, str], list[Choice]] = defaultdict(list)
    if not identifiers:
        return out
    revisions = {p.source.value: p.cache_revision for p in policies if p.enabled}
    keys = sorted(identifiers)
    for start in range(0, len(keys), 300):
        batch = keys[start : start + 300]
        rows = await db.execute(
            select(Entry.cache_kind, Entry.provider_name, Entry.request, Entry.payload).where(
                Entry.expires_at > datetime.now(UTC),
                (
                    (Entry.cache_kind == "source-read-v1")
                    & (Entry.request["external_id"].as_string().in_(batch))
                )
                | (
                    (Entry.provider_name == "comicvine")
                    & (
                        (
                            (Entry.cache_kind == "get_issue")
                            & Entry.request["issue_provider_id"].as_string().in_(batch)
                        )
                        | (
                            (Entry.cache_kind == "get_series")
                            & Entry.request["series_provider_id"].as_string().in_(batch)
                        )
                    )
                ),
            )
        )
        for kind, provider, req, payload in rows:
            if not isinstance(payload, dict) or not isinstance(req, dict):
                continue
            if kind == "source-read-v1":
                item = payload.get("data")
                if (
                    not isinstance(item, dict)
                    or req.get("revision") != revisions.get(provider)
                    or provider not in {"metron_api", "comicvine_api", "comicvine_local"}
                    or item.get("source") != provider
                    or payload.get("status") != "ok"
                ):
                    continue
                parent = str(item.get("series_external_id") or "")
                external = str(item.get("external_id"))
                if req.get("external_id") != external or req.get("operation") != (
                    "issue_details" if parent else "series_details"
                ):
                    continue
                url = item.get("image_url")
            else:
                item = payload.get("item")
                if not isinstance(item, dict):
                    continue
                provider = "comicvine_api"
                external = str(item.get("provider_id"))
                parent = str(item.get("series_provider_id") or "")
                if req.get("issue_provider_id" if parent else "series_provider_id") != external:
                    continue
                url = item.get("cover_url")
            if isinstance(url, str) and allowed_artwork_url(url):
                out[(Source(provider).identity_namespace.value, external, parent)].append(
                    Choice(provider, url)
                )
    return out


@dataclass(frozen=True)
class CoverOptions:
    sources: tuple[Choice, ...]
    bindings: frozenset[str]
    local_problem: str = ""


def _binding(link: IssueExternalIdentity | SeriesExternalIdentity) -> str:
    # Cache revisions may change without changing ownership. A replacement
    # link, including one under a different parent, needs a fresh evaluation.
    owner = (type(link).__name__, link.id, link.identity_namespace.value, link.external_id)
    return hashlib.sha256(repr(owner).encode()).hexdigest()


async def choices(
    db: AsyncSession, series: Series, issues: list[Issue], locg: bool, *, iid: int | None = None
) -> dict[int, CoverOptions]:
    policies = await read_source_policies(db)
    target_filter = Issue.series_id == series.id
    if iid is not None:
        target_filter = Issue.id.in_([issue.id for issue in issues])
    links: dict[int, dict[str, str]] = defaultdict(dict)
    bindings: dict[int, set[str]] = defaultdict(set)
    for series_link in await db.scalars(
        select(SeriesExternalIdentity).where(
            SeriesExternalIdentity.series_id == series.id,
            SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
    ):
        links[0][series_link.identity_namespace.value] = series_link.external_id
        bindings[0].add(_binding(series_link))
    for link in await db.scalars(
        select(IssueExternalIdentity)
        .join(Issue, Issue.id == IssueExternalIdentity.issue_id)
        .where(
            target_filter,
            IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
    ):
        links[link.issue_id][link.identity_namespace.value] = link.external_id
        bindings[link.issue_id].add(_binding(link))
    from pullbox.services.locg_editions import linked_edition

    edition = (
        await linked_edition(db, series.id)
        if locg and "locg" not in links[0] and any("locg" in group for group in links.values())
        else None
    )
    locg_parent = links[0].get("locg") or (edition.parent_id if edition else "")
    missing = set()
    if locg and locg_parent.isascii() and locg_parent.isdecimal() and len(locg_parent) <= 18:
        missing = await missing_primary_covers(
            db,
            int(locg_parent),
            {group["locg"] for key, group in links.items() if key and "locg" in group},
            datetime.now(UTC),
        )
    cached = await _cached_urls(
        db,
        policies,
        {
            ext
            for refs in links.values()
            for ns, ext in refs.items()
            if ns in ("comicvine", "metron")
        },
    )
    files = list(
        (
            await db.execute(
                select(LibraryFile, LibraryRoot)
                .join(LibraryRoot, LibraryRoot.id == LibraryFile.library_root_id)
                .join(Issue, Issue.id == LibraryFile.issue_id)
                .where(target_filter, Issue.status == IssueStatus.OWNED)
                .options(
                    load_only(
                        LibraryFile.id,
                        LibraryFile.issue_id,
                        LibraryFile.file_path,
                        LibraryFile.file_size,
                        LibraryFile.file_hash,
                        LibraryFile.storage_mode,
                        LibraryFile.source_signature,
                    ),
                )
            )
        ).tuples()
    )
    digests, _ = await digest_evidence(db, [file for file, _ in files])
    owned = await asyncio.to_thread(_local_choices, files, digests)
    missing_digest = {file.issue_id for file, _ in files if not digests.get(file.id)}
    result: dict[int, CoverOptions] = {}
    targets: list[Issue | Series] = [*issues, series]
    for target in targets:
        iid = target.id if isinstance(target, Issue) else 0
        options: list[Choice] = []
        if local := owned.get(iid):
            options.append(local)
        url = target.cover_url
        if url and allowed_artwork_url(url):
            host = urlsplit(url).hostname
            provider = (
                "metron_api" if host in {"metron.cloud", "static.metron.cloud"} else "comicvine_api"
            )
            if provider == "comicvine_api" and target.metadata_source == "comicvine_local":
                provider = "comicvine_local"
            options.append(Choice(provider, url))
        for namespace, identifier in links[iid].items():
            parent = links[0].get(namespace, "") if iid else ""
            if (
                iid
                and not parent
                and not (
                    namespace == "locg"
                    and edition
                    and edition.issue_id == iid
                    and edition.external_id == identifier
                )
            ):
                continue
            options.extend(cached.get((namespace, identifier, parent), ()))
            if (
                not identifier.isascii()
                or not identifier.isdecimal()
                or not 0 < len(identifier) <= 18
            ):
                continue
            if namespace == "gcd" and get_settings().metadata_gcd_api_v2_enabled:
                options.append(Choice("gcd_api_v2", identifier, parent))
            if namespace == "locg" and iid and locg and identifier not in missing:
                options.append(Choice("locg", identifier, parent))
        owners = bindings[0] | bindings[iid]
        if not iid and issues:
            # A representative cover must come from this series, not the series ID as an issue ID.
            first = issues[0]
            if locg and "locg" in links[first.id]:
                owners.update(bindings[first.id])
                options.extend(
                    replace(opt, from_skipped=first.status == IssueStatus.SKIPPED)
                    for opt in result[first.id].sources
                    if opt.provider == "locg"
                )
        result[iid] = CoverOptions(
            ordered(options, policies),
            frozenset(owners),
            "Checksum needed"
            if iid in missing_digest
            else "File unavailable"
            if iid in owned and owned[iid] is None
            else "",
        )
    return result


def _extract(record: ReaderSourceRecord, choice: ComicChoice) -> bytes | None:
    source = resolve_reader_source(record)
    path = source.path
    if (
        str(path) != record.file_path
        or _comic_stamp(path) != choice.stamp
        or path.stat().st_size != choice.size
        or build_managed_placement_signature(path)["content_digest"] != choice.digest
    ):
        raise ComicChangedError
    opened = open_page_source(
        source.path,
        declared_format=source.file_format,
        limits=ReaderResourceLimits.from_settings(get_settings()),
    )
    data = clean_jpeg(opened.read_page(0).data) if opened.pages else None
    if _comic_stamp(path) != choice.stamp:
        raise ComicChangedError
    return data


async def fetch(factory: Factory, locg: LocgFetch | None, choice: Choice, iid: int) -> bytes | None:
    if choice.provider == "locg":
        return await locg(int(choice.key)) if locg else None
    if choice.provider == "comic":
        try:
            async with factory() as db:
                record = await load_reader_source_record(db, iid)
            if isinstance(choice, ComicChoice) and str(record.library_file_id) == choice.key:
                return await asyncio.to_thread(_extract, record, choice)
        except ConfigurationError as exc:
            raise ComicChangedError from exc
        except (PageSourceError, ValueError, OSError):
            return None
        return None
    if choice.provider == "gcd_api_v2":
        if not get_settings().metadata_gcd_api_v2_enabled:
            return None
        async with factory() as db:
            runtime = await load_source_runtime(db, gcd_api_enabled=True)
        ticket = await read_gcd_cover(
            MetadataSourceRegistry(runtime, gcd_api_enabled=True),
            choice.parent or choice.key,
            issue_id=choice.key if choice.parent else None,
        )
        return await fetch_thumbnail(ticket.data, full=True) if ticket.data else None
    async with ProviderArtworkClient() as client:
        return await client.fetch_cover(choice.key)
