"""Signed provider decisions bound to a single integration, operation and record."""

from typing import Literal

from itsdangerous import BadSignature, URLSafeTimedSerializer
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.exceptions import PullboxError
from pullbox.core.metadata_identity import ExternalIdentityRef, MetadataEntityKind, MetadataSource
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, Series, StoryArc
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.api_provider_links import (
    ArcMatch,
    ArcMatchChapter,
    IssueRemoval,
    LinkKind,
    ProviderRemoval,
    ProviderUnlinkApproval,
)
from pullbox.schemas.issue_unlink import UnlinkApproval, UnlinkRequest
from pullbox.services.api_catalog import require_record
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.issue_unlink import issue_unlink
from pullbox.services.series_unlink import series_unlink
from pullbox.services.story_arc_catalog_types import StoryArcCatalogPreview, UnnumberedGcdChapter
from pullbox.services.story_arc_unlink import preview_arc_unlink, unlink_arc_provider


def signer(
    key: ApiPrincipal, kind: LinkKind, pk: int, action: Literal["link", "unlink"]
) -> URLSafeTimedSerializer:
    salt = f"api-v2-provider:{key.user_id}:{key.key_id}:{kind}:{pk}:{action}"
    return URLSafeTimedSerializer(get_application_secret(), salt=salt)


def read_decision[T: BaseModel](proof: URLSafeTimedSerializer, token: str, model: type[T]) -> T:
    try:
        return model.model_validate(proof.loads(token, max_age=900))
    except BadSignature as exc:
        raise ValueError("Preview this provider again.") from exc


async def require_active_link(
    db: AsyncSession, kind: LinkKind, pk: int, source: MetadataSource, external_id: str
) -> None:
    # A historical confirmation receipt can outlive a deliberate unlink.
    model = SeriesExternalIdentity if kind == "series" else IssueExternalIdentity
    owner = SeriesExternalIdentity.series_id if kind == "series" else IssueExternalIdentity.issue_id
    current = await db.scalar(
        select(model.id).where(
            owner == pk,
            model.identity_namespace == source.identity_namespace,
            model.external_id == external_id,
            model.verification_state == IdentityVerificationState.VERIFIED,
        )
    )
    if current is None:
        raise ValueError("That approved identity is no longer linked.")


def arc_candidate(preview: StoryArcCatalogPreview) -> ArcMatch:
    from pullbox.core.issue_numbers import format_issue_number

    names = {row.provider_id: row.title for row in preview.series}
    return ArcMatch(
        source=preview.source,
        external_id=preview.metadata.provider_id,
        title=preview.metadata.title,
        publisher=preview.metadata.publisher,
        membership_complete=preview.membership_complete,
        chapters=[
            ArcMatchChapter(
                external_id=row.provider_id,
                series=names.get(row.series_provider_id, f"Series {row.series_provider_id}"),
                number="[nn]"
                if isinstance(row, UnnumberedGcdChapter)
                else row.issue_number_text or format_issue_number(row.issue_number),
            )
            for row in preview.issues
        ],
    )


class _RemovalTicket(UnlinkApproval):
    files: bool


def _arc_ref(body: UnlinkRequest) -> ExternalIdentityRef:
    return ExternalIdentityRef(body.namespace, MetadataEntityKind.STORY_ARC, body.external_id)


async def removal_plan(
    db: AsyncSession, key: ApiPrincipal, kind: LinkKind, pk: int, body: UnlinkRequest
) -> ProviderRemoval:
    def sign(evidence: str, files: bool) -> str:
        ticket = _RemovalTicket(**body.model_dump(), review_key=evidence, files=files)
        return signer(key, kind, pk, "unlink").dumps(ticket.model_dump(mode="json"))

    if kind == "story-arcs":
        arc = await require_record(db, StoryArc, pk)
        selected = _arc_ref(body)
        review = await preview_arc_unlink(db, arc, selected, key.user_id)
        files = bool(review.artwork)
        return ProviderRemoval(
            removed=(selected,),
            cleared=review.cleared,
            remaining=review.remaining,
            chapters=review.chapters,
            detaches_catalog=review.detaches_catalog,
            cached_artwork_count=len(review.artwork),
            requires_file_write=files,
            confirmation=sign(review.fingerprint, files),
        )
    if kind == "series":
        await require_record(db, Series, pk)
        series = await series_unlink(db, pk, key.user_id, body)
        files = bool(series.sidecars) or any(issue.documents for issue in series.issues)
        return ProviderRemoval(
            removed=series.removed,
            cleared=series.cleared,
            preserved=series.preserved,
            issues=tuple(
                IssueRemoval.model_validate(i, from_attributes=True) for i in series.issues
            ),
            sidecar_count=len(series.sidecars),
            requires_file_write=files,
            confirmation=sign(series.review_key, files),
        )
    await require_record(db, Issue, pk)
    issue = await issue_unlink(db, pk, key.user_id, body)
    files = bool(issue.documents)
    return ProviderRemoval(
        removed=issue.removed,
        cleared=issue.cleared,
        preserved=issue.preserved,
        replacements=issue.replacements,
        stories=issue.stories,
        documents=issue.documents,
        requires_file_write=files,
        confirmation=sign(issue.review_key, files),
    )


async def remove_provider(
    db: AsyncSession, key: ApiPrincipal, kind: LinkKind, pk: int, body: ProviderUnlinkApproval
) -> None:
    ticket = read_decision(signer(key, kind, pk, "unlink"), body.confirmation, _RemovalTicket)
    if ticket.files != body.confirm_write:
        raise PullboxError(
            "Set confirm_write to match the file changes in this preview.",
            "FILE_CONFIRMATION_REQUIRED",
            409,
        )
    # Each native workflow rebuilds and verifies the original plan before publication.
    approval = UnlinkApproval(**ticket.model_dump(exclude={"files"}))
    if kind == "issues":
        await issue_unlink(db, pk, key.user_id, approval)
    elif kind == "series":
        await series_unlink(db, pk, key.user_id, approval)
    else:
        await unlink_arc_provider(db, pk, _arc_ref(ticket), key.user_id, ticket.review_key)
