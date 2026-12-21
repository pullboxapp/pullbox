"""Compare verified series links without applying changes to existing records."""

import asyncio
from dataclasses import dataclass, replace
from datetime import datetime

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.publisher_names import PublisherNames, key
from pullbox.core.publisher_relationships import CatalogPublisher, review_reason, reviewed_pair
from pullbox.models import Imprint, Publisher, Series
from pullbox.models.metadata_baseline import SeriesMetadataBaseline
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
from pullbox.schemas.metadata_sources import SourcePolicyRead
from pullbox.services.catalog.reader import get_catalog_reader
from pullbox.services.gcd_local_activation import active_snapshot
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.publisher_registry import publisher_names

log = structlog.get_logger(__name__)
_CV = MetadataSource.COMICVINE_LOCAL
_GCD = MetadataSource.GCD_LOCAL
_LIMIT = 2**63 - 1


@dataclass(frozen=True)
class Relationship:
    id: int
    title: str
    current: str
    comicvine: str
    gcd: str
    publisher: str
    imprint: str | None
    reason: str = ""

    @property
    def verified(self) -> bool:
        return not self.reason


@dataclass(frozen=True)
class Report:
    compared: int = 0
    records: tuple[Relationship, ...] = ()
    notice: str = ""


async def _local_source(
    session: AsyncSession, policies: list[SourcePolicyRead]
) -> GcdLocalSource | None:
    enabled = {p.source: p for p in policies if p.enabled and p.configuration_status is None}
    if _CV not in enabled or _GCD not in enabled:
        return None
    snapshot = await active_snapshot(session)
    if not snapshot or snapshot.path != enabled[_GCD].settings.database_path:
        return None
    return GcdLocalSource(snapshot)


async def _catalogs(
    local: GcdLocalSource, pairs: list[tuple[int, int]]
) -> tuple[dict[int, CatalogPublisher], dict[int, CatalogPublisher]]:
    # The two files are independent snapshots. Never join on title or on a
    # publisher with the same numeric ID in a different provider.
    cv = await get_catalog_reader().series_publishers([c for c, _ in pairs])
    gcd = await local.series_publishers({g for c, g in pairs if c in cv})
    return cv, gcd


def _relationship(
    names: PublisherNames,
    cv: CatalogPublisher,
    gcd: CatalogPublisher,
    sid: int,
    title: str,
    year: int | None,
    current: str,
    imprint: str | None,
) -> Relationship | None:
    if names.same(cv.name, gcd.name):
        return None
    pair = reviewed_pair(cv, gcd, names)
    parent = pair.parent if pair else names.split(gcd.name)[0]
    label = pair.imprint if pair else None
    reason = review_reason(pair, cv, gcd, title, year)
    if current and not any(names.same(current, n) for n in (cv.name, parent)):
        reason = "The library has a different publisher."
    if imprint and (not label or key(names.imprint(parent, imprint)) != key(label)):
        reason = "The library already has a different imprint."
    return Relationship(sid, title, current, cv.name, gcd.name, parent, label, reason)


async def normalize_new_series(
    session: AsyncSession,
    snapshot: MetadataSnapshot,
    policies: list[SourcePolicyRead],
    now: datetime,
) -> MetadataSnapshot:
    """Apply only on creation. The caller attaches the same identities atomically."""
    links = {ref.namespace: int(ref.external_id) for ref in snapshot.identities}
    c, g = links.get(IdentityNamespace.COMICVINE), links.get(IdentityNamespace.GCD)
    values = snapshot.values
    if not c or not g or max(c, g) > _LIMIT or not values.title or not values.publisher:
        return snapshot
    try:
        local = await _local_source(session, policies)
        if not local:
            return snapshot
        async with asyncio.timeout(5):
            cvs, gcds = await _catalogs(local, [(c, g)])
    except (ValueError, OSError, MetadataSourceError, TimeoutError) as exc:
        log.info(
            "publisher_relationship_lookup_skipped",
            comicvine_id=c,
            gcd_id=g,
            reason=type(exc).__name__,
        )
        return snapshot
    if c not in cvs or g not in gcds:
        return snapshot
    names = await publisher_names(session)
    match = _relationship(
        names, cvs[c], gcds[g], 0, values.title, values.year_start, values.publisher, values.imprint
    )
    if not match or not match.verified or not match.imprint:
        return snapshot
    origins = {o.field: o for o in snapshot.origins}
    if any(o.user_override for key_, o in origins.items() if key_ in {"publisher", "imprint"}):
        return snapshot
    if not names.same(values.publisher, match.publisher):
        origins["publisher"] = FieldOrigin(
            field="publisher",
            domain=field_domain(MetadataEntityKind.SERIES, "publisher"),
            source=_GCD,
            observed_at=now,
        )
    if not values.imprint:
        origins["imprint"] = FieldOrigin(
            field="imprint",
            domain=field_domain(MetadataEntityKind.SERIES, "imprint"),
            derivation="normalization",
            observed_at=now,
        )
    return MetadataSnapshot.model_validate(
        {
            **snapshot.model_dump(),
            "values": values.model_copy(
                update={"publisher": match.publisher, "imprint": match.imprint}
            ),
            "origins": tuple(origins.values()),
        }
    )


