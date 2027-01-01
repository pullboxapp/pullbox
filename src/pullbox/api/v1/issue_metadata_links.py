"""Operator review and descriptive refresh for existing issues."""

import hashlib
import json
from typing import Annotated
from zipfile import BadZipFile

from fastapi import APIRouter, HTTPException, Path, Query, Request, Response
from sqlalchemy import JSON, Text, cast, select, type_coerce
from sqlalchemy.exc import IntegrityError

from pullbox.api.deps import DbSession, InteractiveOperatorUser, Settings
from pullbox.api.v1 import locg_links
from pullbox.core.exceptions import ValidationError
from pullbox.core.file_safety import FileSafetyError
from pullbox.models.operation_progress import OperationProgress, OperationProgressType
from pullbox.schemas.issue_file_metadata import (
    DigitalCopyRequest,
    FileCoverChoice,
    FileMetadataApproval,
    FileMetadataPreview,
    FileMetadataReview,
)
from pullbox.schemas.issue_metadata_editor import (
    IssueLibraryRead,
    IssueMetadataEditorApproval,
    IssueMetadataEditorReview,
    IssueNumberResolution,
    ManagedIssueReview,
)
from pullbox.schemas.issue_metadata_links import (
    IssueCandidatesQuery,
    IssueLinkCandidates,
    IssueLinkConfirm,
    IssueLinkPreview,
    IssueLinkQuery,
    IssueLinksRead,
    IssueRefreshRead,
)
from pullbox.schemas.issue_unlink import UnlinkApproval, UnlinkPreview, UnlinkRequest
from pullbox.schemas.metadata_sources import (
    Comparison,
    IssueComparisonRequest,
)
from pullbox.schemas.series_metadata_links import MetadataLinkReceipt
from pullbox.services import digital_copies, file_variants
from pullbox.services.archive_metadata_binding import ArchiveMetadataBindingError
from pullbox.services.archive_metadata_preservation import ArchiveMetadataRenderError
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.issue_editor_sources import compare_issue_sources
from pullbox.services.issue_file_metadata import file_metadata_error, prepare_file_metadata
from pullbox.services.issue_library_editor import (
    read_issue_library,
    save_issue_library,
)
from pullbox.services.issue_metadata_links import (
    confirm_issue_link,
    issue_link_candidates,
    preview_issue_link,
    read_issue_links,
)
from pullbox.services.issue_metadata_override_release import released_override
from pullbox.services.issue_unlink import issue_unlink
from pullbox.services.issue_unlink_library import STALE, UnlinkBlockedError
from pullbox.services.metadata_issue_refresh import refresh_issue_from_sources
from pullbox.services.metadata_provider_pages import result_page
from pullbox.utilities.executors.archive_metadata_staging import ArchiveMetadataStagingError
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation
from pullbox.utilities.models import JobType, UtilityJob, UtilityJobItem
from pullbox.utilities.router import _get_manager, _schedule_dispatch

router = APIRouter(prefix="/issues", tags=["issues"])
LocalId = Annotated[int, Path(gt=0, lt=2**63)]


@router.post(
    "/{issue_id}/copies", status_code=201, include_in_schema=digital_copies.REGISTRATION_ENABLED
)
async def add_digital_copy(
    issue_id: LocalId, body: DigitalCopyRequest, session: DbSession, _user: InteractiveOperatorUser
) -> dict[str, int]:
    if not digital_copies.REGISTRATION_ENABLED:
        raise HTTPException(404, "Not found")
    try:
        file = await digital_copies.add(session, issue_id, body.primary_id, body.file_path)
    except digital_copies.CopyError as exc:
        raise HTTPException(409, str(exc)) from exc
    fid = file.id
    await session.commit()
    return {"file_id": fid}


@router.delete("/{issue_id}/copies/{file_id}", status_code=204)
async def unlink_digital_copy(
    issue_id: LocalId,
    file_id: LocalId,
    session: DbSession,
    _user: InteractiveOperatorUser,
    revision: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")],
) -> Response:
    try:
        await digital_copies.unlink(session, issue_id, file_id, revision)
    except digital_copies.CopyError as exc:
        raise HTTPException(409, str(exc)) from exc
    await session.commit()
    return Response(status_code=204)


@router.put("/{issue_id}/files/{file_id}/variant")
async def choose_file_cover(
    issue_id: LocalId,
    file_id: LocalId,
    body: FileCoverChoice,
    session: DbSession,
    _user: InteractiveOperatorUser,
) -> file_variants.Review | None:
    """Record the digital cover choice only, without changing the comic or issue."""
    try:
        result = await file_variants.choose(session, issue_id, file_id, body.revision, body.choice)
    except file_variants.CoverChangedError:
        raise HTTPException(
            409, "The file or cover choices changed. Reload the issue and try again."
        ) from None
    await session.commit()
    return result


