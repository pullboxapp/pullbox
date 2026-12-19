"""Permanent originals and local thumbnails for verified character and creator portraits."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from pullbox.core.metadata_proxy import locg_enabled
from pullbox.services import cover_files
from pullbox.services.provider_artwork import ProviderArtworkClient

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from sqlalchemy.ext.asyncio import AsyncSession

    from pullbox.services.cover_sources import Choice, LocgFetch


@dataclass(frozen=True)
class Portrait:
    path: Path
    reason: str
    stamp: str
    sources: tuple[Choice, ...]


async def download(fetch: LocgFetch | None, choice: Choice) -> bytes | None:
    if choice.provider == "locg" and fetch and locg_enabled():
        data = await fetch(int(choice.key))
    elif choice.provider == "metron_api":
        async with ProviderArtworkClient() as client:
            data = await client.fetch_cover(choice.key)
    else:
        return None
    return await asyncio.to_thread(cover_files.clean_jpeg, data) if data else None


def _read(t: Portrait, thumbnail: bool) -> bytes:
    path = t.path
    if thumbnail:
        path = cover_files.grid_file(path, path.parent, path.stem, portrait=True)
    return cover_files.read(path)


async def serve(
    db: AsyncSession,
    resolve: Callable[[], Awaitable[Portrait | None]],
    fetch: LocgFetch | None,
    thumbnail: bool,
) -> bytes | None:
    """Caller holds the source identity lock. Never hold a transaction across the download."""
    try:
        target = await resolve()
        if not target:
            return None
        if target.reason == "Ready":
            return await asyncio.to_thread(_read, target, thumbnail)
        if target.reason not in {"Missing", "Damaged"} or not target.sources:
            return None
        await db.rollback()
        data = await download(fetch, target.sources[0])
        if not data or target != await resolve():
            return None
        await asyncio.to_thread(cover_files.install, target.path, data, target.stamp, portrait=True)
        return await asyncio.to_thread(_read, target, thumbnail)
    except (OSError, ValueError):
        return None
