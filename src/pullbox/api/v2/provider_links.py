"""Reviewed provider identities, without implicit series refresh or file synchronization."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from zipfile import BadZipFile

from fastapi import APIRouter, Depends, Request
from pydantic import Field, RootModel
from sqlalchemy.exc import DBAPIError

from pullbox.api.deps import DbSession, Settings
from pullbox.api.v1 import locg_links as locg
from pullbox.api.v2.catalog import RecordId
from pullbox.api.v2.catalog_edits import write
from pullbox.api.v2.contracts import Input
from pullbox.api.v2.metadata_workflows import publish
from pullbox.api.v2.provider_discovery import Editor, review_errors
from pullbox.core.exceptions import PullboxError, ValidationError
from pullbox.core.file_safety import FileSafetyError
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue, Series, StoryArc
from pullbox.schemas.api_provider_links import (
    ArcMatchCurrent,
    LinkKind,
    ProviderLinkApproval,
    ProviderLinkResult,
    ProviderMatchPreview,
    ProviderRemoval,
    ProviderUnlinkApproval,
    ProviderUnlinkResult,
)
from pullbox.schemas.issue_metadata_links import IssueLinkPreview, IssueLinkQuery
from pullbox.schemas.issue_unlink import UnlinkRequest
from pullbox.schemas.metadata_sources import SeriesPreviewQuery, StoryArcPreviewQuery
from pullbox.schemas.series_metadata_links import SeriesLinkConfirm, SeriesLinkPreview
from pullbox.services.api_catalog import require_record
from pullbox.services.api_provider_links import (
    arc_candidate,
    read_decision,
    removal_plan,
    remove_provider,
    require_active_link,
    signer,
)
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.issue_metadata_links import confirm_issue_link, preview_issue_link
from pullbox.services.series_metadata_links import confirm_series_link, preview_series_link
from pullbox.services.story_arc_manual_link import save_search_link, search_link_preview
from pullbox.utilities.executors.archive_metadata_staging import ArchiveMetadataStagingError

router = APIRouter(prefix="/{kind}/{local_id}/provider-links")


class ProviderChoice(Input):
    source: MetadataSource
    external_id: str = Field(min_length=1, max_length=255, pattern=r"^[0-9]+$")


class LocgChoice(locg.Selection):
    source: Literal["locg"]


class _MatchEvent(SeriesLinkConfirm):
    source: MetadataSource
    external_id: str
    edition_conflict: bool


class _ArcDecision(StoryArcPreviewQuery):
    fingerprint: str


class _MatchTicket(RootModel[_MatchEvent | _ArcDecision | locg.Confirmation]):
    pass


@router.post("/preview", openapi_extra=write.schema)
async def preview_link(
    request: Request,
    session: DbSession,
    settings: Settings,
    kind: LinkKind,
    local_id: RecordId,
    key: Editor,
    body: ProviderChoice | LocgChoice,
) -> ProviderMatchPreview:
    """Verify a provider selection. Only a separate confirmation can attach it."""
    with review_errors():
        proof = signer(key, kind, local_id, "link")
        if isinstance(body, LocgChoice):
            if kind == "story-arcs":
                raise ValueError("LOCG is not an arc provider.")
            if kind == "series":
                await require_record(session, Series, local_id)
            else:
                await require_record(session, Issue, local_id)
            choice = body.choice(kind, local_id, key.user_id)
            data = await choice.review(session, locg.discovery(request))
            owner = data["review"]["owner_local_id"]
            ticket = locg.Confirmation.model_validate(
                {
                    **body.model_dump(exclude={"source"}),
                    "fingerprint": data["review"]["fingerprint"],
                }
            )
            return ProviderMatchPreview.model_validate(
                {
                    "current": data["current"],
                    "candidate": data["candidate"],
                    "owner_local_id": owner,
                    "confirmation": proof.dumps(ticket.model_dump(mode="json"))
                    if owner is None
                    else None,
                }
            )
        if kind == "story-arcs":
            arc = await require_record(session, StoryArc, local_id)
            title = arc.name
            selected = StoryArcPreviewQuery.model_validate(body.model_dump())
            preview, digest = await search_link_preview(
                session, arc, selected.source, selected.external_id
            )
            await write(session, request.headers.get("X-API-Key"))
            return ProviderMatchPreview(
                current=ArcMatchCurrent(title=title),
                candidate=arc_candidate(preview),
                confirmation=proof.dumps(
                    {**selected.model_dump(mode="json"), "fingerprint": digest}
                ),
            )
        gcd = settings.metadata_gcd_api_v2_enabled
        conflict = False
        support = None
        result: SeriesLinkPreview | IssueLinkPreview
        if kind == "series":
            await require_record(session, Series, local_id)
            result = await preview_series_link(
                session,
                local_id,
                SeriesPreviewQuery.model_validate(body.model_dump()),
                gcd_api_enabled=gcd,
            )
        else:
            await require_record(session, Issue, local_id)
            issue = await preview_issue_link(
                session,
                local_id,
                IssueLinkQuery.model_validate(body.model_dump()),
                gcd_api_enabled=gcd,
            )
            conflict, support = issue.edition_conflict, issue.edition_support
            result = issue
        await write(session, request.headers.get("X-API-Key"))
        review = result.review
        event = _MatchEvent(
            source=body.source,
            external_id=review.external_id,
            event_id=review.event_id,
            fingerprint=review.fingerprint,
            review_revision=review.review_revision,
            source_revision=result.source_revision,
            edition_conflict=conflict,
        )
        available = review.owner_local_id is None and review.current_external_id is None
        return ProviderMatchPreview(
            current=result.current,
            candidate=result.candidate,
            owner_local_id=review.owner_local_id,
            current_external_id=review.current_external_id,
            additional_links=result.additional_links,
            edition_comparison=result.edition_comparison,
            edition_conflict=conflict,
            edition_support=support,
            confirmation=proof.dumps(event.model_dump(mode="json")) if available else None,
        )


@router.post("/confirm", openapi_extra=write.schema)
async def confirm_link(
    request: Request,
    session: DbSession,
    settings: Settings,
    kind: LinkKind,
    local_id: RecordId,
    key: Editor,
    body: ProviderLinkApproval,
) -> ProviderLinkResult:
    """Confirm only the reviewed identities. Do not queue a provider refresh."""
    with review_errors():
        proof = signer(key, kind, local_id, "link")
        decision = read_decision(proof, body.confirmation, _MatchTicket).root
        requires_edition = isinstance(decision, _MatchEvent) and decision.edition_conflict
        if body.confirm_edition != requires_edition:
            raise PullboxError(
                "Review the edition comparison and confirm the edition separately.",
                "EDITION_REVIEW_REQUIRED",
                409,
            )
        receipt = ProviderLinkResult()
        gcd = settings.metadata_gcd_api_v2_enabled
        if isinstance(decision, locg.Confirmation) and kind != "story-arcs":
            choice = decision.choice(kind, local_id, key.user_id)
            await choice.confirm(session, locg.discovery(request), decision.fingerprint)
        elif kind == "story-arcs" and isinstance(decision, _ArcDecision):
            arc = await require_record(session, StoryArc, local_id)
            snapshot, _ = await search_link_preview(
                session, arc, decision.source, decision.external_id
            )
            await save_search_link(session, local_id, snapshot, decision.fingerprint, key.user_id)
        elif kind == "series" and isinstance(decision, _MatchEvent):
            series = await confirm_series_link(
                session, local_id, decision, user_id=key.user_id, gcd_api_enabled=gcd
            )
            receipt.replayed = series.replayed
        elif kind == "issues" and isinstance(decision, _MatchEvent):
            issue = await confirm_issue_link(
                session,
                local_id,
                decision,
                user_id=key.user_id,
                gcd_api_enabled=gcd,
                confirm_edition=body.confirm_edition,
            )
            receipt = ProviderLinkResult(
                replayed=issue.replayed,
                filled_fields=issue.filled_fields,
                fill_skipped=issue.fill_skipped,
            )
        else:
            raise ValueError("Review the selected provider again.")
        if receipt.replayed and isinstance(decision, _MatchEvent):
            await require_active_link(
                session, kind, local_id, decision.source, decision.external_id
            )
        # Provider reads can release the original transaction. Check access again before commit.
        await write(session, request.headers.get("X-API-Key"))
        return receipt


@asynccontextmanager
async def _cleanup_errors(db: DbSession) -> AsyncIterator[None]:
    try:
        yield
    except (
        ValueError,
        OSError,
        BadZipFile,
        ValidationError,
        FileSafetyError,
        DBAPIError,
        ArchiveMetadataStagingError,
    ) as exc:
        await db.rollback()
        raise PullboxError(
            "Reload provider links and check for completed file changes before previewing again.",
            "PROVIDER_UNLINK_CONFLICT",
            409,
        ) from exc


@router.post("/unlink/preview", openapi_extra=write.schema)
async def preview_removal(
    request: Request,
    session: DbSession,
    kind: LinkKind,
    local_id: RecordId,
    key: Editor,
    body: UnlinkRequest,
) -> ProviderRemoval:
    """Report dependent identities, fields, XML and sidecar effects without local paths."""
    async with _cleanup_errors(session):
        plan = await removal_plan(session, key, kind, local_id, body)
        await write(session, request.headers.get("X-API-Key"))
        return plan


@router.post("/unlink/confirm", openapi_extra=publish.schema)
async def confirm_removal(
    session: DbSession,
    kind: LinkKind,
    local_id: RecordId,
    key: Annotated[ApiPrincipal, Depends(publish)],
    body: ProviderUnlinkApproval,
) -> ProviderUnlinkResult:
    """Reverify a signed removal. File effects always need explicit approval."""
    async with _cleanup_errors(session):
        await remove_provider(session, key, kind, local_id, body)
        return ProviderUnlinkResult()
