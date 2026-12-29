"""Preview publisher relationships and reconcile only explicitly selected series."""

import asyncio
import hashlib
import json
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from itertools import batched

import structlog
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.publisher_names import PublisherNames, key
from pullbox.core.publisher_relationships import CatalogPublisher, review_reason, reviewed_pair
from pullbox.models import Imprint, Publisher, Series
from pullbox.models.metadata_baseline import SeriesMetadataBaseline
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.series import IssueCatalogState
from pullbox.providers.metadata.gcd_local import GcdLocalSource
from pullbox.schemas.metadata_snapshot import FieldOrigin, MetadataSnapshot, field_domain
from pullbox.schemas.metadata_sources import SourcePolicyRead
from pullbox.services.catalog.reader import get_catalog_reader
from pullbox.services.gcd_local_activation import active_snapshot
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    save_metadata_baselines,
    verified_baseline_identities,
)
from pullbox.services.metadata_discovery import MetadataSourceError
from pullbox.services.metadata_imprints import ensure_imprints
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.publisher_registry import (
    PublisherMatch,
    lock_registry,
    publisher_names,
    resolve_publisher,
)

log = structlog.get_logger(__name__)
_CV = MetadataSource.COMICVINE_LOCAL
_GCD = MetadataSource.GCD_LOCAL
_LIMIT = 2**63 - 1
_SERIES = MetadataEntityKind.SERIES


def _signer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_application_secret(), salt="publisher-relationships-v1")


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
    state_hash: str = ""
    brands: tuple[str, ...] = ()

    @property
    def verified(self) -> bool:
        return not self.reason


@dataclass(frozen=True)
class Report:
    compared: int = 0
    records: tuple[Relationship, ...] = ()
    notice: str = ""

    @property
    def ready_ids(self) -> tuple[int, ...]:
        return tuple(row.id for row in self.records if row.verified)

    def fingerprint(self) -> str:
        changes = [asdict(row) for row in self.records if row.verified]
        return hashlib.sha256(json.dumps(changes, sort_keys=True).encode()).hexdigest()

    def confirmation(self, user_id: int) -> str:
        return _signer().dumps([user_id, self.fingerprint()])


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
    brands = tuple(name for _, name in gcd.emblems) if pair and pair.emblems and not reason else ()
    return Relationship(
        sid, title, current, cv.name, gcd.name, parent, label, reason, brands=brands
    )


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
    if not match or not match.verified or values.year_start_uncertain:
        return snapshot
    return _normalized(snapshot, match, names, now)


def _normalized(
    snapshot: MetadataSnapshot, match: Relationship, names: PublisherNames, now: datetime
) -> MetadataSnapshot:
    values = snapshot.values
    origins = {o.field: o for o in snapshot.origins}
    if any(o.user_override for key_, o in origins.items() if key_ in {"publisher", "imprint"}):
        return snapshot
    if match.brands or not values.publisher or not names.same(values.publisher, match.publisher):
        origins["publisher"] = FieldOrigin(
            field="publisher",
            domain=field_domain(MetadataEntityKind.SERIES, "publisher"),
            source=_GCD,
            publisher_brands=match.brands,
            observed_at=now,
        )
    if match.imprint and not values.imprint:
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


async def preview(session: AsyncSession) -> Report:
    """Keep these approvals separate from publisher spelling changes."""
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


@dataclass
class _Selection:
    ids: set[int]
    facts: dict[tuple[int, int], tuple[CatalogPublisher, CatalogPublisher]]


@dataclass(frozen=True)
class _SeriesRow:
    id: int
    title: str
    year: int | None
    publisher: str
    imprint: str | None
    cv_id: str
    gcd_id: str
    publisher_id: int
    imprint_id: int | None
    publisher_cv_id: int | None
    uncertain: bool | None
    catalog: IssueCatalogState

    @property
    def pair(self) -> tuple[int, int]:
        return int(self.cv_id), int(self.gcd_id)


