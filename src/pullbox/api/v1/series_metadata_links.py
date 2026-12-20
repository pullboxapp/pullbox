"""Operator review of additional identities for an existing series."""

from typing import Annotated

from fastapi import APIRouter, HTTPException, Path, Query, Request
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.api.deps import DbSession, InteractiveOperatorUser, Settings
from pullbox.api.v1 import locg_links
from pullbox.core.exceptions import PullboxError, ValidationError
from pullbox.models.user import User
from pullbox.schemas.issue_unlink import SeriesUnlinkPreview, UnlinkApproval, UnlinkRequest
from pullbox.schemas.metadata_sources import Comparison, SeriesPreviewQuery
from pullbox.schemas.series_metadata_editor import (
    SeriesMetadataEditorApproval,
    SeriesMetadataEditorPreview,
    SeriesMetadataEditorRetry,
    SeriesMetadataEditorReview,
)
from pullbox.schemas.series_metadata_links import (
    SeriesLinkConfirm,
    SeriesLinkPreview,
    SeriesLinkReceipt,
    SeriesLinksRead,
    SeriesSyncAction,
    SeriesSyncStatus,
)
from pullbox.schemas.series_metadata_propagation import (
    PropagationApproval,
    PropagationPlan,
    PropagationRetry,
    PropagationReview,
    SyncSizeRequest,
)
from pullbox.schemas.series_sidecar import (
    SeriesSidecarApproval,
    SeriesSidecarPreview,
    SeriesSidecarWriteRead,
)
from pullbox.services import series_metadata_propagation as propagation
from pullbox.services import series_provider_sync as sync
from pullbox.services.archive_metadata_binding import ArchiveMetadataBindingError
from pullbox.services.issue_unlink_library import UnlinkBlockedError
from pullbox.services.library_mutation_coordination import lock_file_mutation_admission
from pullbox.services.metadata_sync import before_sync
from pullbox.services.metadata_sync_size import STALE, consume_size_review, size_retry_plan
from pullbox.services.series_editor_sources import compare_series_sources
from pullbox.services.series_metadata_editor import (
    PLAN,
    editor_job_details,
    latest_editor_job,
    prepare_series_editor,
    retry_editor_plan,
    save_series_editor,
)
from pullbox.services.series_metadata_links import (
    confirm_series_and_issues,
    confirm_series_link,
    preview_series_link,
    read_series_links,
)
from pullbox.services.series_sidecar import prepare_series_sidecar, write_series_sidecar
from pullbox.services.series_unlink import series_unlink
from pullbox.utilities.models import JobType, UtilityJobItem
from pullbox.utilities.router import _get_manager, _schedule_dispatch

router = APIRouter(prefix="/series", tags=["series"])
LocalId = Annotated[int, Path(gt=0, lt=2**63)]


async def _queue_propagation(
    session: AsyncSession,
    user: User,
    plan: PropagationPlan,
    parent: str | None = None,
    size_item: UtilityJobItem | None = None,
) -> dict[str, object]:
    await lock_file_mutation_admission(session)
    previous = await propagation.latest_job(session, plan.series_id)
    if previous is not None and not previous.is_terminal:
        raise ValueError("This series already has comic metadata work. Wait or cancel it first.")
    name = ("Preview" if plan.mode == "preview" else "Update") + " series comic metadata"
    if plan.size_approval:
        if not previous or previous.id != parent or size_item is None:
            raise ValueError(STALE)
        await consume_size_review(session, size_item)
        scope = "size allowed for this file" if plan.remember_size else "size allowed once"
        name = f"Synchronize series {plan.series_id}: {plan.targets[0].label} ({scope})"
    manager = _get_manager()
    job = await manager.create_job(
        session,
        JobType.FILE_METADATA,
        name,
        {propagation.KEY: plan.model_dump(mode="json")},
        created_by=user.username,
    )
    job.parent_job_id = parent
    await session.commit()
    _schedule_dispatch(manager)
    return {"job_id": job.id, "state": job.state}


@router.post("/{series_id}/metadata-propagation/preview", status_code=202)
async def propagation_preview(
    series_id: LocalId, body: PropagationReview, session: DbSession, user: InteractiveOperatorUser
) -> dict[str, object]:
    try:
        plan = await propagation.preview_plan(session, series_id, body)
        return await _queue_propagation(session, user, plan)
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/{series_id}/metadata-propagation/write", status_code=202)
async def propagation_write(
    series_id: LocalId, body: PropagationApproval, session: DbSession, user: InteractiveOperatorUser
) -> dict[str, object]:
    try:
        plan = await propagation.approved_plan(session, series_id, body.job_id, body.issue_ids)
        return await _queue_propagation(session, user, plan, body.job_id)
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/{series_id}/metadata-propagation/retry", status_code=202)
async def propagation_retry(
    series_id: LocalId, body: PropagationRetry, session: DbSession, user: InteractiveOperatorUser
) -> dict[str, object]:
    try:
        plan = await propagation.approved_plan(session, series_id, body.job_id, None, retry=True)
        return await _queue_propagation(session, user, plan, body.job_id)
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/{series_id}/metadata-propagation/allow-size-once", status_code=202)
async def propagation_allow_size_once(
    series_id: LocalId, body: SyncSizeRequest, session: DbSession, user: InteractiveOperatorUser
) -> dict[str, object]:
    return await _allow_size(series_id, body, session, user, remember=False)


