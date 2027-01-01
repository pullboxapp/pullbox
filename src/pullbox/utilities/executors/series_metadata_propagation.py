"""Selected-field series jobs share the guarded issue writer, not another file lifecycle."""

import asyncio
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from pullbox.core.exceptions import JobCancelledError
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.schemas.series_metadata_propagation import PropagationPlan, PropagationTarget
from pullbox.services.archive_metadata_binding import ArchiveMetadataBindingError
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.archive_metadata_rendering import ArchiveMetadataRenderError
from pullbox.services.issue_file_metadata import (
    PROPAGATION_REVIEW_MESSAGE,
    file_metadata_error,
    prepare_file_metadata,
    preserve_edition_format,
    write_file_metadata,
)
from pullbox.services.series_metadata_propagation import PUBLICATION_REVIEW, read_plan, series_key
from pullbox.services.series_metadata_propagation_rendering import (
    REFRESH_FIELDS,
    REFRESH_ISSUE_FIELDS,
    ProtectedPublicationTitlesError,
)
from pullbox.utilities.base_executor import ItemResult, ProcessedItem
from pullbox.utilities.executors.archive_metadata_staging import ArchiveMetadataStagingError


async def _log_sync_attention(
    result: ProcessedItem,
    job_id: str,
    plan: PropagationPlan,
    target: PropagationTarget,
    context: dict[str, Any],
    error: Exception | None,
) -> None:
    title = "Unknown series"
    provider_ids: dict[str, str] = {}
    try:
        async with context["factory"]() as session:
            rows = (
                await session.execute(
                    select(
                        Series.title,
                        IssueExternalIdentity.identity_namespace,
                        IssueExternalIdentity.external_id,
                    )
                    .select_from(Series)
                    .outerjoin(
                        Issue, (Issue.series_id == Series.id) & (Issue.id == target.issue_id)
                    )
                    .outerjoin(IssueExternalIdentity, IssueExternalIdentity.issue_id == Issue.id)
                    .where(Series.id == plan.series_id)
                )
            ).all()
            for name, namespace, external_id in rows:
                title = " ".join(name.split())[:160]
                if namespace is not None:
                    provider_ids[str(namespace)] = " ".join(external_id.split())[:64]
    except SQLAlchemyError:
        # Diagnostics must never replace the original failure if the database is unavailable.
        pass

    reason = result.warning_message or result.error_message
    fields = result.after_state.get("fields", [])
    if isinstance(
        error,
        (
            ArchiveMetadataBindingError,
            ArchiveMetadataRenderError,
            ArchivePublicationError,
            ArchiveMetadataStagingError,
        ),
    ):
        code = error.code
        if code == "archive_decompressed_size":
            reason = f"{reason} Limit: {context['limit']:,} bytes."
        if isinstance(error, ArchiveMetadataRenderError) and error.field and not fields:
            fields = [error.field]
    elif error is not None:
        code = type(error).__name__
        reason = "File synchronization failed."
    elif result.after_state.get("size_review"):
        code = "archive_decompressed_size"
        size = result.after_state["size_review"]["expanded_bytes"]
        reason = f"{reason} Expanded: {size:,} bytes. Limit: {context['limit']:,} bytes."
    elif result.after_state.get("changes"):
        code = "existing_value_differs"
        fields = fields or [change["field"] for change in result.after_state["changes"]]
    else:
        code = result.after_state.get("outcome", "metadata_review")
    size_details = {}
    if code == "archive_decompressed_size":
        size_details["limit_bytes"] = context["limit"]
        if offer := result.after_state.get("size_review"):
            size_details["expanded_bytes"] = offer["expanded_bytes"]
    links = ", ".join(f"{key}: {value}" for key, value in sorted(provider_ids.items()))
    label = " ".join(target.label.split())
    message = (
        f"{title}, {label} (series {plan.series_id}, issue {target.issue_id}, "
        f"file {target.file_id}; {links or 'no provider IDs available'}): [{code}] {reason}"
    )
    result.log_entries.append(
        (
            "WARNING" if result.result == ItemResult.SKIPPED else "ERROR",
            message,
            {
                "run_id": job_id,
                "phase": "files",
                "action": "issue",
                "reason": reason,
                "retryable": False,
                **size_details,
                "series_id": plan.series_id,
                "series_title": title,
                "issue_id": target.issue_id,
                "issue_number": label.removeprefix("Issue "),
                "file_id": target.file_id,
                "provider_ids": provider_ids,
                "error_code": code,
                "fields": fields,
            },
        )
    )


