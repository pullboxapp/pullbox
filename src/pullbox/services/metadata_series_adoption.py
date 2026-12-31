"""Server-fetched source metadata adoption; never accepts browser metadata."""

import asyncio
import hashlib
import json
from copy import copy
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

import structlog
from sqlalchemy import select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.exceptions import ValidationError
from pullbox.core.issue_numbers import parse_issue_number_text
from pullbox.core.metadata_identity import (
    ExactIdentityEvidence,
    ExternalIdentityRef,
    IdentityEvidenceKind,
    IdentityNamespace,
    MetadataEntityKind,
    MetadataSource,
)
from pullbox.core.metadata_identity_events import IdentityEventEvidence, IdentityEventRequest
from pullbox.core.metadata_identity_state import (
    IdentityVerificationAction,
    IdentityVerificationState,
)
from pullbox.core.naming import classify_series_type
from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.series import IssueCatalogState, SeriesStatus, SeriesType
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    field_domain,
)
from pullbox.schemas.metadata_sources import (
    CatalogExcludedIssue,
    ProviderIssueRead,
    ProviderSeriesRead,
    SourceStatus,
)
from pullbox.services.add_publication import add_naming, matching_book, verified_gcd_books
from pullbox.services.metadata_assembly import assemble_metadata
from pullbox.services.metadata_baselines import (
    MetadataBaselineWrite,
    load_metadata_baseline,
    save_metadata_baselines,
)
from pullbox.services.metadata_catalog_checkpoints import (
    CatalogCheckpointConflictError,
    save_full_catalog_checkpoint,
)
from pullbox.services.metadata_credits import write_issue_credits
from pullbox.services.metadata_discovery import MetadataSourceError, MetadataSourceRegistry
from pullbox.services.metadata_identity_attachment import attach_verified_identities
from pullbox.services.metadata_identity_review import record_identity_observation
from pullbox.services.metadata_imprints import ensure_imprints, series_labels
from pullbox.services.metadata_provider_pages import remember_metron_series_page
from pullbox.services.metadata_series_artwork import with_representative_cover
from pullbox.services.metadata_service import MetadataService, classify_issue_metadata
from pullbox.services.metadata_source_reads import source_id
from pullbox.services.metadata_sources import read_source_policies
from pullbox.services.metadata_writer_identity import metadata_write_scope
from pullbox.services.publication_classification import record_issue, record_series
from pullbox.services.publisher_relationships import normalize_new_series

logger = structlog.get_logger(__name__)

if TYPE_CHECKING:
    from pullbox.services.series_service import SeriesFolderCreationResult


def _metadata_label(source: MetadataSource) -> str:
    # Existing refresh precedence depends on these legacy ComicVine labels.
    return {
        MetadataSource.COMICVINE_API: "comicvine",
        MetadataSource.COMICVINE_LOCAL: "pullbox_catalog",
    }.get(source, source.value)


