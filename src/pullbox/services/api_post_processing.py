"""Bind recovery approvals to the exact download, owner and retained inputs."""

import asyncio
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.config_resolver import get_application_secret
from pullbox.core.file_safety import get_allowed_extensions, get_archive_size_limit_bytes
from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.download import DownloadHistory
from pullbox.models.pending_match import PendingMatch
from pullbox.schemas.api_post_processing import (
    ProcessingAction,
    ProcessingRecord,
    ProcessingRequest,
    ProcessingReview,
    RecoveryRequest,
)
from pullbox.schemas.issue_file_metadata import DownloadMetadataApproval
from pullbox.services.auth_service import ApiPrincipal
from pullbox.services.direct_metadata_recovery import (
    PreparedRecovery,
    prepare_direct_metadata_recovery,
)
from pullbox.services.post_processing_metadata_review import preview_download_metadata
from pullbox.services.post_processing_size_approval import (
    build_archive_size_approval,
    size_approval_details,
)
from pullbox.tasks.download_post_processing_sources import _resolve_local_path, comic_files

_EFFECTS: dict[ProcessingAction, str] = {
    "dismiss": "Close this review. Keep the failure, files and release eligibility.",
    "finish": "Verify and register the published copy without rewriting it.",
    "retry": "Reprocess retained files. Current settings may move, convert or tag them.",
    "allow_size": "Allow this oversized archive once without changing the global limit.",
    "metadata": "Apply the reviewed metadata to the retained library copy and finish processing.",
}


def _digest(*values: object) -> str:
    return hashlib.sha256(
        json.dumps(values, sort_keys=True, default=str, separators=(",", ":")).encode()
    ).hexdigest()


def _signer(key: ApiPrincipal, did: int, action: ProcessingAction) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(
        get_application_secret(),
        salt=f"api-v2-processing:{key.user_id}:{key.key_id}:{did}:{action}",
    )


async def revision(session: AsyncSession, row: DownloadHistory, record: ProcessingRecord) -> str:
    issue = row.issue
    file = issue.library_file
    review = None
    if record.intervention_id:
        m = PendingMatch
        match = (
            await session.execute(
                select(m.id, m.updated_at, m.status, m.match_details, m.download_url).where(
                    m.id == record.intervention_id
                )
            )
        ).one_or_none()
        if not match:
            raise ValueError("Missing Intervention record")
        review = tuple(match)
    publication = None
    if "finish" in record.actions:
        p = ArchiveMetadataPublication
        operation = str(uuid5(NAMESPACE_URL, f"pullbox:download-metadata:{row.id}"))
        receipt = (
            await session.execute(
                select(p.id, p.revision, p.state, p.active_file_id, p.active_path_key).where(
                    p.operation_id == operation
                )
            )
        ).one_or_none()
        if not receipt:
            raise ValueError("Publication changed")
        publication = tuple(receipt)
    return _digest(
        row.id,
        row.issue_id,
        row.created_at,
        row.updated_at,
        row.state,
        row.error_message,
        row.download_client,
        row.download_client_config_id,
        row.external_id,
        row.download_url,
        row.title,
        row.downloaded_path,
        row.final_path,
        row.replace_existing_file,
        row.recovery_history,
        row.post_processing_size_approval,
        issue.updated_at,
        issue.series_id,
        issue.series.updated_at,
        issue.status,
        issue.effective_issue_number_text,
        (file.id, file.updated_at, file.file_hash, file.file_path, file.naming_snapshot)
        if file
        else None,
        review,
        publication,
        record.actions,
    )


def _file_proof(path: Path, extensions: set[str]) -> list[dict[str, int | str]]:
    if (
        not path.is_absolute()
        or path.is_symlink()
        or path.resolve(strict=True) == Path(path.anchor)
    ):
        raise ValueError("Invalid retained target")
    files = sorted(comic_files(path, extensions))
    if not files:
        raise ValueError("No retained comic")
    return [build_managed_placement_signature(file) for file in files]