async def process_projection(
    item_data: dict[str, Any],
    config: dict[str, Any],
    context: dict[str, Any],
    check_control: Any,
    progress: Any,
    job_id: str,
) -> ProcessedItem:
    plan = read_plan(config)
    target = plan.targets[item_data["target_index"]]
    error: Exception | None = None
    try:
        result = await _project(item_data, plan, target, context, check_control, progress, job_id)
    except (JobCancelledError, asyncio.CancelledError):
        raise
    except Exception as exc:
        if plan.mode != "sync":
            raise
        error = exc
        result = ProcessedItem(
            item_data["id"], ItemResult.FAILED, error_message=file_metadata_error(exc)
        )
    if plan.mode == "sync" and result.result == ItemResult.SKIPPED and result.warning_message:
        await _log_sync_attention(result, job_id, plan, target, context, error)
    if plan.mode == "sync" and result.result == ItemResult.FAILED:
        # A protected difference is a decision for the user, not a failed file write.
        if isinstance(error, ArchiveMetadataRenderError):
            if error.code == "catalog_count_review":
                result.after_state["fields"] = ["series.issue_count"]
            elif error.code == "resource_metadata_change" and error.field == "publisher":
                result.after_state["fields"] = ["series.publisher"]
        if (
            (
                isinstance(error, ArchiveMetadataRenderError)
                and error.code in {"unreconciled_field", "library_value_conflict"}
            )
            or "fields" in result.after_state
            or "changes" in result.after_state
        ):
            result.result = ItemResult.SKIPPED
            result.warning_message = result.error_message
            result.error_message = None
            result.after_state.update(outcome="attention", reason=result.warning_message)
        await _log_sync_attention(result, job_id, plan, target, context, error)
    return result


def _rescan_review(item_id: str, reason: str) -> ProcessedItem:
    return ProcessedItem(
        item_id,
        ItemResult.SKIPPED,
        warning_message=reason,
        after_state={"outcome": "attention", "reason": reason},
    )