@router.post("/{series_id}/metadata-propagation/allow-size-for-file", status_code=202)
async def propagation_allow_size_for_file(
    series_id: LocalId, body: SyncSizeRequest, session: DbSession, user: InteractiveOperatorUser
) -> dict[str, object]:
    return await _allow_size(series_id, body, session, user, remember=True)


async def _allow_size(
    series_id: int, body: SyncSizeRequest, session: AsyncSession, user: User, *, remember: bool
) -> dict[str, object]:
    try:
        plan, item = await size_retry_plan(session, series_id, body, remember=remember)
        return await _queue_propagation(session, user, plan, body.job_id, item)
    except (ValueError, ValidationError):
        raise HTTPException(409, STALE) from None


@router.get("/{series_id}/metadata-propagation/job")
async def propagation_job(
    series_id: LocalId,
    session: DbSession,
    _user: InteractiveOperatorUser,
    page: Annotated[int, Query(ge=1, le=500)] = 1,
) -> dict[str, object]:
    from pullbox.api.v1.issue_metadata_links import file_job_status

    job = await propagation.latest_job(session, series_id)
    if job is None:
        return {"job": None}
    return {
        **await file_job_status(session, job),
        **await propagation.job_details(session, job, page),
    }


@router.get("/{series_id}/metadata-editor/sources")
async def editor_sources(
    series_id: LocalId,
    request: Request,
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
) -> Comparison:
    try:
        return await compare_series_sources(
            session,
            series_id,
            remote=False,
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
            locg=locg_links.get_discovery(request),
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/{series_id}/metadata-editor/sources")
async def fetch_editor_sources(
    series_id: LocalId,
    request: Request,
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
) -> Comparison:
    try:
        return await compare_series_sources(
            session,
            series_id,
            remote=True,
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
            locg=locg_links.get_discovery(request),
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/{series_id}/metadata-editor/preview", response_model=SeriesMetadataEditorPreview)
async def editor_preview(
    series_id: LocalId,
    body: SeriesMetadataEditorReview,
    session: DbSession,
    _user: InteractiveOperatorUser,
    include_file_sources: bool = False,
) -> SeriesMetadataEditorPreview:
    try:
        return (
            await prepare_series_editor(
                session, series_id, body, include_file_sources=include_file_sources
            )
        ).preview
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/{series_id}/metadata-editor/write", status_code=202)
async def editor_write(
    series_id: LocalId,
    body: SeriesMetadataEditorApproval,
    session: DbSession,
    user: InteractiveOperatorUser,
) -> dict[str, object]:
    username = user.username
    try:
        from pullbox.services.metadata_sync import before_sync, queue_series_sync

        before = await before_sync(session, series_id)
        plan = await save_series_editor(
            session,
            series_id,
            SeriesMetadataEditorReview(
                mode=body.mode, edits=body.edits, apply_volume_to_issues=body.apply_volume_to_issues
            ),
            body.review_key,
        )
        manager = _get_manager()
        job = await manager.create_job(
            session,
            JobType.FILE_METADATA,
            f"Save series metadata: {plan.snapshot.values.title}",
            {"series_id": series_id, "series_editor": PLAN.dump_python(plan, mode="json")},
            created_by=username,
        )
        comics_queued = await queue_series_sync(
            session, manager, username, before, plan.state.series
        )
        await session.commit()
        _schedule_dispatch(manager)
        return {
            "job_id": job.id,
            "state": job.state,
            "library_saved": True,
            **({"comics_queued": True} if comics_queued else {}),
        }
    except DBAPIError as exc:
        if not exc.connection_invalidated or session.get_bind().dialect.name != "postgresql":
            raise
        raise PullboxError(
            "The database connection was interrupted. Check the saved series values "
            "before applying the changes again.",
            code="SERIES_METADATA_SAVE_UNCONFIRMED",
            status_code=503,
        ) from None
    except (ValueError, ValidationError) as exc:
        await session.rollback()
        raise HTTPException(409, str(exc)) from None


@router.get("/{series_id}/metadata-editor/job")
async def editor_job(
    series_id: LocalId,
    session: DbSession,
    _user: InteractiveOperatorUser,
) -> dict[str, object]:
    from pullbox.api.v1.issue_metadata_links import file_job_status

    job = await latest_editor_job(session, series_id)
    if job is None:
        return {"job": None}
    result = await file_job_status(session, job)
    details = await editor_job_details(session, job)
    projected = result["job"]
    if isinstance(projected, dict):
        projected["message"] = details.pop("outcome")
    return {**result, **details}


@router.post("/{series_id}/metadata-editor/retry", status_code=202)
async def editor_retry(
    series_id: LocalId,
    body: SeriesMetadataEditorRetry,
    session: DbSession,
    user: InteractiveOperatorUser,
) -> dict[str, object]:
    try:
        plan = await retry_editor_plan(session, series_id, body.job_id)
        manager = _get_manager()
        job = await manager.create_job(
            session,
            JobType.FILE_METADATA,
            f"Retry series sidecars: {plan.snapshot.values.title}",
            {"series_id": series_id, "series_editor": PLAN.dump_python(plan, mode="json")},
            created_by=user.username,
        )
        job.parent_job_id = body.job_id
        await session.commit()
        _schedule_dispatch(manager)
        return {"job_id": job.id, "state": job.state, "library_saved": True}
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/{series_id}/sidecar/preview", response_model=SeriesSidecarPreview)
async def sidecar_preview(
    series_id: LocalId, session: DbSession, _user: InteractiveOperatorUser
) -> SeriesSidecarPreview:
    try:
        return (await prepare_series_sidecar(session, series_id)).preview
    except (ValueError, ValidationError):
        raise HTTPException(
            409,
            "Series metadata is not ready for file output. Finish metadata syncing "
            "and verify its provider links, then preview again.",
        ) from None


@router.post("/{series_id}/sidecar/write", response_model=SeriesSidecarWriteRead)
async def sidecar_write(
    series_id: LocalId,
    body: SeriesSidecarApproval,
    session: DbSession,
    _user: InteractiveOperatorUser,
) -> SeriesSidecarWriteRead:
    try:
        return await write_series_sidecar(session, series_id, body.review_key)
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from None


async def _unlink(
    session: DbSession, sid: int, actor: int, body: UnlinkRequest
) -> SeriesUnlinkPreview:
    try:
        return await series_unlink(session, sid, actor, body)
    except UnlinkBlockedError as exc:
        detail = str(exc)
    except (ValueError, PullboxError, OSError, ArchiveMetadataBindingError, DBAPIError):
        detail = (
            "Check the series provider links, file permissions and any unfinished metadata "
            "updates. Preview again before unlinking."
        )
    await session.rollback()
    raise HTTPException(409, detail)


@router.post("/{series_id}/metadata-links/unlink/preview")
async def preview_unlink(
    series_id: LocalId, body: UnlinkRequest, session: DbSession, user: InteractiveOperatorUser
) -> SeriesUnlinkPreview:
    return await _unlink(session, series_id, user.id, body)


@router.post("/{series_id}/metadata-links/unlink/confirm")
async def confirm_unlink(
    series_id: LocalId, body: UnlinkApproval, session: DbSession, user: InteractiveOperatorUser
) -> SeriesUnlinkPreview:
    return await _unlink(session, series_id, user.id, body)


@router.get("/{series_id}/metadata-links", response_model=SeriesLinksRead)
async def links(
    request: Request,
    series_id: LocalId,
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
) -> SeriesLinksRead:
    return await read_series_links(
        session,
        series_id,
        gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
        locg_enabled=locg_links.get_discovery(request) is not None,
        include_page_urls=True,
    )


@router.post("/{series_id}/metadata-links/preview", response_model=SeriesLinkPreview)
async def preview(
    series_id: LocalId,
    body: SeriesPreviewQuery,
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
) -> SeriesLinkPreview:
    try:
        return await preview_series_link(
            session, series_id, body, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
        )
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{series_id}/metadata-links/confirm", response_model=SeriesLinkReceipt)
async def confirm(
    request: Request,
    series_id: LocalId,
    body: SeriesLinkConfirm,
    session: DbSession,
    user: InteractiveOperatorUser,
    settings: Settings,
) -> SeriesLinkReceipt:
    queue = getattr(request.app.state, "series_sync", None)
    username = user.username
    try:
        before = await before_sync(session, series_id, include_sidecars=True) if queue else None
        parents = await sync.verified_parents(session, series_id) if queue else None
        if queue and request.headers.get("X-Pullbox-Series-Sync") == "background":
            link = await confirm_series_link(
                session,
                series_id,
                body,
                user_id=user.id,
                gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
            )
            receipt = SeriesLinkReceipt(
                event_id=link.event_id, replayed=link.replayed, sync_queued=True
            )
        else:
            receipt = await confirm_series_and_issues(
                session,
                series_id,
                body,
                user_id=user.id,
                gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
            )
        if queue and not receipt.replayed:
            await sync.enqueue(
                session, series_id, username, linked=True, before=before, prior_parents=parents
            )
        # The intervention dialog rechecks this link in a separate request immediately.
        await session.commit()
        if queue and not receipt.replayed:
            queue.changed.set()
        return receipt
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/{series_id}/metadata-sync")
async def sync_status(
    request: Request, series_id: LocalId, session: DbSession, _user: InteractiveOperatorUser
) -> SeriesSyncStatus | None:
    queue = getattr(request.app.state, "series_sync", None)
    return await sync.status(session, series_id, queue=queue)


@router.post("/{series_id}/metadata-sync")
async def sync_action(
    request: Request,
    series_id: LocalId,
    session: DbSession,
    _user: InteractiveOperatorUser,
    body: SeriesSyncAction,
) -> SeriesSyncStatus:
    try:
        result = await sync.control(session, series_id, body.run_id, body.action)
        await session.commit()
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    request.app.state.series_sync.changed.set()
    return result
