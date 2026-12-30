"""Tests for import Step 5 results context loading."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest

from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.issue import Issue
from pullbox.models.library import (
    FileFormat,
    LibraryFile,
    LibraryFileStorageMode,
    LibraryRoot,
    MatchConfidence,
)
from pullbox.models.series import IssueCatalogState, Series
from pullbox.models.story_arc import (
    ImportedStoryArcStatus,
    IssueStoryArc,
    StoryArc,
    StoryArcPlacement,
    StoryArcPlacementMode,
    StoryArcPlacementOwnership,
    StoryArcPlacementState,
    StoryArcResolutionState,
    StoryArcSourceKind,
)
from pullbox.models.story_arc_import import ImportedStoryArc, ImportedStoryArcEntry
from pullbox.models.story_arc_sync import StoryArcSyncWork, StoryArcSyncWorkState
from pullbox.services.import_safety_diagnostics import (
    ImportSafetyCategory,
    build_import_safety_diagnostics,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
async def test_pending_metadata_is_not_an_actionable_failure(db_session) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/imports",
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.COMPLETED,
    )
    db_session.add(job)
    await db_session.flush()
    series = ImportedSeries(
        import_job_id=job.id, raw_series_name="Existing", status=ImportSeriesStatus.IMPORTED
    )
    db_session.add(series)
    await db_session.flush()
    for index, (state, write) in enumerate(
        [
            (ImportedFileStatus.IMPORTED, "pending"),
            (ImportedFileStatus.IMPORTED, "failed"),
            (ImportedFileStatus.IMPORTED, "complete"),
            (ImportedFileStatus.IMPORTED, None),
            (ImportedFileStatus.SKIPPED, "pending"),
        ]
    ):
        db_session.add(
            ImportedFile(
                import_job_id=job.id,
                import_series_id=series.id,
                file_path=f"/imports/{index}.cbz",
                file_name=f"{index}.cbz",
                file_format="cbz",
                status=state,
                diagnostics={"comicinfo_enrichment": {"status": write}} if write else {},
            )
        )
    await db_session.flush()
    context = await load_import_results_context(db_session, job)
    assert context["archive_metadata_pending_count"] == 1
    assert context["archive_metadata_failed_count"] == 1
    assert context["follow_up_group_count"] == 1


@pytest.mark.asyncio
async def test_results_context_counts_optional_mylar_source_cleanup(db_session) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/tmp/mylar.db",
        source_type=ImportSourceType.MYLAR3,
        status=ImportJobStatus.COMPLETED,
    )
    db_session.add(job)
    await db_session.flush()

    counter = AsyncMock(side_effect=[2, 3])
    with patch(
        "pullbox.ui.import_results_context.count_misplaced_source_cleanup_files",
        counter,
    ):
        context = await load_import_results_context(db_session, job)

    assert context["misplaced_source_restore_count"] == 2
    assert context["misplaced_source_duplicate_count"] == 3


@pytest.mark.asyncio
async def test_load_import_results_context_splits_unmatched_queue_counts(
    db_session, tmp_path
) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path=str(tmp_path),
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.COMPLETED,
        total_files_no_match=2,
        series_no_match=1,
    )
    db_session.add(job)
    await db_session.flush()

    imported_series = ImportedSeries(
        import_job_id=job.id,
        raw_series_name="Imported Series",
        file_count=1,
        has_files=True,
        sample_paths=[],
        status=ImportSeriesStatus.IMPORTED,
    )
    unmatched_series = ImportedSeries(
        import_job_id=job.id,
        raw_series_name="Unmatched Series",
        file_count=1,
        has_files=True,
        sample_paths=[],
        status=ImportSeriesStatus.NO_MATCH,
    )
    db_session.add_all([imported_series, unmatched_series])
    await db_session.flush()
    for name in ("imported-no-match.cbz", "unmatched-series-file.cbz"):
        (tmp_path / name).write_bytes(b"x" * 1024)

    db_session.add_all(
        [
            ImportedFile(
                import_job_id=job.id,
                import_series_id=imported_series.id,
                file_path=str(tmp_path / "imported-no-match.cbz"),
                file_name="imported-no-match.cbz",
                file_size=1024,
                file_format="cbz",
                status=ImportedFileStatus.NO_MATCH,
            ),
            ImportedFile(
                import_job_id=job.id,
                import_series_id=unmatched_series.id,
                file_path=str(tmp_path / "unmatched-series-file.cbz"),
                file_name="unmatched-series-file.cbz",
                file_size=1024,
                file_format="cbz",
                status=ImportedFileStatus.NO_MATCH,
            ),
        ]
    )
    await db_session.flush()

    context = await load_import_results_context(db_session, job)

    assert context["files_no_match"] == 2
    assert context["orphaned_file_no_match_count"] == 1
    assert context["identified_series_file_no_match_count"] == 1
    assert context["no_match_count"] == 1
    assert context["unmatched_queue_count"] == 2
    assert context["cleanup_needs_review_count"] == 0
    assert context["follow_up_group_count"] == 2
    recheck = next(
        item
        for item in context["cleanup_action_summaries"]
        if item["action"] == "recheck_deferred_files"
    )
    assert recheck["affected_count"] == 2
    assert recheck["button_label"] == "Recheck files"


@pytest.mark.asyncio
async def test_results_count_retryable_failed_inspection_as_safe_next_step(db_session) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/tmp/comics",
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.COMPLETED,
    )
    db_session.add(job)
    await db_session.flush()
    imported_series = ImportedSeries(
        import_job_id=job.id,
        raw_series_name="Archive Retry",
        status=ImportSeriesStatus.IMPORTED,
    )
    db_session.add(imported_series)
    await db_session.flush()
    db_session.add(
        ImportedFile(
            import_job_id=job.id,
            import_series_id=imported_series.id,
            file_path="/tmp/comics/archive.cbr",
            file_name="archive.cbr",
            file_size=1024,
            file_format="cbr",
            status=ImportedFileStatus.FAILED,
            diagnostics={
                "source_revalidation": {
                    "category": ImportSafetyCategory.ARCHIVE_INSPECTION_FAILED.value,
                    "retryable": True,
                }
            },
        )
    )
    await db_session.flush()

    context = await load_import_results_context(db_session, job)

    assert context["cleanup_safe_action_count"] == 1
    assert context["cleanup_needs_review_count"] == 0
    assert context["cleanup_action_summaries"][0]["action"] == "retry_source_inspection"


@pytest.mark.asyncio
async def test_results_keep_recovery_actions_for_post_completion_failure(db_session) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/tmp/comics",
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.FAILED,
        import_completed_at=datetime.now(UTC),
        error_message="Optional follow-up failed after canonical import completed.",
    )
    db_session.add(job)
    await db_session.flush()
    imported_series = ImportedSeries(
        import_job_id=job.id,
        raw_series_name="Recoverable import",
        status=ImportSeriesStatus.IMPORTED,
    )
    db_session.add(imported_series)
    await db_session.flush()
    db_session.add(
        ImportedFile(
            import_job_id=job.id,
            import_series_id=imported_series.id,
            file_path="/tmp/comics/missing.cbz",
            file_name="missing.cbz",
            file_size=1024,
            file_format="cbz",
            status=ImportedFileStatus.SAFETY_BLOCKED,
            diagnostics={
                "safety_block": build_import_safety_diagnostics(
                    ImportSafetyCategory.SOURCE_MISSING.value,
                    code=ImportSafetyCategory.SOURCE_MISSING.value,
                )
            },
        )
    )
    await db_session.flush()

    context = await load_import_results_context(db_session, job)

    assert context["recovery_actions_available"] is True
    assert context["cleanup_action_summaries"][0]["action"] == "dismiss_missing_references"


@pytest.mark.asyncio
async def test_load_import_results_context_reports_changed_sources_separately(
    db_session,
) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/tmp/comics",
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.COMPLETED,
        total_files_found=2,
        total_files_failed=2,
    )
    db_session.add(job)
    await db_session.flush()

    imported_series = ImportedSeries(
        import_job_id=job.id,
        raw_series_name="Changed Sources",
        file_count=2,
        has_files=True,
        sample_paths=[],
        status=ImportSeriesStatus.FAILED,
    )
    db_session.add(imported_series)
    await db_session.flush()
    db_session.add_all(
        [
            ImportedFile(
                import_job_id=job.id,
                import_series_id=imported_series.id,
                file_path="/tmp/comics/changed.cbz",
                file_name="changed.cbz",
                file_size=1024,
                file_format="cbz",
                status=ImportedFileStatus.FAILED,
                diagnostics={
                    "source_revalidation": {
                        "code": "source_changed",
                        "retryable": True,
                    }
                },
            ),
            ImportedFile(
                import_job_id=job.id,
                import_series_id=imported_series.id,
                file_path="/tmp/comics/failed.cbz",
                file_name="failed.cbz",
                file_size=1024,
                file_format="cbz",
                status=ImportedFileStatus.FAILED,
                error_message="Destination is unavailable.",
            ),
        ]
    )
    await db_session.flush()

    context = await load_import_results_context(db_session, job)

    assert context["files_total"] == 2
    assert context["files_failed"] == 2
    assert context["source_changed_files"] == 1


@pytest.mark.asyncio
async def test_load_import_results_context_counts_pending_catalog_sync(db_session) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/tmp/comics",
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.COMPLETED,
    )
    db_session.add(job)
    await db_session.flush()

    hydrating = Series(
        title="Still Syncing",
        sort_title="Still Syncing",
        monitored=True,
        issue_catalog_state=IssueCatalogState.HYDRATING,
    )
    failed = Series(
        title="Needs Retry",
        sort_title="Needs Retry",
        monitored=True,
        issue_catalog_state=IssueCatalogState.FAILED,
        issue_catalog_error="ComicVine timed out",
    )
    complete = Series(
        title="Already Complete",
        sort_title="Already Complete",
        monitored=True,
        issue_catalog_state=IssueCatalogState.COMPLETE,
    )
    db_session.add_all([hydrating, failed, complete])
    await db_session.flush()

    db_session.add_all(
        [
            ImportedSeries(
                import_job_id=job.id,
                raw_series_name="Still Syncing",
                file_count=1,
                has_files=True,
                sample_paths=[],
                status=ImportSeriesStatus.IMPORTED,
                series_id=hydrating.id,
            ),
            ImportedSeries(
                import_job_id=job.id,
                raw_series_name="Needs Retry",
                file_count=1,
                has_files=True,
                sample_paths=[],
                status=ImportSeriesStatus.IMPORTED,
                series_id=failed.id,
            ),
            ImportedSeries(
                import_job_id=job.id,
                raw_series_name="Already Complete",
                file_count=1,
                has_files=True,
                sample_paths=[],
                status=ImportSeriesStatus.IMPORTED,
                series_id=complete.id,
            ),
        ]
    )
    await db_session.flush()

    context = await load_import_results_context(db_session, job)

    assert context["catalog_sync_pending_count"] == 1
    assert context["catalog_sync_failed_count"] == 1
    assert context["catalog_review_total"] == 1
    from pullbox.ui.import_follow_up import load_import_follow_up_context

    follow_up = await load_import_follow_up_context(
        db_session, view="all", requested_page=1, job_id=job.id
    )
    assert [item.title for item in follow_up["catalog_review_rows"]] == ["Needs Retry"]


@pytest.mark.asyncio
async def test_load_import_results_context_summarizes_rollback_journal_ownership(
    db_session,
) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/tmp/comics",
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.COMPLETED,
        total_files_imported=4,
        total_files_already_owned=1,
    )
    db_session.add(job)
    await db_session.flush()

    db_session.add_all(
        [
            ImportJobAction(
                import_job_id=job.id,
                sequence_no=1,
                phase="import",
                action_type="library_file_registered",
                status=ImportJobActionStatus.COMPLETED,
                payload={"storage_mode": "managed", "transfer_method": "copy"},
            ),
            ImportJobAction(
                import_job_id=job.id,
                sequence_no=2,
                phase="import",
                action_type="library_file_registered",
                status=ImportJobActionStatus.COMPLETED,
                payload={"storage_mode": "referenced", "transfer_method": "leave_in_place"},
            ),
            # Legacy journals did not persist storage_mode. Transfer method remains
            # enough to classify their ownership without loading every payload.
            ImportJobAction(
                import_job_id=job.id,
                sequence_no=3,
                phase="import",
                action_type="library_file_registered",
                status=ImportJobActionStatus.COMPLETED,
                payload={"transfer_method": "copy"},
            ),
            ImportJobAction(
                import_job_id=job.id,
                sequence_no=4,
                phase="import",
                action_type="library_file_registered",
                status=ImportJobActionStatus.ROLLBACK_FAILED,
                payload={"storage_mode": "managed", "transfer_method": "copy"},
                error_message="Destination changed after import.",
            ),
        ]
    )
    await db_session.flush()

    context = await load_import_results_context(db_session, job)

    assert context["managed_artifacts_created"] == 2
    assert context["referenced_files_registered"] == 1
    assert context["rollback_managed_candidates"] == 2
    assert context["rollback_reference_candidates"] == 1
    assert context["rollback_manual_recovery_count"] == 1


@pytest.mark.asyncio
async def test_load_import_results_context_exposes_incomplete_rollback_truth(
    db_session,
) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/tmp/comics",
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.FAILED,
        import_started_at=datetime.now(UTC),
        error_message="Rollback incomplete: 1 action requires manual recovery.",
        progress_snapshot={
            "mode": "rollback",
            "phase": "rollback_incomplete",
            "progress": 50,
            "rollback_action_count": 2,
            "rollback_actions_rolled_back": 1,
            "rollback_manual_recovery_count": 1,
        },
    )
    db_session.add(job)
    await db_session.flush()
    db_session.add_all(
        [
            ImportJobAction(
                import_job_id=job.id,
                sequence_no=1,
                phase="import",
                action_type="series_created",
                status=ImportJobActionStatus.ROLLED_BACK,
            ),
            ImportJobAction(
                import_job_id=job.id,
                sequence_no=2,
                phase="import",
                action_type="library_file_registered",
                status=ImportJobActionStatus.ROLLBACK_FAILED,
                error_message="Destination changed after import.",
            ),
        ]
    )
    await db_session.flush()

    context = await load_import_results_context(db_session, job)

    assert context["can_rollback"] is False
    assert context["rollback_incomplete"] is True
    assert context["rollback_action_count"] == 2
    assert context["rollback_actions_rolled_back"] == 1
    assert context["rollback_manual_recovery_count"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("clean", [True, False])
async def test_recovery_groups_only_known_clean_library_files(
    db_session: AsyncSession,
    clean: bool,
) -> None:
    from pullbox.services.import_file_edit_history import PRESERVED_EDIT_MESSAGE
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/tmp/comics",
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.FAILED,
        progress_snapshot={"mode": "rollback", "clean_library_adoption": clean},
    )
    db_session.add(job)
    await db_session.flush()
    first, second = "/library/A/1.cbz", "/library/B/1.cbz"
    started = "library_file_placement_started"
    registered = "library_file_registered"
    for sequence, (action, fid, path, message) in enumerate(
        [
            (started, 1, first, None),
            (registered, 1, first, "Changed"),
            (started, 2, second, "Changed"),
            (registered, 2, second, "Changed"),
            (registered, None, first, "Missing identity"),
            (started, None, first, "Missing identity"),
            ("series_created", 1, first, "Unrelated"),
            (registered, 3, "/library/C/1.cbz", PRESERVED_EDIT_MESSAGE),
        ],
        start=1,
    ):
        db_session.add(
            ImportJobAction(
                import_job_id=job.id,
                sequence_no=sequence,
                phase="import",
                action_type=action,
                status=ImportJobActionStatus.ROLLBACK_FAILED,
                payload={"imported_file_id": fid, "destination_path": path},
                error_message=message,
            )
        )
    await db_session.flush()
    context = await load_import_results_context(db_session, job)
    assert context["rollback_action_count"] == 8
    assert context["rollback_manual_recovery_count"] == (5 if clean else 8)
    if clean:
        assert context["rollback_recovery_files"] == [first, second]
        assert context["rollback_recovery_message"] == (
            "2 files and 3 other actions require manual recovery."
        )
    else:
        assert not context.get("rollback_recovery_files")


@pytest.mark.asyncio
async def test_clean_library_recovery_preview_counts_all_destinations(
    db_session: AsyncSession,
) -> None:
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/imports",
        source_type=ImportSourceType.MYLAR3,
        status=ImportJobStatus.FAILED,
        progress_snapshot={"mode": "rollback", "clean_library_adoption": True},
    )
    db_session.add(job)
    await db_session.flush()
    paths = [f"/library/{i:02d}/book.cbz" for i in range(12)]
    # Different attempts can share an import ID, but leave different destinations.
    for i, path in enumerate(paths):
        for offset, action in enumerate(
            ("library_file_placement_started", "library_file_registered")
        ):
            db_session.add(
                ImportJobAction(
                    import_job_id=job.id,
                    sequence_no=i * 2 + offset + 1,
                    phase="import",
                    action_type=action,
                    status=ImportJobActionStatus.ROLLBACK_FAILED,
                    payload={"imported_file_id": 1, "destination_path": path},
                )
            )
    await db_session.flush()
    context = await load_import_results_context(db_session, job)
    assert context["rollback_manual_recovery_count"] == 12
    assert context["rollback_manual_recovery_action_count"] == 24
    assert context["rollback_recovery_files"] == paths[:10]


async def _add_story_arc_ownership_journal(
    db_session,  # type: ignore[no-untyped-def]
    job: ImportJob,
    *,
    sequence_start: int,
    include_managed: bool = True,
) -> None:
    root = LibraryRoot(
        name=f"Story Arc results {job.id}",
        path=f"/library/story-arc-results-{job.id}",
        enabled=True,
    )
    series = Series(
        title=f"Story Arc results {job.id}",
        sort_title=f"story arc results {job.id}",
        library_root=root,
    )
    issue = Issue(series=series, issue_number=1, issue_number_text="1")
    library_file = LibraryFile(
        file_path=f"{root.path}/issue.cbz",
        file_name="issue.cbz",
        file_size=123,
        file_format=FileFormat.CBZ,
        file_modified_at=datetime.now(UTC),
        match_confidence=MatchConfidence.HIGH,
        issue=issue,
        library_root=root,
    )
    arc = StoryArc(name=f"Results Arc {job.id}", source_kind=StoryArcSourceKind.MYLAR3)
    membership = IssueStoryArc(
        story_arc=arc,
        issue=issue,
        sequence_number=1,
        source_ordinal=1,
        resolution_state=StoryArcResolutionState.RESOLVED,
        source_kind=StoryArcSourceKind.MYLAR3,
    )
    staged_arc = ImportedStoryArc(
        import_job=job,
        source_kind=StoryArcSourceKind.MYLAR3,
        source_key=f"mylar3:results:{job.id}",
        source_ordinal=1,
        name=arc.name,
        status=ImportedStoryArcStatus.IMPORTED,
        materialized_story_arc=arc,
    )
    staged_entry = ImportedStoryArcEntry(
        imported_story_arc=staged_arc,
        matched_issue=issue,
        materialized_membership=membership,
        source_ordinal=1,
        reading_order=1,
        resolution_state=StoryArcResolutionState.RESOLVED,
        source_kind=StoryArcSourceKind.MYLAR3,
    )
    db_session.add_all([library_file, membership, staged_entry])
    await db_session.flush()

    reference_action = ImportJobAction(
        import_job_id=job.id,
        sequence_no=sequence_start,
        phase="story_arcs",
        action_type="story_arc_referenced_placement_attached",
        status=ImportJobActionStatus.COMPLETED,
        payload={},
    )
    db_session.add(reference_action)
    await db_session.flush()
    reference_placement = StoryArcPlacement(
        issue_story_arc_id=membership.id,
        library_file_id=library_file.id,
        placement_path=f"/imports/story-arc-reference-{job.id}.cbz",
        mode=StoryArcPlacementMode.REFERENCE_ONLY,
        ownership=StoryArcPlacementOwnership.REFERENCED,
        source_kind=StoryArcSourceKind.MYLAR3,
        source_import_job_id=job.id,
        creating_action_id=reference_action.id,
        rendered_reading_order=1,
        state=StoryArcPlacementState.CURRENT,
        last_result={"schema_version": 1, "code": "reference_current"},
    )
    db_session.add(reference_placement)
    await db_session.flush()
    reference_action.payload = {
        "schema_version": 1,
        "journal_state": "completed",
        "placement_id": reference_placement.id,
        "issue_story_arc_id": membership.id,
        "imported_story_arc_entry_id": staged_entry.id,
        "placement_path": reference_placement.placement_path,
        "source_kind": StoryArcSourceKind.MYLAR3.value,
        "source_import_job_id": job.id,
        "expected_after": {"state": "current"},
    }

    async def add_managed(state: StoryArcSyncWorkState, ordinal: int) -> None:
        action = ImportJobAction(
            import_job_id=job.id,
            sequence_no=sequence_start + ordinal,
            phase="story_arc_placements",
            action_type="story_arc_managed_placement_requested",
            status=ImportJobActionStatus.COMPLETED,
            payload={},
        )
        db_session.add(action)
        await db_session.flush()
        generation = f"{ordinal:064x}"
        work = StoryArcSyncWork(
            issue_story_arc_id=membership.id,
            library_file_id=library_file.id,
            origin_import_action_id=action.id,
            origin_import_job_id=job.id,
            origin_imported_story_arc_id=staged_arc.id,
            origin_imported_story_arc_entry_id=staged_entry.id,
            desired_generation=generation,
            source_signature_hash=f"{ordinal + 100:064x}",
            source_file_path=library_file.file_path,
            source_file_size=library_file.file_size,
            source_file_modified_at=library_file.file_modified_at,
            story_arc_revision=1,
            membership_sequence=1,
            policy_schema_version=1,
            state=state,
        )
        db_session.add(work)
        await db_session.flush()
        action.payload = {
            "schema_version": 1,
            "sync_work_id": work.id,
            "membership_id": membership.id,
            "desired_generation": generation,
            "imported_story_arc_id": staged_arc.id,
            "imported_story_arc_entry_id": staged_entry.id,
            "source_import_job_id": job.id,
        }
        if state is StoryArcSyncWorkState.COMPLETED:
            db_session.add(
                StoryArcPlacement(
                    issue_story_arc_id=membership.id,
                    library_file_id=library_file.id,
                    library_root_id=root.id,
                    placement_path=f"{root.path}/arc-{ordinal}.cbz",
                    mode=StoryArcPlacementMode.COPY,
                    ownership=StoryArcPlacementOwnership.MANAGED,
                    source_kind=StoryArcSourceKind.PULLBOX,
                    source_import_job_id=job.id,
                    creating_action_id=action.id,
                    rendered_reading_order=1,
                    policy_schema_version=1,
                    state=StoryArcPlacementState.CURRENT,
                    last_result={"schema_version": 1, "status": "complete"},
                )
            )

    if include_managed:
        await add_managed(StoryArcSyncWorkState.COMPLETED, 1)
        await add_managed(StoryArcSyncWorkState.QUEUED, 2)
    await db_session.flush()


@pytest.mark.asyncio
async def test_reference_only_arc_results_follow_entry_to_its_staged_arc(
    db_session,
) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/imports/mylar.db",
        source_type=ImportSourceType.MYLAR3,
        status=ImportJobStatus.COMPLETED,
    )
    db_session.add(job)
    await db_session.flush()
    await _add_story_arc_ownership_journal(
        db_session,
        job,
        sequence_start=1,
        include_managed=False,
    )

    context = await load_import_results_context(db_session, job)

    assert context["managed_artifacts_created"] == 0
    assert context["referenced_files_registered"] == 1
    assert context["rollback_managed_candidates"] == 0
    assert context["rollback_reference_candidates"] == 1


@pytest.mark.asyncio
async def test_arc_only_results_count_only_completed_verified_story_arc_placements(
    db_session,
) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/imports/mylar.db",
        source_type=ImportSourceType.MYLAR3,
        status=ImportJobStatus.COMPLETED,
    )
    db_session.add(job)
    await db_session.flush()
    await _add_story_arc_ownership_journal(db_session, job, sequence_start=1)

    context = await load_import_results_context(db_session, job)

    assert context["managed_artifacts_created"] == 1
    assert context["referenced_files_registered"] == 1
    assert context["rollback_managed_candidates"] == 1
    assert context["rollback_reference_candidates"] == 1
    assert context["story_arcs_created_count"] == 1
    assert context["story_arcs_follow_up_count"] == 0


@pytest.mark.asyncio
async def test_results_report_unresolved_story_arcs_as_optional_follow_up(
    db_session,
) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/imports/mylar.db",
        source_type=ImportSourceType.MYLAR3,
        status=ImportJobStatus.COMPLETED,
    )
    db_session.add(job)
    await db_session.flush()
    db_session.add(
        ImportedStoryArc(
            import_job=job,
            source_kind=StoryArcSourceKind.FOLDER,
            source_key=f"folder:follow-up:{job.id}",
            source_ordinal=1,
            name="Review Later Arc",
            status=ImportedStoryArcStatus.NEEDS_REVIEW,
        )
    )
    await db_session.flush()

    context = await load_import_results_context(db_session, job)

    assert context["story_arcs_created_count"] == 0
    assert context["story_arcs_follow_up_count"] == 1


@pytest.mark.asyncio
async def test_mixed_results_add_story_arc_ownership_to_normal_file_actions(
    db_session,
) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/imports",
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.COMPLETED,
    )
    db_session.add(job)
    await db_session.flush()
    db_session.add_all(
        [
            ImportJobAction(
                import_job_id=job.id,
                sequence_no=1,
                phase="import",
                action_type="library_file_registered",
                status=ImportJobActionStatus.COMPLETED,
                payload={"storage_mode": "managed", "transfer_method": "copy"},
            ),
            ImportJobAction(
                import_job_id=job.id,
                sequence_no=2,
                phase="import",
                action_type="library_file_registered",
                status=ImportJobActionStatus.COMPLETED,
                payload={
                    "storage_mode": "referenced",
                    "transfer_method": "leave_in_place",
                },
            ),
        ]
    )
    await db_session.flush()
    await _add_story_arc_ownership_journal(db_session, job, sequence_start=3)

    context = await load_import_results_context(db_session, job)

    assert context["managed_artifacts_created"] == 2
    assert context["referenced_files_registered"] == 2
    assert context["rollback_managed_candidates"] == 2
    assert context["rollback_reference_candidates"] == 2


@pytest.mark.asyncio
async def test_completed_results_group_large_safety_backlog_without_loading_every_row(
    db_session,
) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/imports/mylar.db",
        source_type=ImportSourceType.MYLAR3,
        status=ImportJobStatus.COMPLETED,
    )
    db_session.add(job)
    await db_session.flush()
    imported_series = ImportedSeries(
        import_job_id=job.id,
        raw_series_name="Large library",
        status=ImportSeriesStatus.IMPORTED,
    )
    db_session.add(imported_series)
    await db_session.flush()

    rows = []
    for index in range(12):
        category = (
            ImportSafetyCategory.SOURCE_MISSING
            if index < 10
            else ImportSafetyCategory.DANGEROUS_PATH_OR_PAYLOAD
        )
        block = build_import_safety_diagnostics(
            category.value,
            code=category.value,
        )
        rows.append(
            ImportedFile(
                import_job_id=job.id,
                import_series_id=imported_series.id,
                file_path=f"/imports/file-{index}.cbz",
                file_name=f"file-{index}.cbz",
                file_size=1,
                file_format="cbz",
                status=ImportedFileStatus.SAFETY_BLOCKED,
                diagnostics={"safety_block": block},
            )
        )
    db_session.add_all(rows)
    await db_session.flush()

    context = await load_import_results_context(db_session, job)

    assert context["files_safety_blocked"] == 12
    assert context["safety_blocked_files"] == []
    summaries = {item["category"]: item for item in context["safety_category_summaries"]}
    assert summaries["source_missing"]["count"] == 10
    assert len(summaries["source_missing"]["examples"]) == 3
    assert summaries["source_missing"]["bucket"] == "safe_action"
    assert summaries["dangerous_path_or_payload"]["bucket"] == "needs_review"
    assert context["cleanup_safe_action_count"] == 10
    assert context["cleanup_needs_review_count"] == 2
    assert context["cleanup_action_summaries"][0]["action"] == "dismiss_missing_references"
    assert context["cleanup_action_summaries"][0]["affected_file_count"] == 10


@pytest.mark.asyncio
async def test_completed_results_offer_mixed_folder_ownership_recovery(db_session) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/imports/mylar.db",
        source_type=ImportSourceType.MYLAR3,
        status=ImportJobStatus.COMPLETED,
    )
    source_series = ImportedSeries(
        import_job=job,
        raw_series_name="Fritzi Ritz",
        cv_title="Fritzi Ritz",
        status=ImportSeriesStatus.IMPORTED,
    )
    target = Series(
        title="Action Comics",
        sort_title="action comics",
        year_start=1938,
        monitored=True,
    )
    db_session.add_all([job, source_series, target])
    await db_session.flush()
    issue = Issue(series_id=target.id, issue_number=1002, issue_number_text="1002")
    target_import_series = ImportedSeries(
        import_job=job,
        raw_series_name="Action Comics",
        cv_title="Action Comics",
        status=ImportSeriesStatus.IMPORTED,
        series_id=target.id,
    )
    db_session.add_all([issue, target_import_series])
    await db_session.flush()
    db_session.add(
        ImportedFile(
            import_job=job,
            import_series=source_series,
            file_path="/comics/Fritzi Ritz/Action Comics 1002.cbz",
            file_name="Action Comics 1002.cbz",
            file_size=1024,
            file_format="cbz",
            status=ImportedFileStatus.NO_MATCH,
            diagnostics={
                "metadata_signals": {
                    "series_name": "comicinfo",
                    "issue_number": "comicinfo",
                },
                "source_metadata": {"comicinfo": {"series": "Action Comics", "number": "1002"}},
            },
        )
    )
    await db_session.flush()

    context = await load_import_results_context(db_session, job)

    summaries = {item["action"]: item for item in context["cleanup_action_summaries"]}
    recovery = summaries["resolve_mixed_folder_files"]
    assert recovery["label"] == "Resolve mixed-folder files"
    assert recovery["affected_file_count"] == 1
    assert recovery["button_label"] == "Resolve and retry"
    assert context["clean_library_mixed_folder_repair_count"] == 1


@pytest.mark.asyncio
async def test_completed_reference_import_offers_separate_clean_library_root(
    db_session,
    tmp_path,
) -> None:  # type: ignore[no-untyped-def]
    from pullbox.core.library_file_ownership import build_file_identity_signature
    from pullbox.ui.import_results_context import load_import_results_context

    source_path = tmp_path / "mylar" / "Batman" / "Batman 001.cbr"
    source_path.parent.mkdir(parents=True)
    source_path.write_bytes(b"legacy")
    clean_path = tmp_path / "clean"
    clean_path.mkdir()
    source_root = LibraryRoot(name="Mylar", path=str(tmp_path / "mylar"))
    clean_root = LibraryRoot(name="Clean library", path=str(clean_path))
    nested_root = LibraryRoot(name="Unsafe nested", path=str(source_path.parent))
    series = Series(title="Batman", sort_title="batman", year_start=2016)
    db_session.add_all([source_root, clean_root, nested_root, series])
    await db_session.flush()
    issue = Issue(series_id=series.id, issue_number=1.0, issue_number_text="1")
    job = ImportJob(
        source_path="/imports/mylar.db",
        source_type=ImportSourceType.MYLAR3,
        status=ImportJobStatus.COMPLETED,
    )
    db_session.add_all([issue, job])
    await db_session.flush()
    imported_series = ImportedSeries(
        import_job_id=job.id,
        raw_series_name=series.title,
        status=ImportSeriesStatus.IMPORTED,
        series_id=series.id,
    )
    library_file = LibraryFile(
        file_path=str(source_path),
        file_name=source_path.name,
        file_size=source_path.stat().st_size,
        file_format=FileFormat.CBR,
        file_modified_at=datetime.now(UTC),
        match_confidence=MatchConfidence.HIGH,
        issue_id=issue.id,
        library_root_id=source_root.id,
        storage_mode=LibraryFileStorageMode.REFERENCED,
        source_signature=build_file_identity_signature(source_path),
    )
    db_session.add_all([imported_series, library_file])
    await db_session.flush()
    db_session.add(
        ImportedFile(
            import_job_id=job.id,
            import_series_id=imported_series.id,
            file_path=str(source_path),
            file_name=source_path.name,
            file_size=source_path.stat().st_size,
            file_format="cbr",
            status=ImportedFileStatus.IMPORTED,
            matched_issue_id=issue.id,
            library_file_id=library_file.id,
        )
    )
    await db_session.flush()

    context = await load_import_results_context(db_session, job)

    assert context["clean_library_reference_count"] == 1
    assert context["clean_library_reference_bytes"] == source_path.stat().st_size
    assert context["clean_library_mixed_folder_repair_count"] == 0
    assert context["clean_library_target_roots"] == [
        {
            "id": clean_root.id,
            "name": "Clean library",
            "path": str(clean_path),
            "rename_on_import": True,
            "normalize_to_cbz": False,
            "update_comicinfo": False,
            "skip_existing": False,
        }
    ]


@pytest.mark.asyncio
async def test_failed_results_keep_a_bounded_safety_exception_list(db_session) -> None:  # type: ignore[no-untyped-def]
    from pullbox.ui.import_results_context import load_import_results_context

    job = ImportJob(
        source_path="/imports/mylar.db",
        source_type=ImportSourceType.MYLAR3,
        status=ImportJobStatus.FAILED,
    )
    db_session.add(job)
    await db_session.flush()
    imported_series = ImportedSeries(
        import_job_id=job.id,
        raw_series_name="Interrupted library",
        status=ImportSeriesStatus.FAILED,
    )
    db_session.add(imported_series)
    await db_session.flush()
    block = build_import_safety_diagnostics(
        ImportSafetyCategory.DECOMPRESSION_SIZE_LIMIT.value,
        code=ImportSafetyCategory.DECOMPRESSION_SIZE_LIMIT.value,
        overrideable_hint=True,
    )
    db_session.add_all(
        [
            ImportedFile(
                import_job_id=job.id,
                import_series_id=imported_series.id,
                file_path=f"/imports/large-{index:03}.cbz",
                file_name=f"large-{index:03}.cbz",
                file_size=1,
                file_format="cbz",
                status=ImportedFileStatus.SAFETY_BLOCKED,
                diagnostics={"safety_block": block},
            )
            for index in range(105)
        ]
    )
    await db_session.flush()

    context = await load_import_results_context(db_session, job)

    assert context["files_safety_blocked"] == 105
    assert len(context["safety_blocked_files"]) == 100
    assert context["safety_blocked_files_truncated"] == 5
