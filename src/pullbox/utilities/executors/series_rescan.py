"""Durable background reconciliation of a single series folder."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from sqlalchemy import select

from pullbox.core.file_safety import (
    get_allowed_extensions,
    get_archive_size_limit_bytes,
    is_dangerous_file_blocking_enabled,
)
from pullbox.core.import_file_edition import saved_publication
from pullbox.models.issue import Issue, IssueStatus
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.models.series import Series
from pullbox.services.import_editions import edition_observations
from pullbox.services.import_placement_edition import target_facts
from pullbox.services.manual_import_identity import verified_identities
from pullbox.services.metadata_sync import enabled
from pullbox.services.registered_binding import binding_proofs
from pullbox.services.rescan_checksums import enrichment_records, shared_edition_digests
from pullbox.services.rescan_ownership import policy
from pullbox.services.rescan_size import size_scope
from pullbox.services.rescan_sync import queue_follow_up, sync_candidate
from pullbox.services.series_rescan import plan_series_rescan
from pullbox.services.series_rescan_identity import rescan_targets
from pullbox.services.series_rescan_registration import apply_rescan_match
from pullbox.utilities.base_executor import (
    ApplyResult,
    ExecutionMode,
    FinalizeResult,
    ItemResult,
    JobExecutor,
    JobRunSummary,
    ProcessedItem,
)
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation


class SeriesRescanExecutor(JobExecutor):
    """Inspect off-loop, then apply bounded, revalidated database registrations."""

    execution_mode = ExecutionMode.THREAD

    def validate_config(self, job_config: dict[str, Any]) -> list[str]:
        series_id = job_config.get("series_id")
        if type(series_id) is not int or series_id <= 0 or set(job_config) != {"series_id"}:
            return ["A positive series_id is required; paths are derived from the catalog."]
        return []

    async def build_job_context(self, session: Any, job_config: dict[str, Any]) -> dict[str, Any]:
        errors = self.validate_config(job_config)
        if errors:
            raise ValueError(errors[0])
        await ensure_no_active_import_file_mutation(session)
        series = await session.get(Series, job_config["series_id"])
        if series is None or not series.path:
            raise ValueError(
                "This series has no configured folder. Set its folder before rescanning."
            )
        roots = list(await session.scalars(select(LibraryRoot)))
        issues = list(
            (await session.scalars(select(Issue).where(Issue.series_id == series.id))).all()
        )
        observed = await edition_observations(session, {issue.id for issue in issues})
        targets = await rescan_targets(session, series)
        files = list(
            (
                await session.scalars(
                    select(LibraryFile)
                    .join(
                        Issue,
                        (LibraryFile.issue_id == Issue.id)
                        | (LibraryFile.copy_issue_id == Issue.id),
                    )
                    .where(Issue.series_id == series.id)
                )
            ).all()
        )
        receipts = await enrichment_records(
            session, [f.id for f in files if f.issue_id is not None and not f.file_hash]
        )
        limit = await get_archive_size_limit_bytes(session)
        issue_by_id = {issue.id: issue for issue in issues}
        root_by_id = {root.id: root for root in roots}
        digests = {
            record.id: record.file_hash
            or (receipt.digest if (receipt := receipts.get(record.id)) else None)
            or (record.source_signature or {}).get("content_digest")
            for record in files
        }
        identities = await verified_identities(session, series.id)
        bindings = await binding_proofs(
            session,
            series,
            (
                targets[f.issue_id]
                for f in files
                if f.issue_id in targets
                and issue_by_id[f.issue_id].status == IssueStatus.OWNED
                and f.storage_mode == LibraryFileStorageMode.MANAGED
                and digests[f.id]
                and not (f.naming_snapshot or {}).get("publication")
            ),
            identities,
        )
        return {
            "folder": series.path,
            "shared_editions": await shared_edition_digests(session, series),
            "sync_comics": await enabled(session),
            "identities": identities,
            "roots": [policy(root) for root in roots],
            "series": {
                "id": series.id,
                "title": series.title,
                "year_start": series.year_start,
                "comicvine_id": series.comicvine_id,
                "root_id": series.library_root_id,
            },
            "issues": [
                {
                    "id": issue.id,
                    "target": targets[issue.id],
                    "text": issue.issue_number_text,
                    "cv_id": issue.comicvine_id,
                    "edition": target_facts(
                        issue.issue_type.value, issue.title, observed.get(issue.id, [])
                    ),
                }
                for issue in issues
            ],
            "files": [
                {
                    "id": record.id,
                    "path": record.file_path,
                    "issue_id": record.issue_id,
                    "managed": record.storage_mode == LibraryFileStorageMode.MANAGED,
                    "root_id": record.library_root_id,
                    "generated_name": (record.naming_snapshot or {}).get("target_file_name"),
                    "publication": placed.model_dump(mode="json")
                    if (placed := saved_publication(record.naming_snapshot, record.issue_id))
                    else None,
                    "enrichment": receipts.get(record.id),
                    "digest": digests[record.id],
                    "owned_stat": (record.file_size, record.file_modified_at)
                    if record.storage_mode == LibraryFileStorageMode.MANAGED
                    and record.file_hash
                    and issue_by_id[record.issue_id].status == IssueStatus.OWNED
                    else None,
                    "binding_proof": bindings.get(record.issue_id),
                    "size_scope": size_scope(
                        record,
                        issue_by_id[record.issue_id],
                        root_by_id.get(record.library_root_id),
                        digests[record.id],
                        limit,
                    ),
                }
                for record in files
                if record.issue_id is not None
            ],
            "copy_paths": [
                record.file_path for record in files if record.copy_issue_id is not None
            ],
            "block_dangerous": await is_dangerous_file_blocking_enabled(session),
            "extensions": list(await get_allowed_extensions(session)),
            "max_archive_size": limit,
        }

    async def generate_items(
        self, job_config: dict[str, Any], job_context: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(plan_series_rescan, job_context or {})

    def process_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        return ProcessedItem(item_id=item_data["id"], result=ItemResult.COMPLETED)

    async def apply_item_result(
        self,
        session: Any,
        item: Any,
        item_data: dict[str, Any],
        processed: ProcessedItem,
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None,
        summary: JobRunSummary,
    ) -> ApplyResult:
        outcome, reason = await apply_rescan_match(session, job_config["series_id"], item_data)
        target = None
        if outcome in {"added", "repaired"} and job_context and job_context.get("sync_comics"):
            target = await sync_candidate(session, job_config["series_id"], item_data)
        item.after_state = json.dumps(
            {
                "outcome": outcome,
                "reason": reason,
                "checksum_review": bool(item_data.get("checksum_review")),
                "size_review": item_data.get("size_review"),
                "sync_target": target,
                "issue_id": item_data.get("linked_issue_id") or item_data.get("issue_id"),
                "retry_later": bool(item_data.get("missing") or item_data.get("retry_later")),
            }
        )
        return ApplyResult(
            warning_increment=int(outcome == "review"),
            warning_message=reason if outcome == "review" else None,
        )

    async def finalize_job(
        self,
        session: Any,
        job: Any,
        summary: JobRunSummary,
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None,
    ) -> FinalizeResult:
        return await queue_follow_up(session, job, job_config["series_id"])

    def rollback_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        return ProcessedItem(
            item_id=item_data["id"],
            result=ItemResult.FAILED,
            error_message="Rescans do not support rollback; source files were not changed.",
        )
