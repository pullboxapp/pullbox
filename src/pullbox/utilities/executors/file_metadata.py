"""One approved paired write using the existing durable utility lifecycle."""

from __future__ import annotations

import asyncio
import re
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker

from pullbox.core.exceptions import JobCancelledError
from pullbox.core.file_safety import get_archive_size_limit_bytes
from pullbox.core.log_sanitizer import sanitize_log_string
from pullbox.schemas.issue_file_metadata import FileMetadataReview
from pullbox.schemas.issue_metadata_editor import (
    IssueMetadataEditorReview,
    ManagedIssueReview,
    RefreshedIssueReview,
)
from pullbox.services.issue_file_metadata import file_metadata_error, write_file_metadata
from pullbox.services.issue_metadata_override_release import RELEASE_OUTCOME, released_override
from pullbox.services.operation_progress import (
    OperationItemProgress,
    OperationProgressMeasure,
    publish_operation_progress,
)
from pullbox.services.series_metadata_editor import read_editor_plan, run_series_editor_target
from pullbox.services.utility_operation_progress import build_utility_operation_update
from pullbox.utilities.base_executor import ExecutionMode, ItemResult, JobExecutor, ProcessedItem
from pullbox.utilities.import_guards import ensure_no_active_import_file_mutation
from pullbox.utilities.models import JobState, UtilityJob, UtilityJobItem


def _editor(job: dict[str, Any]) -> IssueMetadataEditorReview:
    if "recovery_pending_id" in job:
        return IssueMetadataEditorReview.model_validate(job["editor"])
    if isinstance(job["editor"], dict) and "refreshed_fields" in job["editor"]:
        return RefreshedIssueReview.model_validate(job["editor"])
    return ManagedIssueReview.model_validate(job["editor"])


