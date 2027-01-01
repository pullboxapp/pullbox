"""Explicit catalog-only adoption for the experimental LOCG reader."""

import asyncio
import hashlib
import hmac
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import batched
from uuid import uuid4

import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.events import SeriesAdded, get_event_bus
from pullbox.core.exceptions import ValidationError
from pullbox.core.library_naming import build_series_relative_path
from pullbox.core.library_policy import (
    load_effective_library_ingest_policy,
    load_search_on_add_default,
)
from pullbox.core.metadata_identity import (
    ExactIdentityEvidence,
    ExternalIdentityRef,
    IdentityEvidenceKind,
    IdentityNamespace,
    MetadataEntityKind,
)
from pullbox.core.metadata_identity_events import (
    IdentityEventActor,
    IdentityEventEvidence,
    IdentityEventRequest,
    IdentityEvidenceLocator,
    IdentityEvidenceRecordKind,
    prepare_identity_event,
)
from pullbox.core.metadata_identity_state import (
    IdentityReviewRequiredError,
    IdentityVerificationAction,
    IdentityVerificationState,
)
from pullbox.core.naming import classify_series_type
from pullbox.core.naming_fields import NamingMetadata
from pullbox.core.publication import normalize
from pullbox.core.type_semantics import canonical_issue_type_for_series_type
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryRoot
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueIdentityEvent,
    SeriesExternalIdentity,
)
from pullbox.models.publisher import Publisher
from pullbox.models.series import IssueCatalogState, Series, SeriesStatus, SeriesType
from pullbox.models.user import User
from pullbox.providers.metadata.locg import CatalogPreviewError, CatalogSelection, LocgDiscovery
from pullbox.schemas.metadata_snapshot import MetadataSnapshot, MetadataValues
from pullbox.services.add_publication import folder_facts, matching_book
from pullbox.services.cover_cache_service import cache_added_series_thumbnail
from pullbox.services.library_root_management import available_add_series_roots
from pullbox.services.locg_addresses import remember_addresses
from pullbox.services.locg_editions import EDITION_TYPES, remember_volumes, volume_type
from pullbox.services.locg_refresh import supplement
from pullbox.services.locg_series_editor import profile_values, remember_selection
from pullbox.services.metadata_baselines import (
    MetadataBaselineConflictError,
    MetadataBaselineWrite,
    save_metadata_baselines,
)
from pullbox.services.metadata_identity_attachment import (
    IdentityAttachmentConflictError,
    attach_verified_identities,
    confirm_locg_catalog,
)
from pullbox.services.metadata_imprints import ensure_imprints
from pullbox.services.metadata_series_adoption import persist_adoption_series_baseline
from pullbox.services.metadata_service import MetadataService, classify_issue_metadata
from pullbox.services.publication_classification import record_locg_issue
from pullbox.services.publisher_registry import resolve_publisher
from pullbox.services.series_service import SeriesService, rollback_series_folder_creation