class SeriesAdoptionError(ValueError):
    """A complete, consistent source catalog could not be adopted safely."""

    def __init__(
        self,
        message: str,
        *,
        status: SourceStatus | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after_seconds = retry_after_seconds


class SeriesCatalogCountError(SeriesAdoptionError):
    """Inconsistent counts make this source unusable, not an identity conflict."""


@dataclass(frozen=True)
class SourceIssueBatch:
    source: MetadataSource
    series_external_id: str
    issues: tuple[ProviderIssueRead, ...]
    source_revision: int
    metron_parents: tuple[ExternalIdentityRef, ...] = ()


@dataclass(frozen=True)
class SourceSeriesBundle:
    series: ProviderSeriesRead
    issues: tuple[ProviderIssueRead, ...]
    source_revision: int
    catalog_total: int
    catalog_started_at: datetime | None = None
    excluded_issues: tuple[ProviderIssueRead, ...] = ()
    # Linking/refresh projection of a verified standalone [nn] onto the library's #1.
    uses_library_number: bool = False
    # GCD API pages exclude variants. None means their UPCs have not been checked.
    gcd_variant_upcs: tuple[str, ...] | None = None


@dataclass(frozen=True)
class SeriesAdoptionResult:
    series: Series
    created: bool
    snapshot: MetadataSnapshot | None = None
    issue_snapshots: tuple[MetadataSnapshot, ...] = ()
    created_folder: "SeriesFolderCreationResult | None" = None


async def fetch_source_series_bundle(
    registry: MetadataSourceRegistry,
    source: MetadataSource,
    external_id: str,
    *,
    source_revision: int,
    max_issues: int = 10000,
    timeout: float = 120,
    profile: ProviderSeriesRead | None = None,
    for_add: bool = False,
) -> SourceSeriesBundle:
    identifier = source_id(source, MetadataEntityKind.SERIES, external_id)
    runtime = registry.runtime.get(source)
    if runtime is None or runtime.policy.revision != source_revision:
        raise SeriesAdoptionError("Metadata source settings changed. Preview the series again.")
    if type(max_issues) is not int or not 1 <= max_issues <= 10000 or not 0 < timeout <= 120:
        raise ValueError("Invalid adoption resource limits")
    if registry.revalidate_reads and registry.read_cache is not None:
        # A coalesced response may have started before this fetch. Preserve the
        # caller's cache and concurrency budget but read this full catalog live.
        registry = copy(registry)
        registry.read_cache = None
    # Cached pages without revalidation cannot establish a new modification floor.
    started_at = (
        datetime.now(UTC) if registry.read_cache is None or registry.revalidate_reads else None
    )
    try:
        async with asyncio.timeout(timeout):
            if profile is None:
                result_profile = await registry.series(source, identifier)
                if result_profile.status is not SourceStatus.OK or result_profile.data is None:
                    raise SeriesAdoptionError(
                        f"Could not read the series: {result_profile.status.value}.",
                        status=result_profile.status,
                        retry_after_seconds=result_profile.retry_after_seconds,
                    )
                profile = result_profile.data
            if (
                profile.source is not source
                or profile.identity_namespace is not source.identity_namespace
                or profile.external_id != identifier
            ):
                raise SeriesAdoptionError(
                    "The series profile belongs to a different source identity."
                )
            issues: list[ProviderIssueRead] = []
            seen: set[str] = set()
            page = 1
            total: int | None = None
            while True:
                result = await registry.issues(source, identifier, page=page)
                if result.status is not SourceStatus.OK or result.data is None:
                    raise SeriesAdoptionError(
                        f"Could not finish the issue catalog: {result.status.value}. "
                        "Retry the add.",
                        status=result.status,
                        retry_after_seconds=result.retry_after_seconds,
                    )
                current = result.data
                if total is None:
                    total = current.total
                # Summary counts can lag; completeness comes from the paginated catalog.
                if current.total != total:
                    raise SeriesCatalogCountError(
                        "The provider catalog count changed. Retry the add."
                    )
                if total > max_issues:
                    raise SeriesAdoptionError(
                        "The issue catalog exceeds the interactive add limit."
                    )
                if page == 1:
                    profile = with_representative_cover(profile, current.results)
                for issue in current.results:
                    if source in {MetadataSource.COMICVINE_LOCAL, MetadataSource.GCD_LOCAL} and (
                        profile.source_updated_at is None
                        or issue.source_updated_at != profile.source_updated_at
                    ):
                        raise SeriesAdoptionError("The local catalog changed. Retry the add.")
                    if issue.external_id in seen:
                        raise SeriesAdoptionError(
                            "The issue catalog repeats an identity. Retry the add."
                        )
                    seen.add(issue.external_id)
                    issues.append(issue)
                if current.next_page is None:
                    if len(issues) != total:
                        raise SeriesAdoptionError("The issue catalog is incomplete. Retry the add.")
                    if profile.issue_count is not None and profile.issue_count != total:
                        logger.info(
                            "metadata_series_summary_count_disagreement",
                            source=source.value,
                            external_id=identifier,
                            summary_count=profile.issue_count,
                            catalog_count=total,
                        )
                    bundle = SourceSeriesBundle(
                        profile, tuple(issues), source_revision, total, started_at
                    )
                    if for_add and source is MetadataSource.GCD_LOCAL and _single_nn(bundle):
                        return await _local_book(registry, bundle)
                    return bundle
                page = current.next_page
    except TimeoutError as exc:
        raise SeriesAdoptionError(
            "The issue catalog request timed out. Retry the add.", status=SourceStatus.TIMEOUT
        ) from exc


def _single_nn(bundle: SourceSeriesBundle) -> bool:
    return (
        bundle.series.source in (MetadataSource.GCD_LOCAL, MetadataSource.GCD_API_V2)
        and bundle.catalog_total == 1
        and len(bundle.issues) == 1
        and not bundle.excluded_issues
        and bundle.issues[0].issue_number_text == "[nn]"
    )


async def _local_book(
    registry: MetadataSourceRegistry, bundle: SourceSeriesBundle
) -> SourceSeriesBundle:
    from pullbox.providers.metadata.gcd_local import GcdLocalSource
    from pullbox.services.series_issue_linking import project_standalone

    profile = bundle.series
    runtime = registry.runtime[profile.source]
    if runtime.gcd_snapshot is None or not profile.year_start or profile.issue_count != 1:
        return bundle
    catalog = GcdLocalSource(runtime.gcd_snapshot)
    try:
        found = await catalog.standalone_edition(profile.external_id, require_single_printing=True)
    except (OSError, ValueError, MetadataSourceError):
        return bundle
    if found is None:
        return bundle
    parent, base = found
    if (
        parent.external_id != profile.external_id
        or parent.year_start != profile.year_start
        or parent.year_end not in (None, profile.year_start)
        or parent.publication_choices.get("year_start_uncertain")
        or parent.publication_choices.get("year_end_uncertain")
        or base.external_id != bundle.issues[0].external_id
        or base.series_external_id != profile.external_id
        or base.source_updated_at != profile.source_updated_at
    ):
        return bundle
    return project_standalone(bundle)


async def _number_for_add(session: AsyncSession, bundle: SourceSeriesBundle) -> SourceSeriesBundle:
    from pullbox.services.gcd_edition_fallback import verify_api_edition
    from pullbox.services.series_issue_linking import project_standalone

    parent, member = bundle.series, bundle.issues[0]
    existing = await verified_gcd_books(session, [(parent.external_id, member.external_id)])
    if not existing:
        if parent.source is not MetadataSource.GCD_API_V2 or not parent.year_start:
            raise SeriesAdoptionError(
                "GCD could not verify a standalone edition. Review the series and printing."
            )
        try:
            verify_api_edition(parent, member.model_copy(), parent.year_start, member.store_date)
        except ValueError as exc:
            raise SeriesAdoptionError(
                "GCD lists this issue as unnumbered [nn]. Check the standalone edition "
                "and printing before adding it."
            ) from exc
    return project_standalone(bundle)


async def adopt_source_series_bundle(
    session: AsyncSession,
    bundle: SourceSeriesBundle,
    *,
    monitored: bool = False,
    expected_existing_series_id: int | None = None,
) -> SeriesAdoptionResult:
    """Persist a server-owned bundle, leaving transactions and side effects to the caller.

    Add is not refresh: an existing exact owner keeps its metadata, issue catalog,
    monitoring and files. Only explicit Metron issue mappings with a verified
    corresponding parent are eligible for automatic attachment.
    """
    try:
        async with metadata_write_scope(session):
            config = await session.scalar(
                select(MetadataSourceConfig)
                .where(MetadataSourceConfig.source == bundle.series.source.value)
                .with_for_update(read=True)
                .execution_options(populate_existing=True)
            )
            if config is None or not config.enabled or config.revision != bundle.source_revision:
                raise SeriesAdoptionError(
                    "Metadata source settings changed. Preview the series again."
                )
            if _single_nn(bundle):
                bundle = await _number_for_add(session, bundle)
            numbers = _validate_bundle(bundle)
            return await _adopt(
                session,
                bundle,
                numbers,
                monitored=monitored,
                expected_existing_series_id=expected_existing_series_id,
            )
    except CatalogCheckpointConflictError as exc:
        raise SeriesAdoptionError(
            "Catalog progress could not be saved safely. Preview the series again."
        ) from exc
    except (ValidationError, IntegrityError) as exc:
        raise SeriesAdoptionError(
            "Metadata identity conflicts with an existing match. Review the match before retrying."
        ) from exc


def _identities(
    metadata: ProviderSeriesRead | ProviderIssueRead, kind: MetadataEntityKind
) -> tuple[ExternalIdentityRef, ...]:
    native = ExternalIdentityRef(metadata.source.identity_namespace, kind, metadata.external_id)
    if (
        native.namespace != metadata.identity_namespace
        or native.external_id != metadata.external_id
    ):
        raise SeriesAdoptionError("Metadata does not match the selected source identity.")
    identities = {native.namespace: native}
    for crosswalk in metadata.cross_identities:
        if crosswalk.entity_kind is not kind or (
            crosswalk.namespace in identities and identities[crosswalk.namespace] != crosswalk
        ):
            raise SeriesAdoptionError(
                "Provider identities disagree. Review the match before retrying."
            )
        identities[crosswalk.namespace] = crosswalk
    for identity in identities.values():
        if identity.namespace is IdentityNamespace.COMICVINE and int(identity.external_id) >= 2**63:
            raise SeriesAdoptionError("ComicVine identity exceeds the supported range.")
    return tuple(identities.values())


def _validate_bundle(bundle: SourceSeriesBundle) -> list[tuple[float, str]]:
    profile = bundle.series
    _identities(profile, MetadataEntityKind.SERIES)
    catalog = (*bundle.issues, *bundle.excluded_issues)
    if (
        not profile.title.strip()
        or len(profile.title) > 500
        or len(catalog) > 10000
        or type(bundle.catalog_total) is not int
        or bundle.catalog_total != len(catalog)
    ):
        raise SeriesAdoptionError("The series profile or issue catalog is incomplete.")
    if bundle.excluded_issues:
        if profile.source is not MetadataSource.GCD_LOCAL or not bundle.issues:
            raise SeriesAdoptionError("This catalog cannot be added with exclusions.")
        for issue in bundle.excluded_issues:
            try:
                parse_issue_number_text(issue.issue_number_text)
            except ValueError:
                continue
            raise SeriesAdoptionError("Supported issues cannot be omitted by catalog review.")
        _validate_issue_batch(
            SourceIssueBatch(profile.source, profile.external_id, catalog, bundle.source_revision),
            allow_unsupported=True,
        )
    return _validate_issue_batch(
        SourceIssueBatch(profile.source, profile.external_id, bundle.issues, bundle.source_revision)
    )


def _validate_issue_batch(
    batch: SourceIssueBatch, *, allow_unsupported: bool = False
) -> list[tuple[float, str]]:
    if (
        type(batch.source_revision) is not int
        or batch.source_revision <= 0
        or len(batch.issues) > 10000
    ):
        raise SeriesAdoptionError("Invalid catalog revision or issue batch size.")
    numbers = []
    seen_numbers: set[str] = set()
    seen_ids: set[ExternalIdentityRef] = set()
    for issue in batch.issues:
        if issue.source is not batch.source or issue.series_external_id != batch.series_external_id:
            raise SeriesAdoptionError("An issue belongs to a different source or series.")
        for identity in _identities(issue, MetadataEntityKind.ISSUE):
            if identity in seen_ids:
                raise SeriesAdoptionError("The issue catalog repeats an identity.")
            seen_ids.add(identity)
        try:
            number = parse_issue_number_text(issue.issue_number_text)
        except ValueError as exc:
            if allow_unsupported and batch.source is MetadataSource.GCD_LOCAL:
                continue
            raise SeriesAdoptionError(
                "This catalog contains an unsupported issue designation; no issues were added."
            ) from exc
        if number[1] in seen_numbers:
            raise SeriesAdoptionError(
                "Multiple provider issues use the same designation. Review the catalog."
            )
        seen_numbers.add(number[1])
        numbers.append(number)
    return numbers


def _request(
    bundle: SourceSeriesBundle | SourceIssueBatch,
    metadata: ProviderSeriesRead | ProviderIssueRead,
    identity: ExternalIdentityRef,
    local_id: int,
    *,
    observation: bool = False,
) -> IdentityEventRequest:
    native = ExternalIdentityRef(
        metadata.identity_namespace, identity.entity_kind, metadata.external_id
    )
    # Content digest for evidence/retry identity, never an authentication token.
    revision = hashlib.sha256(
        json.dumps(
            {
                "source_revision": bundle.source_revision,
                "metadata": metadata.model_dump(mode="json"),
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()
    parent = (
        ExternalIdentityRef(
            metadata.identity_namespace, MetadataEntityKind.SERIES, metadata.series_external_id
        )
        if isinstance(metadata, ProviderIssueRead) and identity == native
        else None
    )
    if (
        not observation
        and isinstance(metadata, ProviderIssueRead)
        and identity != native
        and metadata.source is MetadataSource.METRON_API
    ):
        parents = (
            bundle.series.cross_identities
            if isinstance(bundle, SourceSeriesBundle)
            else bundle.metron_parents
        )
        parent = next((ref for ref in parents if ref.namespace == identity.namespace), None)
    return IdentityEventRequest(
        UUID(hex=revision[:32]),
        local_id,
        IdentityVerificationAction.OBSERVE if observation else IdentityVerificationAction.VERIFY,
        IdentityEventEvidence(
            ExactIdentityEvidence(
                identity,
                IdentityEvidenceKind.PROVIDER_RESULT
                if identity == native
                else IdentityEvidenceKind.PROVIDER_CROSSWALK,
                metadata.source,
            ),
            revision,
            source_identity=native,
            parent_identity=parent,
        ),
    )


async def _series_owner(
    session: AsyncSession, identities: tuple[ExternalIdentityRef, ...], *, lock: bool = True
) -> Series | None:
    owners = set(
        await session.scalars(
            select(SeriesExternalIdentity.series_id).where(
                tuple_(
                    SeriesExternalIdentity.identity_namespace, SeriesExternalIdentity.external_id
                ).in_([(identity.namespace, identity.external_id) for identity in identities])
            )
        )
    )
    cv = next((item for item in identities if item.namespace is IdentityNamespace.COMICVINE), None)
    if cv is not None:
        owners.update(
            await session.scalars(
                select(Series.id).where(Series.comicvine_id == int(cv.external_id))
            )
        )
    if len(owners) > 1:
        raise SeriesAdoptionError(
            "Provider identities belong to different library series. Review the match."
        )
    if not owners:
        return None
    query = select(Series).where(Series.id == next(iter(owners)))
    return await session.scalar(query.with_for_update() if lock else query)


async def _require_unowned_issues(
    session: AsyncSession, bundle: SourceSeriesBundle | SourceIssueBatch
) -> None:
    identities = [
        identity
        for issue in bundle.issues
        for identity in _identities(issue, MetadataEntityKind.ISSUE)
    ]
    for offset in range(0, len(identities), 200):
        batch = identities[offset : offset + 200]
        owner = await session.scalar(
            select(IssueExternalIdentity.issue_id)
            .where(
                tuple_(
                    IssueExternalIdentity.identity_namespace, IssueExternalIdentity.external_id
                ).in_([(identity.namespace, identity.external_id) for identity in batch])
            )
            .limit(1)
        )
        cv_ids = [
            int(item.external_id) for item in batch if item.namespace is IdentityNamespace.COMICVINE
        ]
        legacy = (
            await session.scalar(select(Issue.id).where(Issue.comicvine_id.in_(cv_ids)).limit(1))
            if cv_ids
            else None
        )
        if owner is not None or legacy is not None:
            raise SeriesAdoptionError(
                "An issue already belongs to another library series. Review the match."
            )


async def _adopt(
    session: AsyncSession,
    bundle: SourceSeriesBundle,
    numbers: list[tuple[float, str]],
    *,
    monitored: bool,
    expected_existing_series_id: int | None,
) -> SeriesAdoptionResult:
    profile = bundle.series
    identities = _identities(profile, MetadataEntityKind.SERIES)
    series = await _series_owner(session, identities)
    if series is not None and bundle.uses_library_number:
        member = bundle.issues[0].external_id
        books = await verified_gcd_books(session, [(profile.external_id, member)])
        if member not in books or books[member].series_id != series.id:
            raise SeriesAdoptionError(
                "This GCD series is in your library, but the unnumbered issue does not "
                "have the same verified link. Open the issue and use Link provider to review it."
            )
    if expected_existing_series_id is not None:
        message = "The library match changed. Close the preview and search again."
        if series is None or series.id != expected_existing_series_id:
            raise SeriesAdoptionError(message)
        native = await session.scalar(
            select(SeriesExternalIdentity)
            .where(
                SeriesExternalIdentity.series_id == series.id,
                SeriesExternalIdentity.identity_namespace == profile.identity_namespace,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if native is not None:
            if (
                native.external_id != profile.external_id
                or native.verification_state is not IdentityVerificationState.VERIFIED
            ):
                raise SeriesAdoptionError(message)
        elif (
            profile.identity_namespace is not IdentityNamespace.COMICVINE
            or str(series.comicvine_id) != profile.external_id
        ):
            raise SeriesAdoptionError(message)
    created = series is None
    snapshot = None
    issue_snapshots: tuple[MetadataSnapshot, ...] = ()
    if series is None:
        await _require_unowned_issues(session, bundle)
        if bundle.catalog_total == 1 and await matching_book(
            session, profile.title, profile.year_start, add_naming(profile).facts.binding
        ):
            raise SeriesAdoptionError(
                "A book with this title, year and binding is already in your library. "
                "Use Link provider on that series to review the edition."
            )
        policies = await read_source_policies(session)
        now = datetime.now(UTC)
        eligible = {profile.identity_namespace}
        if profile.source is MetadataSource.METRON_API:
            eligible.update(
                ref.namespace
                for ref in identities
                if ref.namespace in {IdentityNamespace.COMICVINE, IdentityNamespace.GCD}
            )
        try:
            snapshot = assemble_metadata(
                MetadataEntityKind.SERIES, identities, [profile], policies, now=now
            )
            issue_snapshots = tuple(
                assemble_metadata(
                    MetadataEntityKind.ISSUE,
                    [
                        ref
                        for ref in _identities(metadata, MetadataEntityKind.ISSUE)
                        if ref.namespace in eligible
                    ],
                    [metadata.model_copy(update={"issue_number_text": text})],
                    policies,
                    now=now,
                    parent_identities=identities,
                )
                for metadata, (_, text) in zip(bundle.issues, numbers, strict=True)
            )
        except ValueError as exc:
            raise SeriesAdoptionError("The source metadata cannot be assembled safely.") from exc
        original_publisher = snapshot.values.publisher
        snapshot = await normalize_new_series(session, snapshot, policies, now)
        values = snapshot.values
        publisher_id = None
        if values.publisher:
            owner, imprint = await series_labels(
                session,
                values.publisher,
                values.imprint,
                create=True,
                comicvine_id=profile.publisher_comicvine_id
                if profile.source is MetadataSource.COMICVINE_API
                and values.publisher == original_publisher
                else None,
            )
            publisher_id = owner.id
            values = values.model_copy(update={"publisher": owner.name, "imprint": imprint})
            snapshot = snapshot.model_copy(update={"values": values})
        series = Series(
            title=values.title,
            sort_title=values.sort_title or values.title,
            year_start=values.year_start,
            year_end=values.year_end,
            description=values.description,
            cover_url=values.image_url,
            status=SeriesStatus(profile.status)
            if profile.status is not None and profile.status in SeriesStatus
            else SeriesStatus.UNKNOWN,
            series_type=SeriesType(profile.series_type)
            if profile.series_type is not None and profile.series_type in SeriesType
            else SeriesType(
                classify_series_type(
                    profile.title,
                    description=profile.description,
                    issue_count=bundle.catalog_total,
                    year_start=profile.year_start,
                )
            ),
            issue_count=len(bundle.issues),
            catalog_exclusions=[
                CatalogExcludedIssue(
                    source=MetadataSource.GCD_LOCAL,
                    series_external_id=issue.series_external_id,
                    external_id=issue.external_id,
                    issue_number_text=issue.issue_number_text,
                ).model_dump(mode="json")
                for issue in bundle.excluded_issues
            ],
            monitored=monitored,
            publisher_id=publisher_id,
            metadata_source=_metadata_label(profile.source),
            metadata_last_refreshed=profile.source_updated_at or now,
            issue_catalog_state=IssueCatalogState.COMPLETE,
            issue_catalog_last_synced_at=now,
            issue_catalog_last_checked_at=now,
            comicvine_url=profile.resource_url
            if profile.identity_namespace is IdentityNamespace.COMICVINE
            else None,
        )
        if publisher_id and values.imprint:
            pair = (publisher_id, values.imprint)
            series.imprint_id = (await ensure_imprints(session, {pair}))[pair]
        session.add(series)
        await session.flush()
    await attach_verified_identities(
        session,
        [_request(bundle, profile, identity, series.id) for identity in identities],
        require_current_ownership=True,
    )
    await session.refresh(series, attribute_names=["comicvine_id"])
    await record_series(session, series.id, [profile])
    if not created:
        logger.info(
            "metadata_series_add_existing", series_id=series.id, source=profile.source.value
        )
        return SeriesAdoptionResult(series, False)
    await remember_metron_series_page(session, series.id, profile)
    for offset in range(0, len(bundle.issues), 200):
        members = []
        for metadata, (number, text), issue_snapshot in zip(
            bundle.issues[offset : offset + 200],
            numbers[offset : offset + 200],
            issue_snapshots[offset : offset + 200],
            strict=True,
        ):
            issue_values = issue_snapshot.values
            issue = Issue(
                series_id=series.id,
                issue_number=number,
                issue_number_text=text,
                title=issue_values.title,
                description=issue_values.description,
                release_date=issue_values.cover_date,
                store_date=issue_values.store_date,
                cover_url=issue_values.image_url,
                page_count=issue_values.page_count,
                status=IssueStatus.WANTED if monitored else IssueStatus.SKIPPED,
                metadata_source=_metadata_label(metadata.source),
                issue_type=classify_issue_metadata(series.series_type, metadata.title)[1],
                comicvine_url=metadata.resource_url
                if metadata.identity_namespace is IdentityNamespace.COMICVINE
                else None,
            )
            session.add(issue)
            members.append((issue, metadata))
        await session.flush()
        await attach_verified_identities(
            session,
            [
                _request(bundle, metadata, ref, issue.id)
                for (issue, metadata), item in zip(
                    members, issue_snapshots[offset : offset + 200], strict=True
                )
                for ref in item.identities
            ],
            require_current_ownership=True,
        )
        from pullbox.services.character_registry import index_issue_cast
        from pullbox.services.issue_reference_pages import remember_metron_pages

        await remember_metron_pages(session, ((issue.id, metadata) for issue, metadata in members))
        for (issue, metadata), item in zip(
            members, issue_snapshots[offset : offset + 200], strict=True
        ):
            await index_issue_cast(session, issue.id, metadata)
            await record_issue(session, issue.id, metadata)
            for crosswalk in item.observed_identities:
                await record_identity_observation(
                    session, _request(bundle, metadata, crosswalk, issue.id, observation=True)
                )
        await write_issue_credits(
            session,
            {
                issue.id: item.values.credits
                for (issue, _), item in zip(
                    members, issue_snapshots[offset : offset + 200], strict=True
                )
            },
        )
        await save_metadata_baselines(
            session,
            [
                MetadataBaselineWrite(issue.id, issue_snapshot)
                for (issue, _), issue_snapshot in zip(
                    members, issue_snapshots[offset : offset + 200], strict=True
                )
            ],
            workflow="add",
        )
    await session.flush()
    if profile.status is None:
        await MetadataService.infer_series_status(session, series)
    if snapshot is not None:
        snapshot = await persist_adoption_series_baseline(session, series, snapshot)
    if bundle.catalog_started_at is not None:
        claim = await session.scalar(
            select(SeriesExternalIdentity).where(
                SeriesExternalIdentity.series_id == series.id,
                SeriesExternalIdentity.identity_namespace == profile.identity_namespace,
            )
        )
        assert claim is not None
        await save_full_catalog_checkpoint(
            session,
            series.id,
            source=profile.source,
            source_revision=bundle.source_revision,
            identity_revision=claim.revision,
            external_id=profile.external_id,
            started_at=bundle.catalog_started_at,
            source_updated_at=profile.source_updated_at,
        )
    logger.info(
        "metadata_series_added",
        series_id=series.id,
        source=profile.source.value,
        issue_count=len(bundle.issues),
    )
    return SeriesAdoptionResult(series, True, snapshot, issue_snapshots)


async def persist_adoption_series_baseline(
    session: AsyncSession, series: Series, snapshot: MetadataSnapshot
) -> MetadataSnapshot:
    """Record Add's inferred defaults, not invented provider data or user edits."""
    series.volume = snapshot.values.volume
    series.volume_count = snapshot.values.volume_count
    series.language = snapshot.values.language
    snapshot = with_series_defaults(series, snapshot)
    saved = await load_metadata_baseline(session, MetadataEntityKind.SERIES, series.id)
    if saved is None or saved.snapshot != snapshot:
        await save_metadata_baselines(
            session,
            [MetadataBaselineWrite(series.id, snapshot, saved.revision if saved else 0)],
            workflow="add",
        )
    return snapshot


def with_series_defaults(series: Series, snapshot: MetadataSnapshot) -> MetadataSnapshot:
    """Use the finalized catalog, classification and lifecycle, not a provider guess."""
    values = snapshot.values.model_dump()
    origins = {origin.field: origin for origin in snapshot.origins}
    now = datetime.now(UTC)
    derived = {
        "sort_title": FieldOrigin(
            field="sort_title",
            domain=field_domain(MetadataEntityKind.SERIES, "sort_title"),
            observed_at=now,
            derivation="normalization",
        ),
        "series_type": FieldOrigin(
            field="series_type",
            domain=field_domain(MetadataEntityKind.SERIES, "series_type"),
            observed_at=now,
            derivation="classification",
        ),
        "status": FieldOrigin(
            field="status",
            domain=field_domain(MetadataEntityKind.SERIES, "status"),
            observed_at=now,
            derivation="lifecycle",
        ),
        "year_end": FieldOrigin(
            field="year_end",
            domain=field_domain(MetadataEntityKind.SERIES, "year_end"),
            observed_at=now,
            derivation="lifecycle",
        ),
        "issue_count": FieldOrigin(
            field="issue_count",
            domain=field_domain(MetadataEntityKind.SERIES, "issue_count"),
            observed_at=now,
            derivation="catalog",
        ),
    }
    actual = {
        "sort_title": series.sort_title,
        "series_type": series.series_type.value,
        "status": series.status.value,
        "year_end": series.year_end,
        "issue_count": series.issue_count,
    }
    for field, value in actual.items():
        if values[field] != value:
            values[field] = value
            origins[field] = derived[field]
    return MetadataSnapshot.model_validate(
        {
            **snapshot.model_dump(),
            "values": MetadataValues.model_validate(values),
            "origins": tuple(origins.values()),
        }
    )
