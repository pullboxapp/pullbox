"""Selected-field series jobs share the guarded issue writer, not another file lifecycle."""

from typing import Any
from uuid import UUID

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
    pair = False
    if plan.mode == "sync":
        from pullbox.services.metadata_sync import (
            _expected,
            enabled,
            pair_review_reason,
            safe_sync_correction,
        )
        from pullbox.services.metadata_sync_identity import verify_embedded_issue

        async with context["factory"]() as session:
            if (
                not await enabled(session)
                or await series_key(session, plan.series_id) != plan.series_key
            ):
                raise ArchiveMetadataRenderError("approval_changed")
            inspect_fields = REFRESH_FIELDS if plan.refresh_paths is not None else plan.fields
            verified = False
            rating_conflict = False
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
                    if rating_conflict and not prepared.comicinfo_corrections.intersection(
                        {"issue.age_rating", "issue.content_rating"}
                    ):
                        raise ArchiveMetadataRenderError("unreconciled_field", "xml.AgeRating")
                    break
                except ArchiveMetadataRenderError as exc:
                    # Only a full refresh can check issue-level evidence for a missing rating.
                    if (
                        not pair
                        and plan.refresh_paths is not None
                        and exc.code == "unreconciled_field"
                        and exc.field == "xml.AgeRating"
                    ):
                        rating_conflict = pair = True
                        continue
                    if not pair and exc.code == "propagation_pair_required":
                        pair = True
                        continue
                    if (
                        not verified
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
            if pair and (reason := pair_review_reason(prepared)):
                return ProcessedItem(
                    item_data["id"],
                    ItemResult.FAILED,
                    error_message=reason,
                    after_state={"file_name": prepared.preview.file_name},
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
            if not changes:
                return ProcessedItem(
                    item_data["id"], ItemResult.COMPLETED, after_state={"outcome": "current"}
                )
            expected = _expected(prepared.target.binding.metadata.series.values)
            if not pair and any(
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
                for change in changes
                if not safe_sync_correction(prepared, change)
            ):
                return ProcessedItem(
                    item_data["id"],
                    ItemResult.FAILED,
                    error_message=(
                        "The comic contains a different value. "
                        "Review the file changes before replacing it."
                    ),
                    after_state={
                        "file_name": prepared.preview.file_name,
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
    assert review_key is not None
    try:
        outcome = await write_file_metadata(
            context["factory"],
            target.issue_id,
            review_key,
            UUID(target.operation_id),
            limit=context["limit"],
            check_control=check_control,
            progress=progress,
            job_id=job_id,
            propagation_fields=None if pair else write_fields,
            automatic_pair=pair,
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