@router.delete("/{issue_id}/metadata-sync/size-exemption/{file_id}", status_code=204)
async def remove_sync_size_exemption(
    issue_id: LocalId, file_id: LocalId, session: DbSession, _user: InteractiveOperatorUser
) -> Response:
    from pullbox.services.metadata_sync_exemption import revoke

    try:
        await revoke(session, issue_id, file_id)
        await session.commit()
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return Response(status_code=204)


async def _unlink(
    session: DbSession, issue_id: int, actor: int, body: UnlinkRequest
) -> UnlinkPreview:
    try:
        return await issue_unlink(session, issue_id, actor, body)
    except UnlinkBlockedError as exc:
        detail = str(exc)
    except ArchiveMetadataBindingError as exc:
        detail = {
            "source_changed": STALE,
            "issue_changed": STALE,
            "unsafe_path": "The comic path is unsafe or linked. Check the library folder.",
            "reference_only": "This comic is reference-only. Pullbox cannot update its XML.",
            "readonly_source": "Check write permissions on the comic and its folder.",
            "import_operation_active": "Finish the current import before unlinking.",
            "identity_requires_review": "Review this issue's provider links before unlinking.",
        }.get(exc.code, "Unlink requires a verified issue and a writable, managed CBZ or ZIP.")
    except ArchiveMetadataRenderError as exc:
        detail = (
            "The file contains conflicting or unverified IDs. Review its provider links first."
            if exc.code in ("identity_conflict", "unverified_identity")
            else "Check ComicInfo.xml and MetronInfo.xml. The file cannot be safely updated."
        )
    except ArchiveMetadataStagingError:
        detail = "Could not prepare a verified copy. Check available space and preview again."
    except (FileSafetyError, BadZipFile, OSError):
        detail = "Cannot safely update this comic. Check permissions and archive limits."
    except (ValueError, IntegrityError):
        detail = "Cannot safely reconcile this metadata. Check the file and preview again."
    await session.rollback()
    raise HTTPException(409, detail)


@router.post("/{issue_id}/metadata-links/unlink/preview")
async def preview_unlink(
    issue_id: LocalId, body: UnlinkRequest, session: DbSession, user: InteractiveOperatorUser
) -> UnlinkPreview:
    return await _unlink(session, issue_id, user.id, body)


@router.post("/{issue_id}/metadata-links/unlink/confirm")
async def confirm_unlink(
    issue_id: LocalId, body: UnlinkApproval, session: DbSession, user: InteractiveOperatorUser
) -> UnlinkPreview:
    return await _unlink(session, issue_id, user.id, body)


@router.get("/{issue_id}/metadata-links", response_model=IssueLinksRead)
async def links(
    request: Request,
    issue_id: LocalId,
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
) -> IssueLinksRead:
    try:
        return await read_issue_links(
            session,
            issue_id,
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
            locg_enabled=locg_links.get_discovery(request) is not None,
            include_page_urls=True,
        )
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post(
    "/{issue_id}/metadata-links/candidates",
    response_model=IssueLinkCandidates,
)
async def candidates(
    issue_id: LocalId,
    body: IssueCandidatesQuery,
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
) -> IssueLinkCandidates:
    try:
        response = await issue_link_candidates(
            session, issue_id, body, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
        )
        if response.data:
            for row in response.data.results:
                row.page_url = result_page(
                    "issue", row.identity_namespace, row.external_id, row.resource_url
                )
        return response
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{issue_id}/metadata-links/preview", response_model=IssueLinkPreview)
async def preview(
    issue_id: LocalId,
    body: IssueLinkQuery,
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
) -> IssueLinkPreview:
    try:
        return await preview_issue_link(
            session, issue_id, body, gcd_api_enabled=settings.metadata_gcd_api_v2_enabled
        )
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{issue_id}/metadata-links/confirm", response_model=MetadataLinkReceipt)
async def confirm(
    issue_id: LocalId,
    body: IssueLinkConfirm,
    session: DbSession,
    user: InteractiveOperatorUser,
    settings: Settings,
) -> MetadataLinkReceipt:
    try:
        receipt = await confirm_issue_link(
            session,
            issue_id,
            body,
            confirm_edition=body.confirm_edition,
            user_id=user.id,
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
        )
        # The card and issue detail panel re-read the library as soon as we respond.
        await session.commit()
        return receipt
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{issue_id}/refresh-metadata", response_model=IssueRefreshRead)
async def refresh(
    request: Request,
    issue_id: LocalId,
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
) -> IssueRefreshRead:
    from pullbox.services.metadata_sync import (
        SyncReview,
        inspect_after_identity_review,
        inspect_issue_sync,
        queue_issue_refresh,
    )

    username = _user.username
    status = None
    verify_identity = False
    try:
        before = await inspect_issue_sync(session, issue_id)
    except (ValueError, OSError, ValidationError) as exc:
        verify_identity = getattr(exc, "code", None) == "unverified_identity"
        before = None
        status = "review"
        await session.rollback()
    try:
        result = await refresh_issue_from_sources(
            session,
            issue_id,
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
            locg=locg_links.get_discovery(request),
        )
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc

    if before is not None or verify_identity:
        await session.commit()
        try:
            if before is None:
                before = await inspect_after_identity_review(session, issue_id)
                if before is None:
                    return result.model_copy(update={"file_sync": "review"})
            manager = _get_manager()
            outcome = await queue_issue_refresh(session, manager, username, issue_id, before)
            if isinstance(outcome, SyncReview):
                return result.model_copy(
                    update={"file_sync": "review", "file_sync_reason": outcome.reason}
                )
            status = outcome
            if status == "queued":
                _schedule_dispatch(manager)
        except (ValueError, OSError, ValidationError):
            await session.rollback()
            status = "review"
    return result.model_copy(update={"file_sync": status})