async def _check_candidates(
    session: AsyncSession,
    candidates: list[tuple[Relationship, _SeriesRow]],
    targets: dict[str, PublisherMatch],
    writes: list[MetadataBaselineWrite] | None,
) -> list[Relationship]:
    ids = [m.id for m, _ in candidates]
    links = await verified_baseline_identities(session, _SERIES, ids)
    saved = {
        sid: (rev, raw)
        for sid, rev, raw in await session.execute(
            select(
                SeriesMetadataBaseline.series_id,
                SeriesMetadataBaseline.revision,
                SeriesMetadataBaseline.snapshot_json,
            ).where(SeriesMetadataBaseline.series_id.in_(ids))
        )
    }
    records = []
    for item, row in candidates:
        revision, raw = saved.get(item.id, (0, ""))
        try:
            baseline = MetadataSnapshot.model_validate_json(raw)
        except ValueError:
            records.append(replace(item, reason="No verifiable saved metadata for this series."))
            continue
        if baseline.entity_kind != _SERIES or set(baseline.identities) != links[item.id]:
            item = replace(item, reason="The verified provider links have changed.")
        elif (
            baseline.values.publisher != item.current
            or baseline.values.imprint != row.imprint
            or any(
                o.user_override and o.field in {"publisher", "imprint"} for o in baseline.origins
            )
        ):
            item = replace(item, reason="The publisher or imprint is protected or has changed.")
        if item.verified:
            # Reuse the same publisher row as Add Series. An existing publisher
            # may still have a legacy spelling until the separate name review.
            if item.publisher not in targets:
                try:
                    targets[item.publisher] = await resolve_publisher(session, item.publisher)
                except ValueError:
                    records.append(replace(item, reason="Review the matching library publishers."))
                    continue
            owner = targets[item.publisher]
            fingerprint = hashlib.sha256(
                json.dumps([asdict(row), owner.id, revision, raw]).encode()
            ).hexdigest()
            item = replace(item, publisher=owner.name, state_hash=fingerprint)
            if writes is not None:
                writes.append(MetadataBaselineWrite(item.id, baseline, revision))
        records.append(item)
    return records