@dataclass
class Plan:
    review: ProcessingReview
    revision: str
    metadata: DownloadMetadataApproval | None = None
    direct: PreparedRecovery | None = None
    archive: dict[str, object] | None = None
    proof: object = None

    def fingerprint(self, body: ProcessingRequest | RecoveryRequest) -> str:
        return _digest(
            self.revision,
            body.choices if isinstance(body, ProcessingRequest) else {},
            self.review.action,
            self.review.requires_size_approval,
            self.review.expanded_bytes,
            self.review.limit_bytes,
            self.metadata.review_key if self.metadata else None,
            self.direct.preview.review_key if self.direct else None,
            self.archive,
            self.proof,
        )


async def prepare(
    session: AsyncSession,
    row: DownloadHistory,
    record: ProcessingRecord,
    key: ApiPrincipal,
    body: ProcessingRequest | RecoveryRequest,
    confirmation: str | None = None,
) -> Plan:
    if body.action not in record.actions:
        raise ValueError("Recovery not available")
    signer = _signer(key, record.id, body.action)
    expected = None
    if confirmation is not None:
        try:
            expected = signer.loads(confirmation, max_age=900)
        except BadSignature as exc:
            raise ValueError("Stale recovery") from exc
    review = ProcessingReview(action=body.action, effect=_EFFECTS[body.action], download=record)
    plan = Plan(review, await revision(session, row, record))
    if isinstance(body, ProcessingRequest):
        await _prepare_file(session, row, body, plan)
    if review.ready:
        digest = plan.fingerprint(body)
        if confirmation is not None and expected != digest:
            raise ValueError("Changed recovery")
        review.confirmation = signer.dumps(digest)
    elif confirmation is not None:
        raise ValueError("Unresolved fields")
    return plan


async def _prepare_file(
    session: AsyncSession, row: DownloadHistory, body: ProcessingRequest, plan: Plan
) -> None:
    review = plan.review
    if body.action == "metadata":
        pending = review.download.intervention_id
        if review.download.client == "direct":
            if not pending:
                raise ValueError("No direct review")
            direct = await prepare_direct_metadata_recovery(session, pending, choices=body.choices)
            if (
                direct.owner.history_id != review.download.id
                or direct.owner.issue_id != review.download.issue_id
                or direct.preview.restores_copy
                or direct.preview.superseded
                or direct.preview.replacement_required
            ):
                raise ValueError("Not the retained library copy")
            plan.direct = direct
            metadata = direct.preview
            review.ready = metadata.ready
            review.changes = metadata.changes
            review.conflicts = metadata.conflicts
        else:
            preview = await preview_download_metadata(session, row, body.choices)
            review.ready = preview.ready
            review.conflicts = preview.conflicts
            review.changes = preview.changes
            review.expanded_bytes = preview.expanded_bytes
            review.limit_bytes = preview.limit_bytes
            review.requires_size_approval = preview.expanded_bytes > preview.limit_bytes
            plan.metadata = DownloadMetadataApproval(
                choices=body.choices,
                review_key=preview.review_key,
                expanded_bytes=preview.expanded_bytes,
                limit_bytes=preview.limit_bytes,
            )
        return
    details = size_approval_details(row)
    resolved = row.final_path or await _resolve_local_path(session, row)
    if not resolved:
        raise ValueError("Missing source")
    limit = await get_archive_size_limit_bytes(session)
    extensions = await get_allowed_extensions(session)
    await session.commit()
    if body.action == "allow_size":
        if not details or details[1] != limit:
            raise ValueError("Archive limit changed")
        review.expanded_bytes, review.limit_bytes = details
        review.requires_size_approval = True
        plan.archive = await asyncio.to_thread(
            build_archive_size_approval, Path(resolved), details[0]
        )
    else:
        plan.proof = await asyncio.to_thread(_file_proof, Path(resolved), extensions)
        review.limit_bytes = limit