@router.post("/{issue_id}/file-metadata/preview", response_model=FileMetadataPreview)
async def file_preview(
    issue_id: LocalId,
    session: DbSession,
    _user: InteractiveOperatorUser,
    body: FileMetadataReview | None = None,
) -> FileMetadataPreview:
    try:
        return (
            await prepare_file_metadata(session, issue_id, choices=body.choices if body else None)
        ).preview
    except (ValueError, OSError) as exc:
        raise HTTPException(409, file_metadata_error(exc)) from exc


@router.post("/{issue_id}/file-metadata/write", status_code=202)
async def file_write(
    issue_id: LocalId, body: FileMetadataApproval, session: DbSession, user: InteractiveOperatorUser
) -> dict[str, str]:
    try:
        prepared = await prepare_file_metadata(session, issue_id, choices=body.choices)
        if not prepared.preview.ready:
            raise ArchivePublicationError("unresolved_conflicts")
        if prepared.preview.review_key != body.review_key:
            raise ArchivePublicationError("approval_changed")
        await ensure_no_active_import_file_mutation(session)
        manager = _get_manager()
        action = (
            "Convert and write metadata" if prepared.preview.converts_to_cbz else "Write metadata"
        )
        job = await manager.create_job(
            session,
            JobType.FILE_METADATA,
            f"{action}: {prepared.preview.file_name}",
            {"issue_id": issue_id, "review_key": body.review_key, "choices": body.choices},
            created_by=user.username,
        )
        await session.commit()
        _schedule_dispatch(manager)
        return {"job_id": job.id, "state": job.state}
    except (ValueError, OSError) as exc:
        raise HTTPException(409, file_metadata_error(exc)) from exc


@router.get("/{issue_id}/file-metadata/job")
async def file_job(
    issue_id: LocalId,
    session: DbSession,
    user: InteractiveOperatorUser,
    editor_request_id: Annotated[str | None, Query(pattern=r"^[a-f0-9]{32}$")] = None,
) -> dict[str, object]:
    if editor_request_id is not None:
        job = await session.get(UtilityJob, _editor_job_id(user.id, issue_id, editor_request_id))
        return await file_job_status(session, job) if job else {"job": None}
    document = JSON().with_variant(Text(), "sqlite")
    job = await session.scalar(
        select(UtilityJob)
        .where(
            UtilityJob.job_type == JobType.FILE_METADATA,
            type_coerce(cast(UtilityJob.config, document), JSON)["issue_id"].as_integer()
            == issue_id,
        )
        .order_by(UtilityJob.created_at.desc(), UtilityJob.id.desc())
        .limit(1)
    )
    if job is None:
        return {"job": None}
    return await file_job_status(session, job)