async def _project(
    item_data: dict[str, Any],
    plan: PropagationPlan,
    target: PropagationTarget,
    context: dict[str, Any],
    check_control: Any,
    progress: Any,
    job_id: str,
) -> ProcessedItem:
    await check_control()
    if plan.mode == "preview":
        async with context["factory"]() as session:
            if await series_key(session, plan.series_id) != plan.series_key:
                raise ArchiveMetadataRenderError("approval_changed")
            try:
                prepared = await prepare_file_metadata(
                    session,
                    target.issue_id,
                    propagation_fields=frozenset(plan.fields),
                    expected_series_id=plan.series_id,
                )
            except ProtectedPublicationTitlesError as exc:
                return ProcessedItem(
                    item_data["id"],
                    ItemResult.FAILED,
                    error_message=file_metadata_error(exc),
                    after_state={
                        "protected_titles": {
                            "entries": [row.model_dump() for row in exc.entries],
                            "not_shown": exc.not_shown,
                        }
                    },
                )
        data = prepared.preview.model_dump(mode="json")
        data["outcome"] = "current" if prepared.preview.unchanged else "ready"
        return ProcessedItem(item_data["id"], ItemResult.COMPLETED, after_state=data)
    review_key = target.review_key
    write_fields: frozenset[str] = plan.fields
    pair = target.rescan_key is not None
    limit = context["limit"]
    if plan.mode == "sync":
        from pullbox.core.file_safety import get_archive_size_limit_bytes
        from pullbox.services.metadata_sync import (
            _expected,
            change_review,
            enabled,
            pair_review,
            safe_sync_correction,
        )
        from pullbox.services.metadata_sync_identity import verify_embedded_issue
        from pullbox.services.metadata_sync_size import approved_sync_limit, measure_size_review

        async with context["factory"]() as session:
            if not await enabled(session):
                if target.rescan_key:
                    return _rescan_review(
                        item_data["id"],
                        "Synchronize comic files was turned off in Metadata settings. "
                        "The registered file was not changed.",
                    )
                raise ArchiveMetadataRenderError("approval_changed")
            if await series_key(session, plan.series_id) != plan.series_key:
                raise ArchiveMetadataRenderError("approval_changed")
            inspect_fields = REFRESH_FIELDS if plan.refresh_paths is not None else plan.fields
            verified = False
            rating_conflict: ArchiveMetadataRenderError | None = None
            while True:
                try:
                    prepared = await prepare_file_metadata(
                        session,
                        target.issue_id,
                        propagation_fields=None if pair else inspect_fields,
                        expected_series_id=plan.series_id,
                        check_catalog_count=plan.refresh_paths is not None,
                        automatic_pair=pair,
                    )
                    if (
                        rating_conflict
                        and not prepared.recovered_rating
                        and "issue.content_rating" not in prepared.comicinfo_corrections
                    ):
                        raise rating_conflict
                    break
                except ArchiveMetadataRenderError as exc:
                    # Only a full refresh can check issue-level evidence for a missing rating.
                    if (
                        not pair
                        and plan.refresh_paths is not None
                        and exc.code in {"unreconciled_field", "library_value_conflict"}
                        and exc.field == "xml.AgeRating"
                    ):
                        rating_conflict = exc
                        pair = True
                        continue
                    # Only a full refresh may reconcile issue summaries. A
                    # series-only edit must stay within its approved fields.
                    if not pair and (
                        exc.code == "propagation_pair_required"
                        or (
                            plan.refresh_paths is not None
                            and exc.code == "unreconciled_field"
                            and exc.field == "issue.description"
                        )
                    ):
                        pair = True
                        continue
                    if (
                        not verified
                        and not target.rescan_key
                        and exc.code == "unverified_identity"
                        and target.file_id is not None
                    ):
                        await check_control()
                        # A new series link would invalidate every sibling's approved plan.
                        verified = await verify_embedded_issue(
                            session,
                            plan.series_id,
                            target.issue_id,
                            target.file_id,
                            allow_parent_links=False,
                        )
                        if (
                            verified
                            and await series_key(session, plan.series_id) == plan.series_key
                        ):
                            continue
                    raise
            if prepared.preview.file_id != target.file_id or plan.previous_xml is None:
                raise ArchiveMetadataRenderError("approval_changed")
            if target.rescan_key:
                from pullbox.services.rescan_sync import still_matches

                if not await still_matches(session, target, prepared.target):
                    return _rescan_review(
                        item_data["id"],
                        "The registered comic changed after Rescan. "
                        "Check the file and rescan the folder before syncing.",
                    )
            # A full refresh can fall back to paired review solely to preserve
            # a verified file format. No write needs approval if it already matches.
            if (
                pair
                and prepared.preview.ready
                and prepared.preview.unchanged
                and not prepared.library_only
                and not prepared.preview.changes
                and not prepared.preview.conflicts
                and not prepared.preview.rating_confirmation
                and not prepared.preview.converts_to_cbz
                and not prepared.preview.provider_ids
            ):
                return ProcessedItem(
                    item_data["id"], ItemResult.COMPLETED, after_state={"outcome": "current"}
                )
            if pair and (review := pair_review(prepared)):
                return ProcessedItem(
                    item_data["id"],
                    ItemResult.FAILED,
                    error_message=review.reason,
                    after_state={
                        "file_name": prepared.preview.file_name,
                        "fields": list(review.fields),
                    },
                )
            changes = prepared.preview.changes
            if prepared.previous_catalog_count is not None:
                write_fields = write_fields | {"issue_count"}
                inspect_fields = inspect_fields | {"issue_count"}
            if not pair and plan.refresh_paths is not None:
                write_fields = write_fields.union(REFRESH_ISSUE_FIELDS)
                ci, mi = "ComicInfo/Format[1]", "MetronInfo/Series[1]/Format[1]"
                old = {row.field: row.before for row in changes}
                if (
                    ci not in plan.refresh_paths
                    and mi not in plan.refresh_paths
                    and preserve_edition_format(
                        prepared.target.binding.metadata, old.get(ci), old.get(mi)
                    )
                ):
                    write_fields = write_fields - {"format"}
                    changes = [row for row in changes if row.field not in {ci, mi}]
            if not changes and not prepared.library_only:
                return ProcessedItem(
                    item_data["id"], ItemResult.COMPLETED, after_state={"outcome": "current"}
                )
            expected = _expected(prepared.target.binding.metadata.series.values)
            blocked = [
                change
                for change in changes
                if not pair
                and not safe_sync_correction(prepared, change)
                and (
                    (
                        plan.refresh_paths is not None
                        and change.field not in plan.refresh_paths
                        and not (
                            change.before is None
                            and change.after is not None
                            and expected.get(change.field) == change.after
                        )
                    )
                    or (
                        change.before is not None
                        and plan.previous_xml.get(change.field) != change.before
                    )
                )
            ]
            if blocked:
                review = change_review(blocked)
                return ProcessedItem(
                    item_data["id"],
                    ItemResult.FAILED,
                    error_message=review.reason,
                    after_state={
                        "file_name": prepared.preview.file_name,
                        "fields": list(review.fields),
                        "changes": [row.model_dump() for row in changes],
                    },
                )
            if not pair and inspect_fields != write_fields:
                # Bind the write and its recovery receipt to the smaller approved projection.
                narrowed = await prepare_file_metadata(
                    session,
                    target.issue_id,
                    propagation_fields=write_fields,
                    expected_series_id=plan.series_id,
                )
                if narrowed.target != prepared.target or narrowed.preview.changes != changes:
                    raise ArchiveMetadataRenderError("approval_changed")
                prepared = narrowed
            review_key = prepared.preview.review_key
            if plan.size_approval:
                try:
                    limit = await approved_sync_limit(
                        plan.size_approval,
                        prepared.target,
                        review_key,
                        await get_archive_size_limit_bytes(session),
                    )
                except ValueError:
                    raise ArchiveMetadataRenderError("approval_changed") from None
    assert review_key is not None
    try:
        outcome = await write_file_metadata(
            context["factory"],
            target.issue_id,
            review_key,
            UUID(target.operation_id),
            limit=limit,
            check_control=check_control,
            progress=progress,
            job_id=job_id,
            propagation_fields=None if pair else write_fields,
            automatic_pair=pair,
            series_sync=plan.mode == "sync",
            include_rescan=plan.include_rescan,
            remember_size_limit=(
                plan.size_approval.limit_bytes
                if plan.remember_size and plan.size_approval
                else None
            ),
        )
    except ArchiveMetadataStagingError as exc:
        if plan.mode != "sync" or plan.size_approval or exc.code != "archive_decompressed_size":
            raise
        offer = await asyncio.to_thread(measure_size_review, prepared.target, review_key, limit)
        if offer is None:
            raise
        return ProcessedItem(
            item_data["id"],
            ItemResult.FAILED,
            error_message=file_metadata_error(exc),
            after_state={
                "file_name": prepared.preview.file_name,
                "size_review": offer.model_dump(),
            },
        )
    except ArchivePublicationError as exc:
        if exc.code not in {PUBLICATION_REVIEW, "propagation_publication_review"}:
            raise
        return ProcessedItem(
            item_data["id"],
            ItemResult.FAILED,
            error_message=PROPAGATION_REVIEW_MESSAGE,
            after_state={"outcome": PUBLICATION_REVIEW},
        )
    return ProcessedItem(
        item_data["id"],
        ItemResult.COMPLETED,
        after_state={"outcome": "current" if outcome == "unchanged" else "written"},
    )
