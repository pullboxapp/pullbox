"""Prove ComicInfo came from an unchanged managed import."""

from sqlalchemy import String, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.core.release_parser import anniversary_ordinal, parse_release_title
from pullbox.core.source_metadata import import_web_ids
from pullbox.models import Issue, LibraryFile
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
from pullbox.models.issue import IssueType
from pullbox.models.metadata_identity import IssueExternalIdentity, IssueIdentityEvent
from pullbox.services.archive_metadata_binding import ArchiveMetadataTarget
from pullbox.services.import_file_edit_history import EDIT_KEY


async def legacy_import_digest(
    session: AsyncSession,
    target: ArchiveMetadataTarget,
    *,
    previous: int | None = None,
    require_matched_issue: bool = False,
    require_single_comicinfo: bool = False,
    original_title: str | None = None,
) -> str | None:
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
                LibraryFile.file_hash,
                ImportJobAction.payload,
            )
            .join(LibraryFile, LibraryFile.id == ImportedFile.library_file_id)
            .join(ImportedSeries, ImportedSeries.id == ImportedFile.import_series_id)
            .join(ImportJob, ImportJob.id == ImportedFile.import_job_id)
            .join(ImportJobAction, ImportJobAction.import_job_id == ImportJob.id)
            .where(
                LibraryFile.id == binding.library_file_id,
                ImportedFile.status == ImportedFileStatus.IMPORTED,
                ImportedFile.matched_issue_id == issue.local_id,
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
    imported, naming, signature, saved_digest, action = rows[0]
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

    if imported.issue_number_raw != issue.values.issue_number_text and not (
        require_matched_issue
        and not require_single_comicinfo
        and previous is None
        and issue.values.issue_number_text == "1"
        and parent.get("title") == series.values.title
        and _anniversary_one_shot(imported, series.values.title, issue.comicvine_id)
    ):
        return None

    if require_single_comicinfo:
        source = diagnostics.get("source_metadata")
        if (
            not imported.has_comicinfo
            or not isinstance(source, dict)
            or source.get("archive_metadata_loaded") is not True
            or source.get("has_comicinfo") is not True
            or type(source.get("comicinfo_entry_count")) is not int
            or source["comicinfo_entry_count"] != 1
        ):
            return None

    provisional = imported.match_method == "import_reconcile_provisional_issue"
    if original_title is not None and (not provisional or parent.get("title") != original_title):
        return None
    if provisional and require_matched_issue:
        return None
    if (
        previous
        and previous > (series.values.issue_count or 0)
        and (not provisional or not await _placeholder_total(session, target, imported, previous))
    ):
        return None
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
        # A later write has its own proof. Never repurpose the rollback signature.
        output = enrichment.get("output_signature")
        if output is not None:
            if not isinstance(output, dict):
                return None
            # Count reconciliation must also prove the old value. Credit reconciliation
            # replays the actual billing and verifies the same output digest independently.
            if (previous is not None or not require_matched_issue) and (
                type(enrichment.get("output_count")) is not int
                or enrichment["output_count"] != previous
            ):
                return None
            return _current_digest(target, output, saved_digest)
    return _current_digest(target, signature, saved_digest)


def _anniversary_one_shot(imported: ImportedFile, title: str | None, cv_id: int) -> bool:
    """Recognize a historical filename ordinal, never a competing issue designation."""
    if not title or not imported.has_comicinfo or imported.parsed_issue_number != 1:
        return False
    ordinal = anniversary_ordinal(title)
    if not ordinal or imported.issue_number_raw != ordinal[:-2]:
        return False
    source = imported.diagnostics.get("source_metadata")
    if not isinstance(source, dict):
        return False
    old = source.get("filename_parse")
    comic = source.get("comicinfo")
    if (
        source.get("archive_metadata_loaded") is not True
        or source.get("has_comicinfo") is not True
        or not isinstance(old, dict)
        or old.get("issue_type") != IssueType.ONE_SHOT
        or old.get("issue_number") != int(imported.issue_number_raw)
        or old.get("issue_number_text") != ordinal
        or not isinstance(comic, dict)
        or comic.get("series") != title
        or comic.get("number") != "1"
        or not isinstance(comic.get("web"), str)
        or import_web_ids(comic["web"])[0] != cv_id
    ):
        return False
    parsed = parse_release_title(imported.file_name)
    return bool(
        parsed
        and parsed.issue_type == IssueType.ONE_SHOT
        and not parsed.is_pack
        and parsed.issue_number is None
        and anniversary_ordinal(parsed.series_name or "") == ordinal
    )


def _current_digest(
    target: ArchiveMetadataTarget, signature: dict[str, object], saved_digest: str | None
) -> str | None:
    if (signature.get("size"), signature.get("mtime_ns")) != target.fingerprint[2:4]:
        return None
    # A saved checksum can corroborate the journal, never substitute for it.
    digest = _signature_digest(target, signature)
    return digest if saved_digest is None or saved_digest == digest else None


def _signature_digest(target: ArchiveMetadataTarget, signature: dict[str, object]) -> str | None:
    digest = signature.get("content_digest")
    if (
        signature.get("schema_version") != 1
        or signature.get("resolved_path") != str(target.path)
        or signature.get("content_digest_algorithm") != "sha256"
        or not isinstance(digest, str)
        or len(digest) != 64
    ):
        return None
    return digest


async def _placeholder_total(
    session: AsyncSession, target: ArchiveMetadataTarget, imported: ImportedFile, previous: int
) -> bool:
    """Reconstruct the old max-number bug only for an intact, complete import group."""
    series = target.binding.metadata.series
    count = series.values.issue_count
    if (
        not count
        or previous <= count
        or not imported.parsed_issue_number
        or imported.diagnostics.get("target_issue_number") != imported.parsed_issue_number
    ):
        return False
    group = await session.get(ImportedSeries, imported.import_series_id, populate_existing=True)
    if not group or group.cv_issue_count is not None or group.files_imported != count:
        return False
    # Every distinct imported number must still resolve to its original library issue.
    members = (
        select(ImportedFile)
        .join(Issue, Issue.id == ImportedFile.matched_issue_id)
        .where(
            ImportedFile.import_job_id == imported.import_job_id,
            ImportedFile.import_series_id == group.id,
            ImportedFile.status == ImportedFileStatus.IMPORTED,
            Issue.series_id == series.local_id,
            Issue.issue_number_text == ImportedFile.issue_number_raw,
            Issue.issue_number == ImportedFile.parsed_issue_number,
        )
    )
    total, distinct, highest = (
        await session.execute(
            members.with_only_columns(
                func.count(ImportedFile.id),
                func.count(ImportedFile.matched_issue_id.distinct()),
                func.max(ImportedFile.parsed_issue_number),
            )
        )
    ).one()
    if total != count or distinct != count or highest != previous:
        return False
    high = await session.scalar(
        members.where(ImportedFile.issue_number_raw == str(previous)).execution_options(
            populate_existing=True
        )
    )
    return bool(
        high
        and high.match_method == "import_reconcile_provisional_issue"
        and high.matched_issue_cv_id is None
        and high.comicvine_issue_id is None
        and isinstance(high.diagnostics, dict)
        and high.diagnostics.get("kind") == "provider_missing_issue_placeholder"
        and high.diagnostics.get("target_issue_number") == previous
        and high.diagnostics.get("target_series_issue_count") is None
    )


def _placement_digest(
    target: ArchiveMetadataTarget,
    imported_id: int,
    action: dict[str, object],
    signature: dict[str, object],
) -> str | None:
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
    ):
        return None
    return _signature_digest(target, signature)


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