@router.get("/{issue_id}/metadata-editor/library")
async def read_editor_library(
    issue_id: LocalId, session: DbSession, _user: InteractiveOperatorUser
) -> IssueLibraryRead:
    try:
        return await read_issue_library(session, issue_id)
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.patch("/{issue_id}/metadata-editor/library")
async def update_editor_library(
    issue_id: LocalId,
    body: IssueMetadataEditorReview | IssueNumberResolution,
    session: DbSession,
    _user: InteractiveOperatorUser,
) -> IssueLibraryRead:
    try:
        result = await save_issue_library(session, issue_id, body)
        await session.commit()
        return result
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.get("/{issue_id}/metadata-editor/sources")
async def read_editor_sources(
    request: Request,
    issue_id: LocalId,
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
) -> Comparison:
    try:
        return await compare_issue_sources(
            session,
            issue_id,
            remote=False,
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
            locg=locg_links.get_discovery(request),
        )
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{issue_id}/metadata-editor/sources")
async def fetch_editor_sources(
    request: Request,
    issue_id: LocalId,
    session: DbSession,
    _user: InteractiveOperatorUser,
    settings: Settings,
    body: IssueComparisonRequest | None = None,
) -> Comparison:
    try:
        return await compare_issue_sources(
            session,
            issue_id,
            remote=True,
            gcd_api_enabled=settings.metadata_gcd_api_v2_enabled,
            locg=locg_links.get_discovery(request),
            locg_cursor=body.locg_cursor if body else None,
            locg_refresh=body.locg_refresh if body else False,
        )
    except (ValueError, ValidationError) as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/{issue_id}/metadata-editor/preview", response_model=FileMetadataPreview)
async def editor_preview(
    issue_id: LocalId,
    body: ManagedIssueReview,
    session: DbSession,
    _user: InteractiveOperatorUser,
) -> FileMetadataPreview:
    try:
        return (
            await prepare_file_metadata(session, issue_id, editor=body, interactive_review=True)
        ).preview
    except (ValueError, OSError) as exc:
        raise HTTPException(409, file_metadata_error(exc)) from exc


@router.post("/{issue_id}/metadata-editor/write", status_code=202)
async def editor_write(
    issue_id: LocalId,
    body: IssueMetadataEditorApproval,
    session: DbSession,
    user: InteractiveOperatorUser,
) -> dict[str, str]:
    review = ManagedIssueReview.model_validate(
        body.model_dump(mode="json", exclude={"review_key", "request_id"})
    )
    job_id = _editor_job_id(user.id, issue_id, body.request_id) if body.request_id else None
    config = {
        "issue_id": issue_id,
        "review_key": body.review_key,
        "editor": review.model_dump(mode="json"),
    }

    def receipt(job: UtilityJob) -> dict[str, str]:
        if job.job_type != JobType.FILE_METADATA or json.loads(job.config) != config:
            raise HTTPException(409, "This receipt belongs to another edit. Preview again.")
        return {"job_id": job.id, "state": job.state}

    try:
        if job_id and (existing := await session.get(UtilityJob, job_id)):
            return receipt(existing)
        prepared = await prepare_file_metadata(session, issue_id, editor=review)
        if not prepared.preview.ready:
            raise ArchivePublicationError("unresolved_conflicts")
        if not prepared.preview.editor_changed or prepared.preview.review_key != body.review_key:
            raise ArchivePublicationError("approval_changed")
        if prepared.preview.rating_confirmation != review.confirmed_rating:
            raise HTTPException(
                409, "Review and confirm the proposed rating changes before writing."
            )
        removal = prepared.preview.publisher_id_removal
        if (removal.id if removal else None) != review.confirmed_publisher_id:
            raise HTTPException(409, "Review and confirm the publisher ID removal before writing.")
        await ensure_no_active_import_file_mutation(session)
        manager = _get_manager()
        job = await manager.create_job(
            session,
            JobType.FILE_METADATA,
            f"Edit issue metadata: {prepared.preview.file_name}",
            config,
            created_by=user.username,
            job_id=job_id,
        )
        await session.commit()
        _schedule_dispatch(manager)
        return {"job_id": job.id, "state": job.state}
    except IntegrityError:
        await session.rollback()
        if job_id and (existing := await session.get(UtilityJob, job_id)):
            return receipt(existing)
        raise
    except (ValueError, OSError) as exc:
        raise HTTPException(409, file_metadata_error(exc)) from exc


def _editor_job_id(user_id: int, issue_id: int, request_id: str) -> str:
    # The job primary key makes repeated delivery of one approval queue at most one write.
    key = f"pullbox:issue-editor:v1:{user_id}:{issue_id}:{request_id}"
    return hashlib.blake2s(key.encode("ascii"), digest_size=16).hexdigest()


async def file_job_status(session: DbSession, job: UtilityJob) -> dict[str, object]:
    """One progress projection for both issue writes and retained-download recovery."""
    item = await session.scalar(
        select(UtilityJobItem).where(UtilityJobItem.job_id == job.id).limit(1)
    )
    progress = await session.scalar(
        select(OperationProgress).where(
            OperationProgress.operation_type == OperationProgressType.UTILITY,
            OperationProgress.operation_key == job.id,
        )
    )
    return {
        "job": {
            "id": job.id,
            "state": job.state,
            "percent": progress.overall_percent if progress else job.progress_pct,
            "override_released": released_override(item),
            "message": progress.message if progress else job.state,
            "error": (item.error_message if item else None) or job.error_message,
        }
    }
