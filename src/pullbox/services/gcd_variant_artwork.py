"""GCD variant tickets and backward-compatible GCD issue URLs."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from pullbox.providers.metadata.gcd_thumbnail import fetch_thumbnail
from pullbox.schemas.metadata_sources import SourceCapability, SourceStatus
from pullbox.services.cover_sources import Choice
from pullbox.services.gcd_variants import API, registry_for_gcd
from pullbox.services.metadata_source_reads import read_gcd_cover

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class GcdChoice(Choice):
    base: str = ""


async def download(db: AsyncSession, choice: GcdChoice) -> bytes | None:
    reader = await registry_for_gcd(db)
    if reader.source_availability(API, SourceCapability.ISSUE_DETAILS) is not None:
        return None
    revision = reader.runtime[API].policy.revision
    await db.rollback()
    ticket = await read_gcd_cover(
        reader, choice.parent, issue_id=choice.key, variant_of=choice.base
    )
    if ticket.status != SourceStatus.OK or ticket.data is None:
        return None
    data = await fetch_thumbnail(ticket.data, full=True)
    current = await registry_for_gcd(db)
    if (
        current.source_availability(API, SourceCapability.ISSUE_DETAILS) is not None
        or revision != current.runtime[API].policy.revision
    ):
        return None
    return data


@dataclass(frozen=True)
class Variant:
    id: int
    name: str
    cover_url: str


async def list_variants(db: AsyncSession, iid: int) -> list[Variant]:
    from pullbox.services.variant_artwork import variants

    results: dict[int, Variant] = {}
    for view in await variants(db, iid):
        for ref in view.sources:
            if ref.provider in {"gcd_api_v2", "gcd_local"} and ref.external_id:
                key = int(ref.external_id)
                if key not in results or ref.provider == "gcd_api_v2":
                    results[key] = Variant(
                        key, ref.name, f"/api/v1/issues/{iid}/variants/gcd/{key}/cover"
                    )
    return [results[key] for key in sorted(results)]


async def artwork(db: AsyncSession, iid: int, variant: int) -> bytes | None:
    from pullbox.services import variant_artwork
    from pullbox.services.library_artwork import active_queue

    queue = active_queue(db.bind)
    return await variant_artwork.artwork(db, iid, variant, queue.locg if queue else None)
