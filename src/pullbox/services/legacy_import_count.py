"""Prove a ComicInfo-only count came from an unchanged managed import."""

from sqlalchemy import String, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import LibraryFile
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportFileHandlingMode,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.metadata_identity import IssueExternalIdentity, IssueIdentityEvent
from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
from pullbox.services.import_file_edit_history import EDIT_KEY


async def legacy_import_digest(session: AsyncSession, target: ArchiveMetadataTarget) -> str | None:
    binding = target.binding
    series = binding.metadata.series
    issue = binding.metadata.issues[0]
    if not series.comicvine_id or not issue.comicvine_id or not issue.values.issue_number_text:
        return None

    # Read the registration, not the source scan or a later observation of the file.
    rows = (
        await session.execute(
            select(
                ImportedFile,
                LibraryFile.naming_snapshot,
                LibraryFile.source_signature,
                ImportJobAction.payload,
            )
            .join(LibraryFile, LibraryFile.id == ImportedFile.library_file_id)
            .join(ImportedSeries, ImportedSeries.id == ImportedFile.import_series_id)
            .join(ImportJob, ImportJob.id == ImportedFile.import_job_id)
            .join(ImportJobAction, ImportJobAction.import_job_id == ImportJob.id)
            .where(
                LibraryFile.id == binding.library_file_id,
                LibraryFile.file_hash.is_(None),
                ImportedFile.status == ImportedFileStatus.IMPORTED,
                ImportedFile.matched_issue_id == issue.local_id,
                ImportedFile.issue_number_raw == issue.values.issue_number_text,
                ImportedSeries.import_job_id == ImportJob.id,
                ImportedSeries.status == ImportSeriesStatus.IMPORTED,
                ImportedSeries.series_id == series.local_id,
                ImportedSeries.cv_id == series.comicvine_id,
                ImportedSeries.user_selected_cv_id.is_(None),
                ImportJob.status == ImportJobStatus.COMPLETED,
                ImportJob.control_request == ImportControlRequest.NONE,
                ImportJob.source_type == ImportSourceType.FILESYSTEM,
                ImportJob.file_handling_mode == ImportFileHandlingMode.MANAGED_COPY,
                ImportJob.update_embedded_comicinfo_from_match.is_(True),
                ImportJobAction.phase == "import",
                ImportJobAction.action_type == "library_file_registered",
                ImportJobAction.status == ImportJobActionStatus.COMPLETED,
                ImportJobAction.rolled_back_at.is_(None),
                cast(ImportJobAction.payload["library_file_id"].as_string(), String)
                == str(binding.library_file_id),
            )
            .limit(2)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(rows) != 1:
        return None
    imported, naming, signature, action = rows[0]
    if (
        not isinstance(naming, dict)
        or not isinstance(signature, dict)
        or not isinstance(action, dict)
    ):
        return None
    digest = _placement_digest(target, imported.id, action, signature)
    if not digest:
        return None
    original = naming.get("issue")
    parent = naming.get("series")
    diagnostics = imported.diagnostics
    if (
        not isinstance(diagnostics, dict)
        or EDIT_KEY in diagnostics
        or not isinstance(parent, dict)
        or parent.get("id") != series.local_id
        or parent.get("comicvine_id") != series.comicvine_id
        or parent.get("library_root_id") != binding.library_root_id
        or not isinstance(original, dict)
        or original.get("id") != issue.local_id
        or original.get("issue_number_text") != issue.values.issue_number_text
        or naming.get("target_path") != str(target.path)
    ):
        return None

    provisional = imported.match_method == "import_reconcile_provisional_issue"
    original_id = None if provisional else issue.comicvine_id
    if (
        "comicvine_id" not in original
        or original["comicvine_id"] != original_id
        or imported.matched_issue_cv_id != original_id
        or imported.comicvine_issue_id != original_id
    ):
        return None
    if provisional:
        # The import had no native issue ID. Require the original, still verified
        # backfill for this same issue, not a subsequent link by number.
        if (
            diagnostics.get("kind") != "provider_missing_issue_placeholder"
            or action.get("embedded_comicinfo_enrichment_deferred") is not False
            or "comicinfo_enrichment" in diagnostics
            or not await _original_backfill(session, issue.local_id, issue.comicvine_id)
        ):
            return None
    else:
        enrichment = diagnostics.get("comicinfo_enrichment")
        if (
            imported.match_method != "comicvine_id"
            or action.get("embedded_comicinfo_enrichment_deferred") is not True
            or not isinstance(enrichment, dict)
            or enrichment.get("status") != "complete"
            or enrichment.get("issue_cv_id") != issue.comicvine_id
            or enrichment.get("issue_id") != issue.local_id
            or enrichment.get("library_file_id") != binding.library_file_id
        ):
            return None
    return digest


def _placement_digest(
    target: ArchiveMetadataTarget,
    imported_id: int,
    action: dict[str, object],
    signature: dict[str, object],
) -> str | None:
    digest = signature.get("content_digest")
    if (
        type(action.get("imported_file_id")) is not int
        or action["imported_file_id"] != imported_id
        or action.get("library_file_id") != target.binding.library_file_id
        or action.get("storage_mode") != "managed"
        or action.get("transfer_method") != "copy"
        or action.get("converted") is not False
        or action.get("embedded_comicinfo_updated") is not True
        or "metadata_publication" in action
        or action.get("destination_path") != str(target.path)
        or action.get("destination_signature") != signature
        or signature.get("schema_version") != 1
        or signature.get("resolved_path") != str(target.path)
        or (signature.get("size"), signature.get("mtime_ns")) != target.fingerprint[2:4]
        or signature.get("content_digest_algorithm") != "sha256"
        or not isinstance(digest, str)
        or len(digest) != 64
    ):
        return None
    return digest


async def _original_backfill(session: AsyncSession, issue_id: int, cv_id: int) -> bool:
    events = (
        await session.execute(
            select(
                IssueIdentityEvent.external_id,
                IssueIdentityEvent.evidence_kind,
                IssueIdentityEvent.verification_state,
            )
            .where(
                IssueIdentityEvent.issue_id == issue_id,
                IssueIdentityEvent.identity_namespace == IdentityNamespace.COMICVINE,
            )
            .limit(2)
        )
    ).all()
    if events != [
        (str(cv_id), IdentityEvidenceKind.LEGACY_BACKFILL, IdentityVerificationState.VERIFIED)
    ]:
        return False
    return (
        await session.scalar(
            select(IssueExternalIdentity.id).where(
                IssueExternalIdentity.issue_id == issue_id,
                IssueExternalIdentity.identity_namespace == IdentityNamespace.COMICVINE,
                IssueExternalIdentity.external_id == str(cv_id),
                IssueExternalIdentity.evidence_kind == IdentityEvidenceKind.LEGACY_BACKFILL,
                IssueExternalIdentity.verification_state == IdentityVerificationState.VERIFIED,
                IssueExternalIdentity.revision == 1,
            )
        )
        is not None
    )