@dataclass(frozen=True, slots=True)
class WatchedAdd:
    id: int
    root_id: int
    claim: Callable[[int], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class LocgAddPlan:
    token: str
    root_id: int
    root_label: str
    folder: str
    monitored: bool
    collected: bool


def _series(selection: CatalogSelection) -> Series:
    count = len(selection.issues)
    if selection.publication is not None:
        label = selection.publication.format_label
        if (
            not label
            or label not in EDITION_TYPES
            or count != 1
            or selection.issues[0].id != selection.publication.id
        ):
            raise CatalogPreviewError("This edition could not be verified. Search again.")
        kind = EDITION_TYPES[label]
    elif selection.volume_format:
        kind = EDITION_TYPES[selection.volume_format]
    else:
        kind = SeriesType(
            classify_series_type(selection.title, issue_count=count, year_start=selection.year)
        )
    return Series(
        title=selection.title,
        sort_title=selection.title,
        year_start=selection.year,
        series_type=kind,
        issue_count=count,
        status=SeriesStatus.UNKNOWN,
        metadata_source="locg",
    )


async def plan_locg_add(
    session: AsyncSession,
    selection: CatalogSelection,
    user_id: int,
    *,
    watch_root_id: int | None = None,
    root_id: int | None = None,
    monitored: bool | None = None,
) -> LocgAddPlan:
    row = selection.series
    if selection.publication is not None:
        if await session.scalar(
            select(IssueExternalIdentity.id).where(
                IssueExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
                IssueExternalIdentity.external_id == str(selection.publication.id),
            )
        ):
            raise CatalogPreviewError("This LOCG edition is already linked in your library.")
    elif await session.scalar(
        select(SeriesExternalIdentity.id).where(
            SeriesExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
            SeriesExternalIdentity.external_id == str(row.id),
        )
    ):
        raise CatalogPreviewError("This LOCG series is already linked in your library.")
    if await matching_book(
        session,
        selection.title,
        selection.year,
        normalize(title=selection.title).binding if selection.publication else None,
        conservative=True,
    ):
        raise CatalogPreviewError(
            "A series with this title and year is already in your library. "
            "Review it before adding another copy."
        )
    target = watch_root_id if watch_root_id is not None else root_id
    roots = await available_add_series_roots(session, require_default=target is None)
    if target is not None:
        roots = [r for r in roots if r["id"] == target]
    root = await session.get(LibraryRoot, roots[0]["id"]) if roots else None
    if root is None:
        raise CatalogPreviewError(
            "Choose a writable default library root in Media Management before adding this series."
        )
    policy = await load_effective_library_ingest_policy(session, root)
    series = _series(selection)
    owner = await resolve_publisher(session, row.publisher) if row.publisher else None
    if owner:
        series.publisher = Publisher(name=owner.name)
    # Standalone titles describe the issue, not a verified parent-series classification.
    facts = normalize(title=None if selection.publication else row.title)
    folder = build_series_relative_path(
        series,
        policy,
        metadata=NamingMetadata(
            series_ids={"locg": str(row.id)},
            facts=folder_facts(facts, series.series_type),
            fields={"Imprint": (owner.imprint or "") if owner else ""},
        ),
    ).as_posix()
    if monitored is None or watch_root_id is not None:
        monitored = watch_root_id is not None or await load_search_on_add_default(session)
    token = hashlib.sha256(
        json.dumps([selection.revision, user_id, root.id, root.path, folder, monitored]).encode()
    ).hexdigest()
    return LocgAddPlan(
        token,
        root.id,
        f"{root.path} - {root.name}",
        folder,
        monitored,
        collected=bool(selection.volume_format),
    )


def locg_confirmation(
    user_id: int,
    revision: str,
    local_id: int,
    external_id: int,
    parent: ExternalIdentityRef | None = None,
) -> IdentityEventRequest:
    kind = MetadataEntityKind.ISSUE if parent else MetadataEntityKind.SERIES
    record = IdentityEvidenceRecordKind.ISSUE if parent else IdentityEvidenceRecordKind.SERIES
    ref = ExternalIdentityRef(IdentityNamespace.LOCG, kind, str(external_id))
    return IdentityEventRequest(
        uuid4(),
        local_id,
        IdentityVerificationAction.CONFIRM,
        IdentityEventEvidence(
            ExactIdentityEvidence(ref, IdentityEvidenceKind.USER_SELECTION),
            revision,
            locator=IdentityEvidenceLocator(record, local_id),
            parent_identity=parent,
        ),
        actor=IdentityEventActor.USER,
        actor_user_id=user_id,
        review_revision=1,
    )


async def _record_new_edition(
    session: AsyncSession, series: Series, issue: Issue, selection: CatalogSelection, user_id: int
) -> ExternalIdentityRef:
    """Record only a new standalone issue. Its LOCG parent is evidence, not its owner."""
    parent = ExternalIdentityRef(
        IdentityNamespace.LOCG, MetadataEntityKind.SERIES, str(selection.series.id)
    )
    series.parent_series_id = await session.scalar(
        select(SeriesExternalIdentity.series_id).where(
            SeriesExternalIdentity.identity_namespace == parent.namespace,
            SeriesExternalIdentity.external_id == parent.external_id,
            SeriesExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
        )
    )
    # This path creates an issue and its unique claim together. It cannot attach
    # new evidence to an existing library issue or replace an earlier decision.
    session.add(issue)
    await session.flush()
    return await record_edition_identity(session, issue, selection, user_id)


async def record_edition_identity(
    session: AsyncSession, issue: Issue, selection: CatalogSelection, user_id: int
) -> ExternalIdentityRef:
    from pullbox.services.locg_edition_parents import reference
    from pullbox.services.locg_editions import edition_locator, linked_edition

    row = selection.publication
    if not row or row.variant_of or len(selection.issues) != 1 or row.id != selection.issues[0].id:
        raise CatalogPreviewError("Review the exact LOCG edition again.")
    if not await session.scalar(
        select(User.id).where(User.id == user_id, User.is_active.is_(True))
    ):
        raise IdentityReviewRequiredError("An active operator is required")
    parent = ExternalIdentityRef(
        IdentityNamespace.LOCG, MetadataEntityKind.SERIES, str(selection.series.id)
    )
    request = locg_confirmation(
        user_id, selection.revision, issue.id, selection.issues[0].id, parent
    )
    payload = prepare_identity_event(request)
    ref = request.evidence.claim.identity
    now = datetime.now(UTC)
    fields = dict(
        issue_id=issue.id,
        identity_namespace=ref.namespace,
        external_id=ref.external_id,
        verification_state=IdentityVerificationState.VERIFIED,
        evidence_kind=IdentityEvidenceKind.USER_SELECTION,
    )
    link = IssueExternalIdentity(
        **fields,
        evidence_locator=edition_locator(payload.request_json, row, selection.series.publisher),
        resource_url=f"https://leagueofcomicgeeks.com/comic/{row.id}/{row.slug}"
        if row.slug
        else None,
        verified_at=now,
        last_seen_at=now,
    )
    session.add(link)
    session.add(
        IssueIdentityEvent(
            **fields,
            event_key=payload.event_key,
            request_fingerprint=payload.request_fingerprint,
            request_json=payload.request_json,
        )
    )
    await session.flush()
    from pullbox.services.metadata_baseline_links import queue_link_check
    from pullbox.services.variant_registry import synchronize

    edition = await linked_edition(session, issue.series_id)
    if not edition or edition.identity_id != link.id or edition.parent_id != parent.external_id:
        raise CatalogPreviewError("Review the exact LOCG edition again.")
    session.add(reference(edition, selection.series.slug))
    await record_locg_issue(session, link, row)
    await synchronize(session, [issue.id])
    queue_link_check(session, MetadataEntityKind.ISSUE, [issue.id])
    return ref


async def _associate_editions(
    session: AsyncSession, series: Series, selection: CatalogSelection
) -> None:
    """For edition-first adds, require agreement with this run's full base catalog."""
    if not selection.edition_ids:
        return
    rows = await session.execute(
        select(Series, IssueExternalIdentity.evidence_locator)
        .join(Issue, Issue.series_id == Series.id)
        .join(IssueExternalIdentity, IssueExternalIdentity.issue_id == Issue.id)
        .where(
            Series.parent_series_id.is_(None),
            Series.issue_count == 1,
            Series.series_type.in_(EDITION_TYPES.values()),
            Series.metadata_source == "locg",
            IssueExternalIdentity.identity_namespace == IdentityNamespace.LOCG,
            IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
            IssueExternalIdentity.external_id.in_([str(key) for key in selection.edition_ids]),
        )
        .with_for_update()
    )
    for child, evidence in rows:
        try:
            saved = json.loads(evidence or "{}")
        except ValueError:
            continue
        if isinstance(saved, dict) and saved.get("parent_identity") == {
            "namespace": "locg",
            "entity_kind": "series",
            "external_id": str(selection.series.id),
        }:
            child.parent_series_id = series.id


async def _save_date_origins(
    session: AsyncSession, issues: list[Issue], selection: CatalogSelection, now: datetime
) -> None:
    """Record only dated catalog rows, after their issue identities are verified."""
    kind = MetadataEntityKind.ISSUE
    dated = (
        (issue, item)
        for issue, item in zip(issues, selection.issues, strict=True)
        if item.store_date is not None
    )
    for group in batched(dated, 200):
        writes = []
        for issue, item in group:
            snapshot = MetadataSnapshot(
                entity_kind=kind,
                identities=(ExternalIdentityRef(IdentityNamespace.LOCG, kind, str(item.id)),),
                values=MetadataValues(issue_number_text=item.text),
            )
            baseline = supplement(snapshot, {"store_date": item.store_date}, now)
            writes.append(MetadataBaselineWrite(issue.id, baseline))
        await save_metadata_baselines(session, writes, workflow="add")


async def _adopt(
    session: AsyncSession,
    selection: CatalogSelection,
    user_id: int,
    plan: LocgAddPlan,
    *,
    watch_id: int | None = None,
) -> tuple[Series, ExternalIdentityRef]:
    series = _series(selection)
    series.monitored = plan.monitored
    owner = None
    if selection.series.publisher:
        owner = await resolve_publisher(session, selection.series.publisher, create=True)
        series.publisher_id = owner.id
        if owner.id and owner.imprint:
            pair = (owner.id, owner.imprint)
            series.imprint_id = (await ensure_imprints(session, {pair}))[pair]
    now = datetime.now(UTC)
    series.metadata_last_refreshed = now
    series.issue_catalog_state = IssueCatalogState.COMPLETE
    series.issue_catalog_last_checked_at = now
    series.issue_catalog_last_synced_at = now
    session.add(series)
    await session.flush()
    issue_type = classify_issue_metadata(series.series_type, None)[1]
    issues = [
        Issue(
            series_id=series.id,
            issue_number=item.number,
            issue_number_text=item.text,
            store_date=item.store_date,
            issue_type=canonical_issue_type_for_series_type(volume_type(item.publication))
            if selection.volume_format and item.publication
            else issue_type,
            metadata_source="locg",
            status=IssueStatus.WANTED if plan.monitored else IssueStatus.SKIPPED,
        )
        for item in selection.issues
    ]
    if selection.publication is not None:
        identity = await _record_new_edition(session, series, issues[0], selection, user_id)
        await _save_date_origins(session, issues, selection, now)
        return series, identity
    session.add_all(issues)
    await session.flush()
    if watch_id is None:
        confirmation = locg_confirmation(
            user_id, selection.revision, series.id, selection.series.id
        )
        parent = confirmation.evidence.claim.identity
        await confirm_locg_catalog(
            session,
            confirmation,
            [
                locg_confirmation(user_id, selection.revision, issue.id, item.id, parent)
                for issue, item in zip(issues, selection.issues, strict=True)
            ],
        )
    else:
        from pullbox.services.locg_issue_linking import catalog_request

        parent = ExternalIdentityRef(
            IdentityNamespace.LOCG, MetadataEntityKind.SERIES, str(selection.series.id)
        )
        verification = IdentityEventRequest(
            uuid4(),
            series.id,
            IdentityVerificationAction.VERIFY,
            IdentityEventEvidence(
                ExactIdentityEvidence(parent, IdentityEvidenceKind.PROVIDER_RESULT),
                selection.revision,
                locator=IdentityEvidenceLocator(IdentityEvidenceRecordKind.RELEASE_WATCH, watch_id),
            ),
        )
        await attach_verified_identities(
            session,
            [
                verification,
                *(
                    catalog_request(selection.series, issue.id, item.id, selection.revision)
                    for issue, item in zip(issues, selection.issues, strict=True)
                ),
            ],
            require_current_ownership=True,
        )
    await _save_date_origins(session, issues, selection, now)
    values = profile_values(selection.series)
    if owner:
        values["publisher"] = owner.name
        if owner.imprint:
            values["imprint"] = owner.imprint
    snapshot = MetadataSnapshot(
        entity_kind=MetadataEntityKind.SERIES, identities=(parent,), values=MetadataValues()
    )
    baseline = supplement(snapshot, values, now)
    series.description = baseline.values.description
    series.year_end = baseline.values.year_end
    series.language = baseline.values.language
    await remember_selection(session, series.id, selection.series)
    await remember_addresses(
        session,
        (
            (issue.id, item.id, item.slug)
            for issue, item in zip(issues, selection.issues, strict=True)
        ),
    )
    if selection.volume_format:
        await remember_volumes(
            session,
            {
                issue.id: item.publication
                for issue, item in zip(issues, selection.issues, strict=True)
                if item.publication
            },
        )
    await MetadataService.classify_and_link_series(
        session, series, preserve_provider_type=bool(selection.volume_format)
    )
    await persist_adoption_series_baseline(session, series, baseline)
    await _associate_editions(session, series, selection)
    return series, parent


@dataclass(frozen=True, slots=True)
class LocgAddResult:
    series_id: int
    sidecar: str | None


async def add_locg_series(
    session: AsyncSession,
    selection: CatalogSelection,
    user_id: int,
    token: str,
    *,
    cover: bytes | None = None,
    reader: LocgDiscovery | None = None,
    before_adopt: Callable[[], Awaitable[None]] | None = None,
    watch: WatchedAdd | None = None,
    create_series_json: bool = False,
    root_id: int | None = None,
    monitored: bool | None = None,
    create_folder: bool = True,
) -> LocgAddResult:
    """Own the transaction and only clean up empty directories created by this add."""
    if not create_folder and (watch or create_series_json):
        raise CatalogPreviewError("This add requires a series folder.")
    folder = None
    try:
        hit = selection.series
        # Confirm the reviewed catalog before spending a request. A book listed
        # under a different parent is not the subject of that parent's profile.
        if reader and hit.slug and not selection.publication:
            async with session.begin():
                preview = await plan_locg_add(
                    session, selection, user_id, root_id=root_id, monitored=monitored
                )
                if not hmac.compare_digest(preview.token, token):
                    raise CatalogPreviewError(
                        "The catalog or destination changed. Retry the preview."
                    )
            try:
                async with asyncio.timeout(55):
                    result = await reader.editor_series(
                        hit.title, str(hit.id), remote=True, revalidate=False, slug=hit.slug
                    )
            except (RuntimeError, OSError, ValueError) as exc:
                structlog.get_logger(__name__).info(
                    "locg_add_profile_skipped", series_id=hit.id, reason=type(exc).__name__
                )
            else:
                if (
                    result
                    and result[1].title.casefold() == hit.title.casefold()
                    and (not hit.year or not result[1].year or hit.year == result[1].year)
                ):
                    selection = replace(
                        selection, series=hit.model_copy(update={"overview": result[1].overview})
                    )
        async with session.begin():
            if before_adopt is not None:
                await before_adopt()
            plan = await plan_locg_add(
                session,
                selection,
                user_id,
                watch_root_id=watch.root_id if watch else None,
                root_id=root_id,
                monitored=monitored,
            )
            if not hmac.compare_digest(plan.token, token):
                raise CatalogPreviewError("The catalog or destination changed. Retry the preview.")
            if watch and (selection.publication or selection.volume_format or not before_adopt):
                raise CatalogPreviewError("The watched series needs confirmation.")
            series, identity = await _adopt(
                session, selection, user_id, plan, watch_id=watch.id if watch else None
            )
            series_id = series.id
            if watch:
                await watch.claim(series_id)
            refreshed_at = series.metadata_last_refreshed
            if create_folder:
                folder = await SeriesService._create_series_folder(
                    session, series, plan.root_id, None, source_identity=identity
                )
            else:
                series.preferred_library_root_id = plan.root_id
    except BaseException as exc:
        if folder is not None:
            rollback_series_folder_creation(folder)
        if isinstance(
            exc,
            (
                IntegrityError,
                IdentityReviewRequiredError,
                IdentityAttachmentConflictError,
                MetadataBaselineConflictError,
            ),
        ):
            raise CatalogPreviewError(
                "A series or issue link conflicts with your library. No issues were added."
            ) from exc
        if isinstance(exc, (ValidationError, OSError)):
            raise CatalogPreviewError(
                "Could not create the series folder. Check the default library root and retry."
            ) from exc
        raise
    sidecar = None
    if create_series_json and watch is None and folder is not None:
        from pullbox.services.series_sidecar import create_initial_sidecar

        edition = identity.entity_kind is MetadataEntityKind.ISSUE
        sidecar = await create_initial_sidecar(
            session,
            series_id,
            folder,
            () if edition else (identity,),
            initial_edition=identity.external_id if edition else None,
        )
        structlog.get_logger(__name__).info(
            "series_add_sidecar_result", series_id=series_id, outcome=sidecar
        )
    if cover and refreshed_at is not None:
        # Artwork is optional. Never report a failed Add after the catalog has committed.
        try:
            await cache_added_series_thumbnail(session, series_id, refreshed_at, cover)
        except Exception as exc:
            structlog.get_logger(__name__).warning(
                "locg_thumbnail_cache_failed", series_id=series_id, kind=type(exc).__name__
            )
    if monitored is not False:
        await get_event_bus().emit(SeriesAdded(series_id=series_id, comicvine_id=None))
    return LocgAddResult(series_id, sidecar)