async def _compare(
    session: AsyncSession,
    local: GcdLocalSource,
    selection: _Selection | None = None,
    writes: list[MetadataBaselineWrite] | None = None,
) -> Report:
    cv_link, gcd_link = aliased(SeriesExternalIdentity), aliased(SeriesExternalIdentity)
    query = (
        select(
            Series.id,
            Series.title,
            Series.year_start.label("year"),
            Publisher.name.label("publisher"),
            Imprint.name.label("imprint"),
            cv_link.external_id.label("cv_id"),
            gcd_link.external_id.label("gcd_id"),
            Series.publisher_id,
            Series.imprint_id,
            Publisher.comicvine_id.label("publisher_cv_id"),
            Series.year_start_uncertain.label("uncertain"),
            Series.issue_catalog_state.label("catalog"),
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
    )
    if writes is not None:
        assert selection is not None
        query = (
            query.where(Series.id.in_(selection.ids)).order_by(Series.id).with_for_update(of=Series)
        )
    else:
        query = query.order_by(Series.title, Series.id)
    names = await publisher_names(session)
    records = []
    targets: dict[str, PublisherMatch] = {}
    compared = 0
    skipped = 0
    result = await session.stream(query.execution_options(yield_per=200))
    async for batch in result.mappings().partitions(200):
        rows = [_SeriesRow(**dict(row)) for row in batch]
        pairs = [row.pair for row in rows]
        if writes is None:
            cvs, gcds = await _catalogs(local, [pair for pair in pairs if max(pair) <= _LIMIT])
            facts = {(c, g): (cvs[c], gcds[g]) for c, g in pairs if c in cvs and g in gcds}
            if selection:
                for row in rows:
                    if row.id in selection.ids and row.pair in facts:
                        selection.facts[row.pair] = facts[row.pair]
        else:
            # The external catalogs were read immediately before taking the
            # writer lock. Only the exact same two verified IDs can reuse them.
            assert selection is not None
            facts = selection.facts
        candidates = []
        for row in rows:
            if row.pair not in facts:
                skipped += 1
                continue
            compared += 1
            cv, gcd = facts[row.pair]
            match = _relationship(
                names, cv, gcd, row.id, row.title, row.year, row.publisher, row.imprint
            )
            if not match:
                continue
            if match.brands and names.same(row.publisher, match.publisher):
                continue
            if (
                match.imprint
                and row.imprint
                and names.same(row.publisher, match.publisher)
                and names.imprint(row.publisher, row.imprint) == match.imprint
            ):
                continue
            if row.uncertain or row.catalog == IssueCatalogState.HYDRATING:
                match = replace(
                    match, reason="The start year is uncertain or initial sync is in progress."
                )
            if names.same(row.publisher, cv.name) and row.publisher_cv_id not in (
                None,
                cv.publisher_id,
            ):
                match = replace(match, reason="The library publisher ID disagrees with Comic Vine.")
            candidates.append((match, row))
        if candidates:
            records.extend(await _check_candidates(session, candidates, targets, writes))
    notice = (
        f"{skipped} linked series could not be found in both local catalogs." if skipped else ""
    )
    return Report(compared, tuple(records), notice)


async def apply(session: AsyncSession, user_id: int, token: str, selected: list[int]) -> int:
    """Recheck both catalogs, then publish the selected series and baselines atomically."""
    try:
        proof = _signer().loads(token, max_age=900)
    except BadSignature as exc:
        raise ValueError("Invalid or expired relationship preview.") from exc
    wanted = set(selected)
    if (
        not wanted
        or len(wanted) != len(selected)
        or any(type(sid) is not int or not 0 < sid <= _LIMIT for sid in selected)
    ):
        raise ValueError("Invalid relationship selection.")
    selection = _Selection(wanted, {})
    try:
        local = await _local_source(session, await read_source_policies(session))
        if not local:
            raise ValueError("Both catalogs must be enabled.")
        plan = await _compare(session, local, selection)
    except (OSError, MetadataSourceError, TimeoutError) as exc:
        raise ValueError("Both catalogs must be available.") from exc
    if proof != [user_id, plan.fingerprint()] or not wanted.issubset(plan.ready_ids):
        raise ValueError("The relationship preview changed.")
    approved = {row.id: row for row in plan.records if row.id in wanted}
    async with metadata_write_scope(session):
        await lock_registry(session)
        writes: list[MetadataBaselineWrite] = []
        locked = await _compare(session, local, selection, writes)
        if {row.id: row for row in locked.records} != approved or len(writes) != len(wanted):
            raise ValueError("The selected series changed.")
        names = await publisher_names(session)
        now = datetime.now(UTC)
        owners: dict[str, int] = {}
        for parent in sorted({row.publisher for row in approved.values()}):
            owner = await resolve_publisher(session, parent, create=True)
            if owner.id is None or owner.name != parent:
                raise ValueError("Publisher changed.")
            owners[parent] = owner.id
        imprints = await ensure_imprints(
            session, {(owners[r.publisher], r.imprint) for r in approved.values() if r.imprint}
        )
        for batch in batched(writes, 200):
            series_by_id = {
                row.id: row
                for row in await session.scalars(
                    select(Series)
                    .where(Series.id.in_([w.local_id for w in batch]))
                    .execution_options(populate_existing=True)
                )
            }
            changed = []
            for write in batch:
                item = approved[write.local_id]
                series = series_by_id[item.id]
                series.publisher_id = owners[item.publisher]
                if item.imprint:
                    series.imprint_id = imprints[series.publisher_id, item.imprint]
                elif not item.brands or series.imprint_id is not None:
                    raise ValueError("The cover brand or imprint changed.")
                saved = _normalized(write.snapshot, item, names, now)
                changed.append(replace(write, snapshot=saved))
            await save_metadata_baselines(session, changed, workflow="reconcile")
    return len(writes)