def _protected(raw: str | None, current: str, imprint: str | None) -> bool:
    if not raw:
        return False
    try:
        baseline = MetadataSnapshot.model_validate_json(raw)
    except ValueError:
        return True
    return (
        baseline.values.publisher != current
        or baseline.values.imprint != imprint
        or any(o.user_override and o.field in {"publisher", "imprint"} for o in baseline.origins)
    )


async def preview(session: AsyncSession) -> Report:
    """Independent of the signed publisher-name plan and its Apply endpoint."""
    try:
        local = await _local_source(session, await read_source_policies(session))
        if not local or not get_catalog_reader().available:
            return Report(
                notice="Both local catalogs must be available. Check Settings > Metadata."
            )
        return await _compare(session, local)
    except (ValueError, OSError, MetadataSourceError, TimeoutError) as exc:
        log.info("publisher_relationship_preview_unavailable", reason=type(exc).__name__)
        return Report(
            notice="Could not verify both local catalogs. Check Settings > Metadata, then retry."
        )


async def _compare(session: AsyncSession, local: GcdLocalSource) -> Report:
    cv_link, gcd_link = aliased(SeriesExternalIdentity), aliased(SeriesExternalIdentity)
    query = (
        select(
            Series.id,
            Series.title,
            Series.year_start,
            Publisher.name,
            Imprint.name,
            cv_link.external_id,
            gcd_link.external_id,
        )
        .join(cv_link, cv_link.series_id == Series.id)
        .join(gcd_link, gcd_link.series_id == Series.id)
        .join(Publisher, Publisher.id == Series.publisher_id)
        .outerjoin(Imprint, Imprint.id == Series.imprint_id)
        .where(
            cv_link.identity_namespace == IdentityNamespace.COMICVINE,
            gcd_link.identity_namespace == IdentityNamespace.GCD,
            cv_link.verification_state == IdentityVerificationState.VERIFIED,
            gcd_link.verification_state == IdentityVerificationState.VERIFIED,
        )
        .order_by(Series.title, Series.id)
    )
    names = await publisher_names(session)
    records = []
    compared = 0
    skipped = 0
    result = await session.stream(query.execution_options(yield_per=200))
    async for batch in result.partitions(200):
        pairs = [(int(row[-2]), int(row[-1])) for row in batch]
        cvs, gcds = await _catalogs(local, [pair for pair in pairs if max(pair) <= _LIMIT])
        candidates = []
        for row, (c, g) in zip(batch, pairs, strict=True):
            if c not in cvs or g not in gcds:
                skipped += 1
                continue
            compared += 1
            sid, title, year, current, imprint = row[:5]
            match = _relationship(names, cvs[c], gcds[g], sid, title, year, current, imprint)
            if not match:
                continue
            if (
                match.imprint
                and imprint
                and names.same(current, match.publisher)
                and names.imprint(current, imprint) == match.imprint
            ):
                continue
            candidates.append((match, imprint))
        if candidates:
            saved = dict(
                (
                    await session.execute(
                        select(
                            SeriesMetadataBaseline.series_id, SeriesMetadataBaseline.snapshot_json
                        ).where(SeriesMetadataBaseline.series_id.in_([m.id for m, _ in candidates]))
                    )
                )
                .tuples()
                .all()
            )
            for item, existing in candidates:
                if _protected(saved.get(item.id), item.current, existing):
                    item = replace(
                        item,
                        reason="The publisher or imprint is protected or has changed.",
                    )
                records.append(item)
    notice = (
        f"{skipped} linked series could not be found in both local catalogs." if skipped else ""
    )
    return Report(compared, tuple(records), notice)
