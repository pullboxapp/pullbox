"""Store only observations of the verified issue, independently per source."""

import hashlib

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import IssueCoverListing
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.schemas.metadata_sources import CatalogCover
from pullbox.services.variant_presentation import refresh_names
from pullbox.services.variant_registry import synchronize


def _key(cover: CatalogCover) -> str:
    if cover.external_id:
        return f"id:{cover.external_id}"
    # Some providers expose only a caption and an image, not an edition ID.
    labels = (cover.name, cover.barcode, cover.sku, cover.image_url)
    return "ref:" + hashlib.sha256(repr(labels).encode()).hexdigest()


async def save_cover_listings(
    session: AsyncSession,
    issue_id: int,
    source: str,
    external_id: str,
    covers: tuple[CatalogCover, ...],
) -> None:
    if not covers:
        return
    namespace = (
        IdentityNamespace.LOCG if source == "locg" else MetadataSource(source).identity_namespace
    )
    link = await session.scalar(
        select(IssueExternalIdentity.id)
        .where(
            IssueExternalIdentity.issue_id == issue_id,
            IssueExternalIdentity.identity_namespace == namespace,
            IssueExternalIdentity.external_id == external_id,
            IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
        .with_for_update()
    )
    if link is None:
        return
    prior = {
        row.listing_key: row
        for row in await session.scalars(
            select(IssueCoverListing).where(
                IssueCoverListing.identity_id == link, IssueCoverListing.source == source
            )
        )
    }
    # A shorter observation cannot retract a listing or clear known facts.
    incoming: dict[str, CatalogCover] = {}
    for cover in covers:
        key = _key(cover)
        if incoming.setdefault(key, cover) != cover:
            return
    changed = False
    for key, cover in incoming.items():
        if saved := prior.get(key):
            for field, value in cover.model_dump(exclude_none=True).items():
                if getattr(saved, field) != value:
                    setattr(saved, field, value)
                    changed = True
        else:
            changed = True
            session.add(
                IssueCoverListing(
                    identity_id=link, source=source, listing_key=key, **cover.model_dump()
                )
            )
    if source == "comicvine_api":
        return
    if changed:
        await synchronize(session, [issue_id])
    else:
        await refresh_names(session, [issue_id])