class FileMetadataExecutor(JobExecutor):
    execution_mode = ExecutionMode.ASYNC

    def validate_config(self, job_config: dict[str, Any]) -> list[str]:
        if "library_sync" in job_config:
            from pullbox.services.library_sync import Projection

            try:
                targets = [Projection.model_validate(t) for t in job_config["library_sync"]]
                if (
                    set(job_config) != {"library_sync", "owner", "preview_id"}
                    or not targets
                    or len({t.target for t in targets}) != len(targets)
                ):
                    raise ValueError
            except (TypeError, ValueError):
                return ["Review a new synchronization preview."]
            return []
        if "series_propagation" in job_config:
            from pullbox.services.series_metadata_propagation import read_plan

            try:
                read_plan(job_config)
            except (ValueError, TypeError, KeyError):
                return ["Preview the series comic metadata before writing."]
            return []
        if "series_editor" in job_config:
            try:
                read_editor_plan(job_config)
            except (ValueError, TypeError):
                return ["Review the saved series metadata plan before retrying."]
            return []
        metadata_config = {
            key: value for key, value in job_config.items() if key != "recovery_pending_id"
        }
        if "recovery_pending_id" in job_config and (
            type(job_config["recovery_pending_id"]) is not int
            or job_config["recovery_pending_id"] <= 0
        ):
            return ["Choose a pending metadata recovery."]
        allowed_keys = [
            {"issue_id", "review_key"},
            {"issue_id", "review_key", "choices"},
            {"issue_id", "review_key", "editor"},
        ]
        if "recovery_pending_id" in job_config:
            allowed_keys.append({"issue_id", "review_key", "editor", "choices"})
        elif job_config.get("automatic_pair") is True:
            allowed_keys.append({"issue_id", "review_key", "automatic_pair"})
        if (
            set(metadata_config) not in allowed_keys
            or type(job_config.get("issue_id")) is not int
            or job_config["issue_id"] <= 0
            or not isinstance(job_config.get("review_key"), str)
            or not re.fullmatch(r"[a-f0-9]{64}", job_config["review_key"])
        ):
            return ["Choose an issue and approve its current file metadata preview."]
        try:
            choices = FileMetadataReview(choices=job_config.get("choices", {})).choices
            if "editor" in job_config:
                editor = _editor(job_config)
                if (
                    not editor.edits
                    and "recovery_pending_id" not in job_config
                    and not (isinstance(editor, ManagedIssueReview) and editor.sync_file)
                ):
                    return ["Select at least one issue field to update."]
                if any(not key.startswith("series.") for key in choices):
                    return ["Use the issue editor to resolve issue field differences."]
        except ValidationError:
            return ["Review the metadata choices before writing."]
        return []

    async def build_job_context(self, session: Any, job_config: dict[str, Any]) -> dict[str, Any]:
        errors = self.validate_config(job_config)
        if errors:
            raise ValueError(errors[0])
        if "series_editor" in job_config:
            return {"factory": async_sessionmaker(session.bind, expire_on_commit=False)}
        await ensure_no_active_import_file_mutation(session)
        return {
            "factory": async_sessionmaker(session.bind, expire_on_commit=False),
            "limit": await get_archive_size_limit_bytes(session),
        }

    async def generate_items(
        self, job_config: dict[str, Any], job_context: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        if "library_sync" in job_config:
            return [
                {"operation": "library_sync", "target_index": i}
                for i in range(len(job_config["library_sync"]))
            ]
        if "series_propagation" in job_config:
            from pullbox.services.series_metadata_propagation import read_plan

            return [
                {"operation": "series_propagation", "target_index": index}
                for index, _ in enumerate(read_plan(job_config).targets)
            ]
        if "series_editor" in job_config:
            plan = read_editor_plan(job_config)
            return [
                {
                    "operation": "series_sidecar",
                    "target_index": index,
                    "file_path": str(target.location.directory),
                }
                for index, target in enumerate(plan.targets)
                if target.read.action in {"create", "update"}
            ] or [{"operation": "series_metadata_saved"}]
        return [{"operation": "file_metadata"}]

    def process_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        raise RuntimeError("Metadata publication requires the async executor")

    async def process_item_async(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        context = job_context or {}
        factory = context["factory"]
        if "series_editor" in job_config:
            plan = read_editor_plan(job_config)
            if item_data["operation"] == "series_metadata_saved":
                return ProcessedItem(
                    item_data["id"], ItemResult.COMPLETED, after_state={"library_saved": True}
                )
            sidecar_job_id: str | None = None
            try:
                async with factory() as session:
                    item = await session.get(UtilityJobItem, item_data["id"])
                    job = await session.get(UtilityJob, item.job_id) if item else None
                    if job is None or job.state != JobState.RUNNING:
                        raise JobCancelledError(
                            "Sidecar writing stopped; library metadata is saved."
                        )
                    sidecar_job_id = job.id
                    series_outcome = await run_series_editor_target(
                        session, plan, item_data["target_index"]
                    )
                if series_outcome["outcome"] == "saved":
                    return ProcessedItem(
                        item_data["id"],
                        ItemResult.COMPLETED,
                        after_state={"library_saved": True, **series_outcome},
                    )
                reason = str(series_outcome["reason"] or "Check the folder and try again.")
            except (JobCancelledError, asyncio.CancelledError):
                return ProcessedItem(item_data["id"], ItemResult.CANCELLED)
            except (ValueError, OSError) as exc:
                series_outcome = {"outcome": "failed"}
                reason = (
                    "Library saved; sidecar is unavailable. Preview again."
                    if isinstance(exc, OSError)
                    else str(exc)
                )
            return ProcessedItem(
                item_data["id"],
                ItemResult.FAILED,
                error_message=sanitize_log_string(reason),
                after_state={"library_saved": True, **series_outcome},
                log_entries=[
                    (
                        "ERROR",
                        f"series.json was not written. {reason}",
                        {
                            "run_id": sidecar_job_id,
                            "series_id": plan.state.series.local_id,
                            "phase": "sidecars",
                            "action": "series",
                            "error_code": "sidecar_write",
                            "target_index": item_data["target_index"],
                            "library_saved": True,
                        },
                    )
                ],
            )
        async with factory() as session:
            item = await session.get(UtilityJobItem, item_data["id"])
            if item is None:
                raise ValueError("Metadata job item was removed")
            job_id = item.job_id
            if (
                "editor" in job_config
                and "recovery_pending_id" not in job_config
                and released_override(item)
            ):
                return ProcessedItem(
                    item.id, ItemResult.COMPLETED, after_state={"outcome": RELEASE_OUTCOME}
                )

        async def check_control() -> None:
            async with factory() as session:
                job = await session.get(UtilityJob, job_id)
                if job is None or job.state != JobState.RUNNING:
                    raise JobCancelledError("Metadata write stopped before publication")
                await ensure_no_active_import_file_mutation(session)

        async def progress(stage: str, current: int, total: int, unit: str) -> None:
            from dataclasses import replace

            async with factory.begin() as session:
                job = await session.get(UtilityJob, job_id)
                if job is None:
                    return
                update = build_utility_operation_update(job)
                ratio = min(current / total, 1) if total else 0
                # Stage-local measurements are real; overall reserves the commit/finalize tail.
                percent = (
                    (5 + 65 * ratio)
                    if stage in {"transferring", "extracting", "rendering"}
                    else (70 + 20 * ratio)
                    if stage == "verifying"
                    else 90
                )
                if "series_propagation" in job_config or "library_sync" in job_config:
                    total_items = max(job.total_items or 1, 1)
                    finished = (
                        (job.completed_items or 0)
                        + (job.failed_items or 0)
                        + (job.skipped_items or 0)
                    )
                    percent = min(99, (finished + percent / 100) / total_items * 100)
                await publish_operation_progress(
                    session,
                    replace(
                        update,
                        phase=stage,
                        message="Rendering comic pages"
                        if stage == "rendering"
                        else "Preparing reconciled metadata"
                        if stage in {"transferring", "extracting"}
                        else "Verifying preserved comic pages",
                        overall=OperationProgressMeasure(percent=percent),
                        item=OperationItemProgress(
                            item_data["id"],
                            job.display_name,
                            stage,
                            measure=OperationProgressMeasure(
                                current=current, total=total, unit=unit
                            ),
                        ),
                    ),
                )

        try:
            from pullbox.services.direct_metadata_recovery import (
                DirectMetadataRecoveryError,
                run_direct_metadata_recovery,
            )

            if "library_sync" in job_config:
                from pullbox.services.library_sync import run_projection

                return await run_projection(
                    item_data, job_config, context, check_control, progress, job_id
                )
            if "series_propagation" in job_config:
                from pullbox.utilities.executors.series_metadata_propagation import (
                    process_projection,
                )

                return await process_projection(
                    item_data, job_config, context, check_control, progress, job_id
                )

            recovery_id = job_config.get("recovery_pending_id")
            editor = _editor(job_config) if "editor" in job_config else None
            if isinstance(editor, RefreshedIssueReview):
                from pullbox.services.metadata_sync import enabled

                async with factory() as session:
                    if not await enabled(session):
                        raise ValueError("Comic file synchronization was turned off.")
            writer = (
                run_direct_metadata_recovery if recovery_id is not None else write_file_metadata
            )
            options: dict[str, Any] = {}
            if job_config.get("automatic_pair"):
                options["automatic_pair"] = True
            outcome = await writer(
                factory,
                recovery_id if recovery_id is not None else job_config["issue_id"],
                job_config["review_key"],
                UUID(item_data["id"]),
                limit=context["limit"],
                check_control=check_control,
                progress=progress,
                job_id=job_id,
                choices=FileMetadataReview(choices=job_config.get("choices", {})).choices,
                editor=editor,
                **options,
            )
            return ProcessedItem(
                item_data["id"],
                ItemResult.COMPLETED,
                after_state={"outcome": outcome},
                log_entries=[
                    (
                        "INFO",
                        "Reconciled metadata complete; comic pages preserved.",
                        {"outcome": outcome},
                    )
                ],
            )
        except (JobCancelledError, asyncio.CancelledError):
            return ProcessedItem(item_data["id"], ItemResult.CANCELLED)
        except Exception as exc:
            reason = (
                str(exc)
                if isinstance(exc, DirectMetadataRecoveryError)
                else file_metadata_error(exc)
            )
            result = ProcessedItem(
                item_data["id"],
                ItemResult.FAILED,
                error_message=sanitize_log_string(reason),
            )
            if "issue_id" in job_config and "recovery_pending_id" not in job_config:
                code = getattr(exc, "code", None)
                result.log_entries.append(
                    (
                        "ERROR",
                        reason,
                        {
                            "run_id": job_id,
                            "issue_id": job_config["issue_id"],
                            "phase": "files",
                            "action": "issue",
                            "error_code": code if isinstance(code, str) else "comic_write",
                            "error_type": type(exc).__name__,
                            "retryable": False,
                        },
                    )
                )
            return result

    def rollback_item(
        self,
        item_data: dict[str, Any],
        job_config: dict[str, Any],
        job_context: dict[str, Any] | None = None,
    ) -> ProcessedItem:
        return ProcessedItem(
            item_data["id"],
            ItemResult.FAILED,
            error_message="Metadata writes do not support utility rollback.",
        )
