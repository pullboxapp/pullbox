"""Route-contract tests for the unified Import workspace shell."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

pytest_plugins = ["conftest_security"]

os.environ.setdefault("PULLBOX_SECRET_KEY", "test-secret-key-for-import-collection-shell-ui")


async def _seed_import_progress_job(
    sec_db,
    *,
    status: str = "scanning",
) -> int:  # type: ignore[no-untyped-def]
    from pullbox.models.import_job import ImportJob, ImportJobStatus, ImportSourceType

    async with sec_db() as session:
        job = ImportJob(
            source_path="/tmp/import-progress-contract",
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus(status),
            scan_total_files=42,
            scan_total_dirs=6,
        )
        session.add(job)
        await session.commit()
        return job.id


async def _seed_import_execute_job(
    sec_db,
    *,
    status: str = "completed",
    series_imported: int = 8,
    series_failed: int = 0,
    total_files_imported: int = 24,
    total_files_failed: int = 0,
) -> int:  # type: ignore[no-untyped-def]
    from datetime import UTC, datetime

    from pullbox.models.import_job import ImportJob, ImportJobStatus, ImportSourceType

    async with sec_db() as session:
        job = ImportJob(
            source_path="/tmp/import-execute-contract",
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus(status),
            series_found=12,
            series_imported=series_imported,
            series_failed=series_failed,
            total_files_found=36,
            total_files_imported=total_files_imported,
            total_files_failed=total_files_failed,
            import_started_at=datetime.now(UTC),
            import_completed_at=datetime.now(UTC)
            if status in {"completed", "rolled_back", "cancelled", "failed"}
            else None,
            progress_snapshot={
                "phase": "rollback" if status in {"rolling_back", "rolled_back"} else "importing",
                "progress": 100 if status in {"completed", "rolled_back"} else 64,
                "status": status,
                "message": (
                    "Import rollback completed."
                    if status == "rolled_back"
                    else ("Import complete." if status == "completed" else "Import in progress.")
                ),
            },
        )
        session.add(job)
        await session.commit()
        return job.id


async def _seed_import_cancelled_job(sec_db) -> int:  # type: ignore[no-untyped-def]
    return await _seed_import_execute_job(sec_db, status="cancelled")


async def _seed_import_rolled_back_job(sec_db) -> int:  # type: ignore[no-untyped-def]
    return await _seed_import_execute_job(sec_db, status="rolled_back")


async def _seed_import_review_job(sec_db) -> int:  # type: ignore[no-untyped-def]
    from pullbox.models.import_job import (
        ImportedFile,
        ImportedFileStatus,
        ImportedSeries,
        ImportJob,
        ImportJobLog,
        ImportJobStatus,
        ImportSeriesStatus,
        ImportSourceType,
    )
    from pullbox.models.series import Series

    async with sec_db() as session:
        job = ImportJob(
            source_path="/tmp/import-review-contract",
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.REVIEW,
            series_found=12,
            series_duplicate=2,
            series_matched=8,
            series_no_match=2,
            total_files_found=36,
            total_files_matched=30,
            total_files_conflict=4,
            total_files_no_match=2,
        )
        session.add(job)
        await session.flush()
        series_statuses = (
            [ImportSeriesStatus.MATCHED] * 8
            + [ImportSeriesStatus.DUPLICATE] * 2
            + [ImportSeriesStatus.NO_MATCH] * 2
        )

        file_index = 0
        for idx, series_status in enumerate(series_statuses, start=1):
            series = ImportedSeries(
                import_job_id=job.id,
                status=series_status,
                raw_series_name=f"Review Series {idx}",
                raw_year=2020 + idx,
                raw_publisher="Test Publisher",
                file_count=3,
                files_total=3,
                files_matched=3 if series_status == ImportSeriesStatus.MATCHED and idx <= 6 else 1,
                files_conflict=2 if idx in {7, 8} else 0,
                files_no_match=1 if series_status == ImportSeriesStatus.NO_MATCH else 0,
                cv_match_score=0.87 if series_status == ImportSeriesStatus.MATCHED else None,
                sample_paths=[f"/tmp/review-{idx}/sample.cbz"],
                source_folder=f"/tmp/review-{idx}",
                diagnostics=(
                    {
                        "kind": "series_no_match",
                        "reason": "below_threshold",
                        "normalized_query": f"review series {idx}".lower(),
                        "raw_year": 2020 + idx,
                        "threshold": 0.7,
                        "top_candidates": [
                            {
                                "title": f"Candidate Series {idx}",
                                "year": 2019 + idx,
                                "publisher": "Candidate Publisher",
                                "issue_count": 12,
                                "score_pct": 64,
                                "rejection_reasons": ["Below 70% threshold"],
                            }
                        ],
                    }
                    if series_status == ImportSeriesStatus.NO_MATCH
                    else {}
                ),
            )
            if series_status == ImportSeriesStatus.DUPLICATE:
                library_series = Series(
                    title=f"Library Series {idx}",
                    sort_title=f"library series {idx}",
                    year_start=2010 + idx,
                    comicvine_id=400 + idx,
                )
                session.add(library_series)
                await session.flush()
                series.series_id = library_series.id
                series.files_matched = 1
                series.files_already_owned = 1
                series.files_no_match = 1
                series.diagnostics = {
                    "kind": "duplicate_series",
                    "duplicate_reason": "cv_id",
                    "existing_series_id": library_series.id,
                    "existing_series_title": f"Library Series {idx}",
                    "existing_series_year": 2010 + idx,
                    "actionable_duplicate_merge": True,
                    "has_importable_files": True,
                    "importable_files": 1,
                    "already_owned_files": 1,
                    "no_match_files": 1,
                    "conflict_files": 0,
                }
            session.add(series)
            await session.flush()

            for local_idx in range(3):
                status = ImportedFileStatus.MATCHED
                if idx in {7, 8} and local_idx < 2:
                    status = ImportedFileStatus.CONFLICT
                elif series_status == ImportSeriesStatus.NO_MATCH and local_idx == 0:
                    status = ImportedFileStatus.NO_MATCH
                elif series_status == ImportSeriesStatus.DUPLICATE:
                    if local_idx == 0:
                        status = ImportedFileStatus.MATCHED
                    elif local_idx == 1:
                        status = ImportedFileStatus.ALREADY_OWNED
                    else:
                        status = ImportedFileStatus.NO_MATCH

                file_index += 1
                session.add(
                    ImportedFile(
                        import_job_id=job.id,
                        import_series_id=series.id,
                        file_path=f"/tmp/review-{idx}/file-{local_idx + 1}.cbz",
                        file_name=f"Review Series {idx} #{local_idx + 1}.cbz",
                        file_size=1024 * file_index,
                        file_format="cbz",
                        parsed_series=f"Review Series {idx}",
                        parsed_issue_number=float(local_idx + 1),
                        status=status,
                        include_in_import=(
                            series_status == ImportSeriesStatus.DUPLICATE and local_idx == 0
                        ),
                        conflict_group_id=idx if idx in {7, 8} and local_idx < 2 else None,
                        is_preferred=idx in {7, 8} and local_idx == 0,
                        diagnostics=(
                            {
                                "kind": "file_conflict",
                                "conflict_group_id": idx,
                                "preferred_file_id": (
                                    file_index if local_idx == 0 else file_index - 1
                                ),
                                "preferred_file_name": f"Review Series {idx} #1.cbz",
                                "preferred_reasons": ["ComicInfo metadata present"],
                                "why_not_selected": (
                                    []
                                    if local_idx == 0
                                    else ["Lower match confidence than the preferred file"]
                                ),
                            }
                            if idx in {7, 8} and local_idx < 2
                            else (
                                {
                                    "kind": "duplicate_series_file",
                                    "target_state": (
                                        "wanted"
                                        if local_idx == 0
                                        else ("already_owned" if local_idx == 1 else "no_match")
                                    ),
                                }
                                if series_status == ImportSeriesStatus.DUPLICATE
                                else {}
                            )
                        ),
                    )
                )
        session.add(
            ImportJobLog(
                import_job_id=job.id,
                level="INFO",
                event="import_ready_for_review",
                message="Ready for review",
            )
        )
        await session.commit()
        return job.id


async def _seed_large_conflict_review_job(sec_db) -> int:  # type: ignore[no-untyped-def]
    from pullbox.models.import_job import (
        ImportedFile,
        ImportedFileStatus,
        ImportedSeries,
        ImportJob,
        ImportJobStatus,
        ImportSeriesStatus,
        ImportSourceType,
    )

    async with sec_db() as session:
        job = ImportJob(
            source_path="/tmp/import-conflict-pagination",
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.REVIEW,
            series_found=30,
            series_matched=30,
            total_files_found=60,
            total_files_conflict=60,
        )
        session.add(job)
        await session.flush()

        for idx in range(1, 31):
            series = ImportedSeries(
                import_job_id=job.id,
                status=ImportSeriesStatus.MATCHED,
                raw_series_name=f"Conflict Series {idx}",
                raw_year=2020 + idx,
                file_count=2,
                files_total=2,
                files_matched=0,
                files_conflict=2,
                source_folder=f"/tmp/conflict-{idx}",
            )
            session.add(series)
            await session.flush()

            for local_idx in range(2):
                session.add(
                    ImportedFile(
                        import_job_id=job.id,
                        import_series_id=series.id,
                        file_path=f"/tmp/conflict-{idx}/file-{local_idx + 1}.cbz",
                        file_name=f"Conflict Series {idx} #{local_idx + 1}.cbz",
                        file_size=2048 * (idx + local_idx),
                        file_format="cbz",
                        parsed_series=f"Conflict Series {idx}",
                        parsed_issue_number=1.0,
                        status=ImportedFileStatus.CONFLICT,
                        conflict_group_id=idx,
                        is_preferred=local_idx == 0,
                        diagnostics={
                            "kind": "file_conflict",
                            "conflict_group_id": idx,
                            "preferred_file_id": 0,
                            "preferred_file_name": f"Conflict Series {idx} #1.cbz",
                            "preferred_reasons": ["ComicInfo metadata present"],
                            "why_not_selected": (
                                []
                                if local_idx == 0
                                else ["Lower match confidence than the preferred file"]
                            ),
                        },
                    )
                )

        await session.commit()
        return job.id


async def _seed_import_pending_no_match_series_job(sec_db) -> tuple[int, int]:  # type: ignore[no-untyped-def]
    from pullbox.models.import_job import (
        ImportedFile,
        ImportedFileStatus,
        ImportedSeries,
        ImportJob,
        ImportJobStatus,
        ImportSeriesStatus,
        ImportSourceType,
    )

    async with sec_db() as session:
        job = ImportJob(
            source_path="/tmp/import-pending-no-match",
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.REVIEW,
            series_found=1,
            series_no_match=1,
            total_files_found=2,
        )
        session.add(job)
        await session.flush()

        series = ImportedSeries(
            import_job_id=job.id,
            status=ImportSeriesStatus.NO_MATCH,
            raw_series_name="Negation (CrossGen )",
            raw_year=None,
            raw_publisher="CrossGen",
            file_count=2,
            files_total=2,
            files_no_match=0,
            source_folder="/tmp/negation",
            diagnostics={
                "kind": "series_no_match",
                "reason": "below_threshold",
                "normalized_query": "negation",
                "threshold": 0.7,
                "top_candidates": [],
            },
        )
        session.add(series)
        await session.flush()

        session.add_all(
            [
                ImportedFile(
                    import_job_id=job.id,
                    import_series_id=series.id,
                    file_path="/tmp/negation/Negation 02 (CrossGen 2003).cbz",
                    file_name="Negation 02 (CrossGen 2003).cbz",
                    file_size=1024,
                    file_format="cbz",
                    parsed_series="Negation",
                    parsed_issue_number=2.0,
                    status=ImportedFileStatus.PENDING,
                ),
                ImportedFile(
                    import_job_id=job.id,
                    import_series_id=series.id,
                    file_path="/tmp/negation/Negation 04 (CrossGen 2004).cbz",
                    file_name="Negation 04 (CrossGen 2004).cbz",
                    file_size=2048,
                    file_format="cbz",
                    parsed_series="Negation",
                    parsed_issue_number=4.0,
                    status=ImportedFileStatus.PENDING,
                ),
            ]
        )
        await session.commit()
        return job.id, series.id


async def _seed_mixed_conflict_review_job(sec_db) -> int:  # type: ignore[no-untyped-def]
    from pullbox.models.import_job import (
        ImportedFile,
        ImportedFileStatus,
        ImportedSeries,
        ImportJob,
        ImportJobStatus,
        ImportSeriesStatus,
        ImportSourceType,
    )

    async with sec_db() as session:
        job = ImportJob(
            source_path="/tmp/import-conflict-mixed",
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.REVIEW,
            series_found=1,
            series_matched=1,
            total_files_found=3,
            total_files_conflict=3,
        )
        session.add(job)
        await session.flush()

        series = ImportedSeries(
            import_job_id=job.id,
            status=ImportSeriesStatus.MATCHED,
            raw_series_name="Absolute Martian Manhunter",
            raw_year=2025,
            file_count=3,
            files_total=3,
            files_matched=0,
            files_conflict=3,
            source_folder="/tmp/import-conflict-mixed/folder",
        )
        session.add(series)
        await session.flush()

        file_specs = [
            ("Absolute Martian Manhunter 004.cbz", "Absolute Martian Manhunter", True),
            ("Abattoir 004.cbz", "Abattoir", False),
            ("Chicken Devil 004.cbz", "Chicken Devil", False),
        ]
        for idx, (file_name, parsed_series, preferred) in enumerate(file_specs, start=1):
            session.add(
                ImportedFile(
                    import_job_id=job.id,
                    import_series_id=series.id,
                    file_path=f"/tmp/import-conflict-mixed/{file_name}",
                    file_name=file_name,
                    file_size=2048 * idx,
                    file_format="cbz",
                    parsed_series=parsed_series,
                    parsed_issue_number=4.0,
                    status=ImportedFileStatus.CONFLICT,
                    conflict_group_id=1,
                    is_preferred=preferred,
                    has_comicinfo=preferred,
                    diagnostics={
                        "kind": "file_conflict",
                        "conflict_group_id": 1,
                        "preferred_file_id": 1,
                        "preferred_file_name": "Absolute Martian Manhunter 004.cbz",
                        "preferred_reasons": ["ComicInfo metadata present"],
                        "why_not_selected": (
                            [] if preferred else ["Different parsed series in same issue bucket"]
                        ),
                    },
                )
            )

        await session.commit()
        return job.id


async def _seed_filename_consistent_conflict_review_job(sec_db) -> int:  # type: ignore[no-untyped-def]
    from pullbox.models.import_job import (
        ImportedFile,
        ImportedFileStatus,
        ImportedSeries,
        ImportJob,
        ImportJobStatus,
        ImportSeriesStatus,
        ImportSourceType,
    )

    async with sec_db() as session:
        job = ImportJob(
            source_path="/tmp/import-conflict-filename-consistent",
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.REVIEW,
            series_found=1,
            series_matched=1,
            total_files_found=3,
            total_files_conflict=3,
        )
        session.add(job)
        await session.flush()

        series = ImportedSeries(
            import_job_id=job.id,
            status=ImportSeriesStatus.MATCHED,
            raw_series_name="Chicken Devil",
            raw_year=2021,
            file_count=3,
            files_total=3,
            files_matched=0,
            files_conflict=3,
            source_folder="/tmp/import-conflict-filename-consistent/folder",
        )
        session.add(series)
        await session.flush()

        file_specs = [
            ("Chicken Devil 004 (2022).cbz", "Chicken Devil", True),
            ("Chicken Devil 004 (2022).cb7", "Chicken Devils", False),
            ("Chicken Devil 004 (2022) copy.cbz", "Chicken Devil", False),
        ]
        for idx, (file_name, parsed_series, preferred) in enumerate(file_specs, start=1):
            session.add(
                ImportedFile(
                    import_job_id=job.id,
                    import_series_id=series.id,
                    file_path=f"/tmp/import-conflict-filename-consistent/{file_name}",
                    file_name=file_name,
                    file_size=3072 * idx,
                    file_format="cbz" if file_name.endswith(".cbz") else "cb7",
                    parsed_series=parsed_series,
                    parsed_issue_number=4.0,
                    status=ImportedFileStatus.CONFLICT,
                    conflict_group_id=1,
                    is_preferred=preferred,
                    diagnostics={
                        "source_metadata": {
                            "filename_parse": {
                                "series_name": "Chicken Devil",
                                "issue_number": 4.0,
                                "year": 2022,
                            }
                        },
                        "kind": "file_conflict",
                        "conflict_group_id": 1,
                        "preferred_file_id": 1,
                        "preferred_file_name": "Chicken Devil 004 (2022).cbz",
                        "preferred_reasons": ["ComicInfo metadata present"],
                        "why_not_selected": (
                            []
                            if preferred
                            else ["Different archive metadata, same filename-derived issue"]
                        ),
                    },
                )
            )

        await session.commit()
        return job.id


async def _seed_unsorted_conflict_review_job(sec_db) -> int:  # type: ignore[no-untyped-def]
    from pullbox.models.import_job import (
        ImportedFile,
        ImportedFileStatus,
        ImportedSeries,
        ImportJob,
        ImportJobStatus,
        ImportSeriesStatus,
        ImportSourceType,
    )

    async with sec_db() as session:
        job = ImportJob(
            source_path="/tmp/import-conflict-unsorted",
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.REVIEW,
            series_found=3,
            series_matched=3,
            total_files_found=6,
            total_files_conflict=6,
        )
        session.add(job)
        await session.flush()

        specs = [
            ("Zulu Force", 30),
            ("Abattoir", 10),
            ("Chicken Devil", 20),
        ]
        for idx, (series_name, conflict_group_id) in enumerate(specs, start=1):
            series = ImportedSeries(
                import_job_id=job.id,
                status=ImportSeriesStatus.MATCHED,
                raw_series_name=series_name,
                raw_year=2020 + idx,
                file_count=2,
                files_total=2,
                files_matched=0,
                files_conflict=2,
                source_folder=f"/tmp/{series_name.lower().replace(' ', '-')}",
            )
            session.add(series)
            await session.flush()

            for local_idx in range(2):
                file_stub = f"{series_name} #{local_idx + 1}.cbz"
                file_dir = series_name.lower().replace(" ", "-")
                session.add(
                    ImportedFile(
                        import_job_id=job.id,
                        import_series_id=series.id,
                        file_path=f"/tmp/{file_dir}/{file_stub}",
                        file_name=file_stub,
                        file_size=4096 * (idx + local_idx),
                        file_format="cbz",
                        parsed_series=series_name,
                        parsed_issue_number=1.0,
                        status=ImportedFileStatus.CONFLICT,
                        conflict_group_id=conflict_group_id,
                        is_preferred=local_idx == 0,
                        diagnostics={
                            "kind": "file_conflict",
                            "conflict_group_id": conflict_group_id,
                            "preferred_file_id": 0,
                            "preferred_file_name": f"{series_name} #1.cbz",
                            "preferred_reasons": ["ComicInfo metadata present"],
                            "why_not_selected": (
                                []
                                if local_idx == 0
                                else ["Lower match confidence than the preferred file"]
                            ),
                        },
                    )
                )

        await session.commit()
        return job.id


@pytest.mark.asyncio
class TestImportShellRouteContracts:
    """Verify the unified Import page renders a stable workspace shell."""

    async def test_app_shell_tracks_global_activity_across_navigation(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        start = script.index("function appShell()")
        end = script.index("function _readJsonBody")
        shell_controller = script[start:end]

        assert 'fetch("/api/v1/activity"' in shell_controller
        assert "new EventSource" not in shell_controller
        assert 'document.addEventListener("visibilitychange"' in shell_controller
        assert 'fetch("/api/v1/activity/" + operationId + "/acknowledge"' in shell_controller
        assert "activityOverallLabel: function" in shell_controller
        assert "activityItemLabel: function" in shell_controller
        assert "activityRateEtaLabel: function" in shell_controller
        assert "activityOverallIndeterminate: function" in shell_controller
        assert "activityItemIndeterminate: function" in shell_controller
        assert "activityPollTimer: null" in shell_controller
        assert "activityPageHidden: false" in shell_controller
        assert "scheduleActivityPoll(3000)" in shell_controller
        assert "if (!self.canRefreshActivity())" in shell_controller
        assert '"pullbox:styles-ready"' in shell_controller
        assert 'fetch("/api/v1/import/active"' not in shell_controller

    async def test_step_two_ephemeral_progress_uses_its_real_workflow_status(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        start = script.index("applyEphemeralFileProgressNow: function")
        end = script.index("showActionBar: function", start)
        handler = script[start:end]

        assert '"file_matching"' in handler
        assert "this.jobStatus = activeStatus;" in handler
        assert "this.phase = String(data.phase || activeStatus);" in handler
        assert 'this.jobStatus = "importing";' not in handler

    async def test_step_four_has_a_specific_story_arc_placement_retry_control(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        template = Path("src/pullbox/ui/templates/partials/import_step_progress.html").read_text()
        start = script.index("function importProgressData")
        end = script.index("function importSeriesDetailsModalData", start)
        controller = script[start:end]

        assert 'data-testid="import-progress-retry-story-arc-placements"' in template
        assert '@click="retryStoryArcPlacements()"' in template
        assert 'x-show="showRetryStoryArcPlacementsAction()"' in template
        assert 'data-testid="import-progress-story-arc-placement-retry-error"' in template
        assert 'data-testid="import-progress-story-arc-placement-retry-success"' in template
        assert "showRetryStoryArcPlacementsAction: function" in controller
        assert "retryStoryArcPlacements: async function" in controller
        assert '"/api/v1/import/" + this.jobId + "/story-arc-placements/retry"' in controller
        assert 'headers: { "X-CSRF-Token": readCsrfTokenFromBody() }' in controller

    async def test_step_four_counters_separate_files_from_new_series(self) -> None:
        template = Path("src/pullbox/ui/templates/partials/import_step_progress.html").read_text()
        for label, field in (
            ("Files imported", "total_files_imported"),
            ("Files failed", "total_files_failed"),
            ("Series added", "series_imported"),
            ("Series failed", "series_failed"),
        ):
            assert re.search(
                rf">{label}</p>\s*<p[^\n]*x-text="
                rf'"stats\.{field} \|\| 0"',
                template,
            )
        assert 'x-text="remaining"' not in template
        assert "completed ? 'Follow-up' : 'Remaining'" not in template

    async def test_import_footer_pagination_has_delegated_click_handler(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()

        assert "__pbImportFooterPaginationPending" in script
        assert "[data-testid='import-review-pagination'] [data-page-url]" in script
        assert "[data-testid='import-conflicts-pagination'] [data-page-url]" in script
        assert 'htmx.ajax("GET", url' in script
        assert "_scrollImportContentToTop();" in script

    async def test_import_tooltips_dismiss_when_window_or_tab_loses_focus(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()

        assert 'document.addEventListener("visibilitychange", function () {' in script
        assert "if (document.hidden) {" in script
        assert 'window.addEventListener("blur", function () {' in script
        assert "dismissTooltip();" in script

    async def test_import_log_viewer_live_mode_tails_newest_page(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        start = script.index("function importJobLogViewerData")
        end = script.index("function importProgressData")
        viewer_controller = script[start:end]

        assert "_shouldFollowLiveTail: function () {" in viewer_controller
        assert "var shouldFollowTail = this._shouldFollowLiveTail();" in viewer_controller
        assert "this.currentPage = this.totalPages;" in viewer_controller
        assert "this.isLive &&" in viewer_controller
        assert "!this.levelFilter &&" in viewer_controller
        assert "!this.searchQuery &&" in viewer_controller

    async def test_import_log_viewer_retains_only_a_bounded_recent_window(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        import_log_viewer_template = Path(
            "src/pullbox/ui/templates/components/import_log_viewer.html"
        ).read_text()
        start = script.index("function importJobLogViewerData")
        end = script.index("function importProgressData")
        viewer_controller = script[start:end]

        assert "var _MAX_RETAINED_ENTRIES" in viewer_controller
        assert "_trimRetainedEntries: function () {" in viewer_controller
        assert "this.entries.splice(0, overflow);" in viewer_controller
        assert '"&order=desc"' in viewer_controller
        assert "items.slice().reverse()" in viewer_controller
        assert "while (true)" not in viewer_controller
        assert '" recent of " + this.totalCount + " entries"' in viewer_controller
        assert 'pagination_status_text_expr="footerStatusText"' in import_log_viewer_template

    async def test_shared_log_viewer_keys_namespace_persisted_and_stream_rows(self) -> None:
        template = Path("src/pullbox/ui/templates/components/log_viewer.html").read_text()

        assert ':key="entry.id || idx"' not in template
        assert "'persisted:' + entry.id" in template
        assert "'stream:' + entry._streamToken" in template
        assert "'synthetic:' + idx" in template

    async def test_import_review_shell_morphs_without_resetting_the_viewport(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        review_template = Path(
            "src/pullbox/ui/templates/partials/import_step_review.html"
        ).read_text()
        related_templates = [
            review_template,
            Path(
                "src/pullbox/ui/templates/partials/import_story_arc_review_table.html"
            ).read_text(),
            Path("src/pullbox/ui/templates/partials/import_review_footer_dock.html").read_text(),
        ]
        source_cleanup_template = Path(
            "src/pullbox/ui/templates/partials/import_source_cleanup_modal.html"
        ).read_text()

        assert 'settledTarget.id === "import-step-review"' in script
        assert 'settledTarget.id === "conflicts-content"' in script
        assert "window.htmx.process(settledTarget);" in script
        assert "reviewData.rehydrateAfterShellSwap();" in script
        assert "currentConflictPanelData: function () {" in script
        assert "await panel.saveAllResolutions();" in script
        assert "function performHtmxSwap(method, url, options)" in script
        assert '"/api/v1/import/" + this.jobId + "/conflicts/resolve-bulk"' in script
        assert 'performHtmxSwap("GET", this.buildRefreshUrl(),' in script
        assert "openConflictView: function () {" not in script
        assert "x-on:import:open-conflicts.window" not in review_template
        load_start = script.index("function loadImportReviewShell(url)")
        load_end = script.index("function pbFormatDurationMs", load_start)
        loader = script[load_start:load_end]
        assert "captureImportReviewViewport(currentShell)" in loader
        assert "Idiomorph.morph(currentShell, nextShell" in loader
        assert "restoreImportReviewViewport(viewportState" in loader
        assert "destroyAlpineTree(currentShell)" in loader
        assert "Alpine.initTree(activeShell)" in loader
        assert "currentShell.replaceWith(nextShell)" not in loader
        for template in related_templates:
            assert 'hx-swap="outerHTML"' not in template
        assert 'hx-target="#import-step-review-shell"' in source_cleanup_template
        assert 'hx-swap="morph:outerHTML"' in source_cleanup_template

    async def test_htmx_swaps_initialize_alpine_once_before_settle(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        after_swap_start = script.index('document.addEventListener("htmx:afterSwap"')
        after_swap_end = script.index("function _isPrimaryUnmodifiedClick", after_swap_start)
        after_swap_listener = script[after_swap_start:after_swap_end]
        after_settle_start = script.index('document.addEventListener("htmx:afterSettle"')
        after_settle_end = script.index(
            'document.addEventListener("htmx:oobAfterSwap"', after_settle_start
        )
        after_settle_listener = script[after_settle_start:after_settle_end]

        assert "function initializePreparedAlpineSwap(detail)" in script
        assert "initializePreparedAlpineSwap(e.detail || {});" in after_swap_listener
        assert "Alpine.initTree(settledTarget)" not in after_settle_listener

    async def test_import_review_bulk_selection_uses_canonical_shell_refresh(
        self,
    ) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()

        assert "function loadImportReviewShell(url)" in script
        assert "applyBulkSelectionUiState" not in script
        assert "this.refreshSeriesReview().catch(function () {" not in script
        assert (
            "await this.refreshSeriesReview();"
            in script[
                script.index("selectAllImportable: async function () {") : script.index(
                    "handleConflictsSaved: function"
                )
            ]
        )
        assert "selectCurrentPageMatched" not in script

    async def test_import_review_uses_the_expanded_review_workspace_as_primary_surface(
        self,
    ) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        template = "\n".join(
            Path("src/pullbox/ui/templates/partials/" + name).read_text()
            for name in (
                "import_step_review.html",
                "import_review_overview.html",
                "import_review_lane_rail.html",
            )
        )

        assert "importAllReady: async function () {" not in script
        assert 'data-testid="import-review-guided-summary"' not in template
        assert 'data-testid="import-review-import-ready"' not in template
        assert "Import all ready comics" not in template
        assert 'data-testid="import-review-details"' not in template
        assert "Review details" not in template
        assert 'data-testid="import-review-action-bar"' in template
        assert "data-import-review-selection-summary" in template
        assert "data-import-review-import-button" in template
        assert 'data-testid="import-review-subtabs"' in template

    async def test_import_review_hero_accents_only_the_open_file_count(self) -> None:
        template = Path("src/pullbox/ui/templates/partials/import_review_overview.html").read_text()

        assert (
            '<span class="text-pb-warning">&middot; '
            "{{ review_summary.review_files_open }} "
            "{{ 'file' if review_summary.review_files_open == 1 else 'files' }}</span> "
            "{{ 'needs' if review_summary.review_files_open == 1 else 'need' }} you"
        ) in template

    async def test_import_review_row_expansion_is_stable_and_action_scoped(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        template = Path(
            "src/pullbox/ui/templates/partials/import_review_workspace_rows.html"
        ).read_text()

        assert 'id="import-review-series-row-{{ active_review_view }}-{{ item.id }}"' in template
        assert 'data-import-review-row-key="{{ active_review_view }}:{{ item.id }}"' in template
        assert 'data-import-review-pending-subitems="{{ row.attention_files }}"' in template
        assert "importReviewRowExpansionData" not in template
        assert '@click="toggle()"' not in template
        assert 'x-show="expanded"' not in template
        assert "data-import-review-expand-action" in template
        assert "data-import-review-detail-row" in template
        assert "function toggleImportReviewRow(button)" in script
        assert "function setImportReviewRowExpanded(row, expanded)" in script
        assert "expandedRows:" in script
        assert "previousPendingSubitems > 0 && nextPendingSubitems === 0" in script
        assert "captureImportReviewViewport(target, requestElement)" in script

    async def test_import_review_restores_expanded_rows_before_swap_can_paint(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        after_swap_start = script.index('document.addEventListener("htmx:afterSwap"')
        after_swap_end = script.index("function _isPrimaryUnmodifiedClick", after_swap_start)
        after_swap_listener = script[after_swap_start:after_swap_end]

        assert "function restoreImportReviewExpansionState(state, shell)" in script
        assert "restoreImportReviewExpansionState(" in after_swap_listener
        assert "pendingImportReviewViewportState" in after_swap_listener

    async def test_import_review_cancel_survives_shell_morphs_and_uses_global_dialog(
        self,
    ) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        template = "\n".join(
            Path("src/pullbox/ui/templates/partials/" + name).read_text()
            for name in (
                "import_step_review.html",
                "import_review_overview.html",
                "import_review_lane_rail.html",
            )
        )

        assert 'data-testid="import-review-cancel"' in template
        assert 'onclick="cancelImportReview(this)"' in template
        assert 'data-import-review-cancel-job-id="{{ job.id }}"' in template
        assert "data-import-review-cancel-label" in template
        assert "showCancelModal" not in template
        assert 'class="modal-shell"' not in template
        assert "function cancelImportReview(button)" in script
        assert "window.cancelImportReview = cancelImportReview;" in script
        assert 'confirmText: "Cancel Import"' in script
        assert 'method: "DELETE"' in script

    async def test_import_source_uses_automatic_nonblocking_defaults(
        self,
        authenticated_client,
    ) -> None:  # type: ignore[no-untyped-def]
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        template = Path("src/pullbox/ui/templates/partials/import_step_source.html").read_text()
        response = await authenticated_client.get("/import")

        assert response.status_code == 200
        assert 'data-testid="import-mylar-path-confirm"' not in response.text
        assert 'data-testid="import-mylar-unresolved-confirm"' not in response.text
        assert "missing or stale Mylar references" not in template
        assert 'data-testid="import-layout-advanced"' in template
        assert 'data-testid="import-story-arc-section"' not in response.text
        assert 'data-testid="import-future-layout-section"' not in response.text
        assert "Start library scan" in template
        assert "Analyze library" not in template
        assert "Recheck import setup" in template
        assert "Analyze Mylar paths" not in template
        assert 'mylar3_allow_unresolved_paths: this.sourceType === "mylar3" &&' in script
        assert "this.mylarPathPreview.can_continue_with_unresolved" in script

    async def test_import_conflict_commit_state_requires_visible_group_match(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()

        assert "currentConflictPageGroupIds: function () {" in script
        assert (
            "var savedGroupIds = normalizeImportReviewSelection(pageState.groupIds || []);"
            in script
        )
        assert "savedGroupIds.length !== currentGroupIds.length" in script
        assert "if (currentGroupIds[i] !== savedGroupIds[i]) {" in script

    async def test_import_collection_renders_standardized_shell(
        self,
        authenticated_client,
    ) -> None:  # type: ignore[no-untyped-def]
        response = await authenticated_client.get("/import")

        assert response.status_code == 200
        assert 'data-testid="import-page"' in response.text
        assert 'data-testid="import-shell"' in response.text
        assert 'data-testid="import-header"' in response.text
        assert 'data-testid="import-header-gauges-spacer"' in response.text
        assert 'data-testid="import-header-gauges"' not in response.text
        assert 'data-testid="import-tabs"' in response.text
        assert 'data-testid="import-content"' in response.text
        assert 'data-testid="import-footer-dock"' in response.text
        assert 'data-testid="import-collection-footer-dock"' in response.text
        assert "importCollectionFooterData({" in response.text
        assert 'data-testid="import-tab-collection"' in response.text
        assert 'data-testid="import-tab-follow-up"' in response.text
        assert 'href="/import?tab=follow-up"' in response.text
        assert 'data-testid="import-tab-history"' in response.text
        assert 'data-testid="import-collection-page"' in response.text
        assert 'data-testid="import-collection-stepper"' in response.text
        assert 'data-testid="import-collection-body"' in response.text
        assert 'data-testid="import-collection-source-shell"' in response.text
        assert "Scan · match · review · import" in response.text
        assert 'data-testid="import-collection-source-filesystem"' in response.text
        assert 'data-testid="import-collection-source-mylar3"' in response.text
        assert "sourceType === 'filesystem' ? '/imports' : '/imports/mylar.db'" in response.text
        assert 'data-testid="import-collection-source-browse"' in response.text
        assert "Collection imports preserve source files." not in response.text
        assert "Files and folders in the selected source stay untouched" not in response.text
        assert 'data-testid="import-mylar-path-section"' in response.text
        assert 'data-testid="import-setup-recheck"' in response.text
        assert response.text.index('data-testid="import-setup-recheck"') < response.text.index(
            'data-testid="import-mylar-path-section"'
        )
        assert 'data-testid="import-mylar-path-analyze"' not in response.text
        assert 'data-testid="import-mylar-path-mapping-row"' in response.text
        assert 'data-testid="import-mylar-path-add"' in response.text
        assert 'data-testid="import-mylar-path-confirm"' not in response.text
        assert 'data-testid="import-mylar-unresolved-confirm"' not in response.text
        assert 'data-testid="import-mylar-stale-reference-notice"' not in response.text
        assert 'data-testid="import-mylar-path-technical-summary"' not in response.text
        assert 'data-testid="import-mylar-path-total"' not in response.text
        assert 'data-testid="import-mylar-path-unmapped"' not in response.text
        assert 'data-testid="import-mylar-path-invalid"' not in response.text
        assert 'data-testid="import-mylar-path-identity-groups"' not in response.text
        assert 'data-testid="import-mylar-path-mapping-blockers"' in response.text
        assert 'data-testid="import-mylar-path-mapping-examples"' in response.text
        assert 'data-testid="import-mylar-path-warnings"' not in response.text
        assert 'data-testid="import-mylar-path-problem-groups"' in response.text
        assert 'data-testid="import-mylar-path-optional-follow-up"' not in response.text
        assert 'data-testid="import-mylar-path-exception-details"' not in response.text
        assert 'data-testid="import-mylar-register-reference-root"' not in response.text
        assert "Path stored in Mylar" in response.text
        assert "Path visible inside Pullbox" in response.text
        assert 'data-testid="import-file-handling-section"' in response.text
        assert 'data-testid="import-file-handling-choice-section"' in response.text
        assert 'data-testid="import-file-handling-managed"' in response.text
        assert 'data-testid="import-file-handling-in-place"' in response.text
        assert "Copy into Pullbox library" in response.text
        assert "Keep files in place" in response.text
        assert "rename, convert, rewrite metadata, or change permissions on them." in response.text
        assert 'data-testid="import-source-preservation"' not in response.text
        assert 'data-testid="import-advanced-options"' in response.text
        assert 'data-testid="import-advanced-options-attention-count"' in response.text
        assert 'data-testid="import-advanced-options-checking"' in response.text
        assert (
            "sourceType === 'mylar3' && mylarPathPreviewLoading && !mylarPathPreview"
            in response.text
        )
        assert "Checking..." in response.text
        assert 'data-testid="import-advanced-options-attention-list"' in response.text
        assert 'data-testid="import-advanced-options-attention-icon"' in response.text
        assert 'data-testid="import-attention-status-row"' in response.text
        assert 'data-testid="import-attention-resolve"' in response.text
        assert 'data-testid="import-attention-skip"' in response.text
        assert 'data-testid="import-attention-details"' in response.text
        resolve_button = response.text[
            response.text.index('data-testid="import-attention-resolve"') - 500 :
        ]
        details_button = response.text[
            response.text.index('data-testid="import-attention-details"') - 300 :
        ]
        skip_button = response.text[
            response.text.index('data-testid="import-attention-skip"') - 300 :
        ]
        assert 'class="btn-primary btn-sm' in resolve_button
        assert 'class="btn-ghost btn-sm' in details_button
        assert 'class="btn-ghost btn-sm' in skip_button
        assert "Skip for this import" in response.text
        assert 'data-testid="import-attention-action-error"' in response.text
        assert 'data-testid="import-attention-details-modal"' in response.text
        assert 'data-testid="import-attention-details-status"' in response.text
        assert 'data-testid="import-attention-details-paths"' in response.text
        assert 'data-testid="import-attention-details-steps"' in response.text
        assert 'data-testid="import-attention-details-ok"' in response.text
        assert 'role="dialog"' in response.text
        assert 'aria-modal="true"' in response.text
        assert "M12 9v3.75m9.303 3.376c.866 1.5-.217 3.374-1.948 3.374H4.645" in response.text
        assert 'data-testid="import-advanced-file-management"' in response.text
        assert 'data-testid="import-advanced-file-management-summary"' in response.text
        assert 'data-testid="import-advanced-file-management-chevron"' in response.text
        assert 'data-testid="import-advanced-file-management-copy"' in response.text
        assert 'data-testid="import-mylar-path-summary"' in response.text
        assert 'data-testid="import-mylar-path-summary-chevron"' in response.text
        assert 'data-testid="import-mylar-path-summary-copy"' in response.text
        assert 'data-testid="import-advanced-scan-options"' in response.text
        assert "Advanced Options" in response.text
        assert "Where new files go" in response.text
        assert "Advanced file management" not in response.text
        assert "Advanced scan options" not in response.text
        assert "Check existing Mylar library access" not in response.text
        assert "Manual path mapping" in response.text
        assert "Mylar library access details" not in response.text
        assert "Diagnostic report" not in response.text
        assert "Optional troubleshooting details" not in response.text
        assert "Some stored locations need a verified container-path mapping" not in response.text
        assert (
            "Some folders or files are missing inside an accessible library root"
            not in response.text
        )
        assert "Automatic analysis could not resolve every location" not in response.text
        assert 'data-testid="import-managed-library-root"' in response.text
        assert response.text.count('data-dropdown-select-contract="v1"') >= 2
        # Import controls stay on contract; only the shared reader's sizing control is native.
        native_selects = re.findall(r"<select\b[^>]*>", response.text, re.DOTALL)
        assert len(native_selects) == 1
        assert 'class="comic-reader__fit-select"' in native_selects[0]
        assert 'data-testid="import-library-roots-manage"' in response.text
        assert 'data-testid="import-library-roots-refresh"' in response.text
        assert 'href="/settings?tab=media"' in response.text
        assert "Library for this import" in response.text
        assert "Preferred library for future files" in response.text
        assert "Only writable managed roots appear here" in response.text
        assert "Existing comics stay in their current roots" in response.text
        assert "Step 3 asks where its future downloads and replacements should go" in (
            response.text
        )
        assert response.text.index('data-testid="import-file-handling-choice-section"') < (
            response.text.index('data-testid="import-advanced-options"')
        )
        assert response.text.index('data-testid="import-advanced-options"') < (
            response.text.index('data-testid="import-advanced-options-attention-list"')
        )
        assert response.text.index('data-testid="import-advanced-options-attention-list"') < (
            response.text.index('data-testid="import-advanced-file-management"')
        )
        assert response.text.index('data-testid="import-advanced-options-attention-list"') < (
            response.text.index('data-testid="import-mylar-path-section"')
        )
        assert 'data-testid="import-layout-advanced"' in response.text
        assert 'data-testid="import-layout-advanced-summary"' in response.text
        assert 'data-testid="import-layout-advanced-chevron"' in response.text
        assert 'data-testid="import-layout-advanced-copy"' in response.text
        assert 'data-testid="import-layout-auto"' in response.text
        assert 'data-testid="import-layout-series-folders"' in response.text
        assert 'data-testid="import-layout-publisher-series"' in response.text
        assert 'data-testid="import-layout-custom"' in response.text
        assert 'data-testid="import-layout-analyze"' in response.text
        assert 'data-testid="import-layout-preview"' in response.text
        assert 'data-testid="import-layout-fallback"' in response.text
        assert "How is this library organized?" in response.text
        assert "Use automatic detection for files that do not fit" in response.text
        assert "Files that do not fit will wait for review" in response.text
        assert 'data-testid="import-future-layout-section"' not in response.text
        assert 'data-testid="import-story-arc-section"' not in response.text
        assert "Advanced layout and matching" in response.text
        assert "Start library scan" in response.text
        assert "Analyze library" not in response.text
        assert 'data-testid="file-browser-modal"' in response.text
        assert 'data-testid="import-collection-modal-host"' in response.text

    async def test_import_source_controller_previews_and_submits_frozen_layout(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        start = script.index("function importSourceData")
        end = script.index("function importJobLogViewerData", start)
        source_controller = script[start:end]

        assert 'fetch("/api/v1/import/layout-preview"' in source_controller
        assert "new AbortController()" in source_controller
        assert "layoutPreviewRequestId" in source_controller
        assert "sourceLayoutPayload: function" in source_controller
        assert "layoutFallbackToAuto: true" in source_controller
        assert "fallback_to_auto: this.layoutFallbackToAuto" in source_controller
        assert "source_layout: this.sourceLayoutPayload()" in source_controller
        assert 'fileHandlingMode: reviewFolder ? "in_place" : "managed_copy"' in source_controller
        assert "file_handling_mode: this.fileHandlingMode" in source_controller
        assert "root.is_default_managed_destination" in source_controller
        assert "root.allow_managed_writes" in source_controller
        assert "root.allow_referenced_registrations" in source_controller
        assert 'this.fileHandlingMode === "managed_copy"' in source_controller
        assert 'this.fileHandlingMode === "in_place"' in source_controller
        assert "this.layoutPreview.can_keep_in_place" in source_controller
        assert "futureLayoutRequested: false" in source_controller
        assert "this.layoutPreview.can_apply_future_policy" in source_controller
        assert "future_layout_requested: this.futureLayoutRequested" in source_controller
        assert "future_root_policy: this.futureLayoutRequested" in source_controller
        assert "target_library_root_id: this.targetLibraryRootId" in source_controller
        assert "this.targetLibraryRootId = null;" in source_controller
        assert '"/api/v1/config/library-roots/"' in source_controller
        assert 'fetch("/api/v1/config/library-roots"' in source_controller
        assert "refreshImportLibraryRoots: async function" in source_controller
        assert "registerReferenceRoot: async function" in source_controller
        assert 'request("/api/v1/config/library-roots/preview")' in source_controller
        assert "allow_referenced_registrations: true" in source_controller
        assert "allow_managed_writes: false" in source_controller
        assert "managedLibraryRootOptions: function" in source_controller
        assert "initialManagedRoots.length === 1 ? initialManagedRoots[0] : null" in (
            source_controller
        )
        assert "shouldShowFileDestinationControl: function" in source_controller
        assert "managedRoots.length > 1 || !this.hasSelectedManagedDestination()" in (
            source_controller
        )
        assert 'fetch("/api/v1/import/story-arc-preview"' in source_controller
        assert 'fetch("/api/v1/import/mylar-path-preview"' in source_controller
        assert "mylarPathPreviewRequestId" in source_controller
        assert "advancedAttentionItems: function" in source_controller
        assert "advancedAttentionCount: function" in source_controller
        assert "return this.advancedAttentionItems().length" in source_controller
        assert "this.mylarPathPreview.attention_items" in source_controller
        assert "resolveAdvancedAttention: async function" in source_controller
        assert "skipAdvancedAttention: async function" in source_controller
        assert "restoreSkippedAttentionActions: function" in source_controller
        assert "persistSkippedAttentionActions: function" in source_controller
        assert "sessionStorage" in source_controller
        assert "openAdvancedAttentionDetails: function" in source_controller
        assert "closeAdvancedAttentionDetails: function" in source_controller
        assert 'case "register_reference_root"' in source_controller
        assert 'case "remove_ineffective_mapping"' in source_controller
        assert 'case "select_managed_destination"' in source_controller
        assert 'case "switch_to_managed_copy"' not in source_controller
        attention_start = source_controller.index("advancedAttentionItems: function")
        attention_end = source_controller.index("advancedAttentionCount: function", attention_start)
        attention_controller = source_controller[attention_start:attention_end]
        assert "can_register_reference_root" not in attention_controller
        assert 'code: "source_outside_library_root"' in attention_controller
        assert 'kind: "register_reference_root"' in attention_controller
        resolve_start = source_controller.index("resolveAdvancedAttention: async function")
        resolve_end = source_controller.index(
            "skipAdvancedAttention: async function",
            resolve_start,
        )
        resolve_controller = source_controller[resolve_start:resolve_end]
        assert 'case "acknowledge_unavailable"' not in resolve_controller
        assert "clearMylarPathPreview: function" in source_controller
        assert "mylarPathMappingChanged: function" in source_controller
        assert "this.mylarPathPreview.can_confirm" in source_controller
        assert "this.mylarPathPreview.requires_confirmation" not in source_controller
        assert 'mylar3_path_map: this.sourceType === "mylar3"' in source_controller
        assert 'mylar3_path_map_confirmed: this.sourceType === "mylar3"' in source_controller
        assert "storyArcImportRequested: false" in source_controller
        assert "storyArcMaterializationRequested: false" in source_controller
        assert source_controller.count("this.scheduleStoryArcPreview();") == 0
        assert "story_arc_import_requested: false" in source_controller
        assert "story_arc_materialization_requested: false" in source_controller

    async def test_import_source_switch_and_recheck_preserve_ui_contract(self) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        start = script.index("function importSourceData")
        end = script.index("function importJobLogViewerData", start)
        source_controller = script[start:end]
        select_start = source_controller.index("selectSourceType: function")
        select_end = source_controller.index("selectImportSource: function", select_start)
        select_source = source_controller[select_start:select_end]
        preview_start = source_controller.index("previewMylarPaths: async function")
        preview_end = source_controller.index(
            "mylarPathMappingEvidence: function",
            preview_start,
        )
        preview = source_controller[preview_start:preview_end]

        assert "previousSourceType" in select_source
        assert 'this.sourcePath = "";' in select_source
        assert "previousSourceType !== sourceType" in select_source
        assert "this.mylarPathPreview = null;" not in preview

    async def test_import_review_renders_detailed_statuses_without_a_disclosure_gate(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/review-partial")

        assert response.status_code == 200
        assert 'data-testid="import-review-details"' not in response.text
        assert 'data-testid="import-review-needs-attention-action"' not in response.text
        assert 'data-testid="import-review-story-arc-follow-up-action"' not in response.text
        assert "Review details" not in response.text
        assert 'data-testid="import-review-subtabs"' in response.text
        assert "data-import-review-import-button" in response.text

    async def test_split_series_review_requires_future_destination_without_relocation(self) -> None:
        template = Path("src/pullbox/ui/templates/partials/import_step_review.html").read_text()
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        start = script.index("function importReviewData")
        end = script.index("function importResultsData", start)
        review_controller = script[start:end]

        assert 'data-testid="import-review-split-series"' in template
        assert 'data-testid="import-review-split-series-item"' in template
        assert 'root_testid="import-review-preferred-root"' in template
        assert "dropdown_select(" in template
        assert "Existing files remain in place" in template
        assert "splitSeriesRequiresPreferredRoot" in review_controller
        assert "hasRequiredPreferredRoot" in review_controller
        assert "target_library_root_id: this.preferredRootId" in review_controller

    async def test_completed_retry_stays_on_results_when_no_source_passes_revalidation(
        self,
    ) -> None:
        script = Path("src/pullbox/ui/static/js/pullbox.js").read_text()
        start = script.index("function importResultsData")
        end = script.index("function conflictResolutionData", start)
        results_controller = script[start:end]

        assert "var payload = await response.json();" in results_controller
        assert "payload.retrying_count" in results_controller
        assert "No files were queued for retry." in results_controller

    async def test_import_collection_exposes_stable_step_mounts(
        self,
        authenticated_client,
    ) -> None:  # type: ignore[no-untyped-def]
        response = await authenticated_client.get("/import")

        assert response.status_code == 200
        assert 'data-testid="import-collection-step-source"' in response.text
        assert 'data-testid="import-collection-step-progress"' in response.text
        assert 'data-testid="import-collection-step-review"' in response.text
        assert 'data-testid="import-collection-step-execute"' in response.text
        assert 'data-testid="import-collection-step-results"' in response.text

    async def test_import_collection_accepts_explicit_resume_query(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(
            f"/import?tab=collection&resume_job_id={job_id}&resume_step=2"
        )

        assert response.status_code == 200
        assert "resumeStep: 2" in response.text
        assert f"resumeJobId: {job_id}" in response.text
        assert "resumeJobStatus: &#34;review&#34;" in response.text

    async def test_import_collection_auto_resumes_active_matching_job(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_progress_job(sec_db, status="matching")

        response = await authenticated_client.get("/import?tab=collection")

        assert response.status_code == 200
        assert "resumeStep: 2" in response.text
        assert f"resumeJobId: {job_id}" in response.text
        assert "resumeJobStatus: &#34;matching&#34;" in response.text

    async def test_import_collection_auto_resumes_review_job_when_no_active_run(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get("/import?tab=collection")

        assert response.status_code == 200
        assert "resumeStep: 3" in response.text
        assert f"resumeJobId: {job_id}" in response.text
        assert "resumeJobStatus: &#34;review&#34;" in response.text

    async def test_import_collection_auto_resumes_active_import_job(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_execute_job(sec_db, status="importing")

        response = await authenticated_client.get("/import?tab=collection")

        assert response.status_code == 200
        assert "resumeStep: 4" in response.text
        assert f"resumeJobId: {job_id}" in response.text
        assert "resumeJobStatus: &#34;importing&#34;" in response.text

    async def test_import_collection_resumes_preparation_stall_from_import_snapshot(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportJob, ImportJobStatus, ImportSourceType

        async with sec_db() as session:
            job = ImportJob(
                source_path="/tmp/import-preparation-stall",
                source_type=ImportSourceType.FILESYSTEM,
                status=ImportJobStatus.STALLED,
                progress_snapshot={
                    "mode": "import",
                    "phase": "queued",
                    "progress": 0,
                    "message": "Import stalled because the database was busy.",
                },
            )
            session.add(job)
            await session.commit()
            job_id = job.id

        response = await authenticated_client.get(
            f"/import?tab=collection&resume_job_id={job_id}&resume_step=4"
        )

        assert response.status_code == 200
        assert "resumeStep: 4" in response.text
        assert f"resumeJobId: {job_id}" in response.text
        assert "resumeJobStatus: &#34;stalled&#34;" in response.text

    async def test_import_tabs_preserve_active_matching_job_when_returning_to_collection(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        matching_job_id = await _seed_import_progress_job(sec_db, status="matching")

        response = await authenticated_client.get("/import?tab=history")

        assert response.status_code == 200
        assert (
            f'href="/import?tab=collection&amp;resume_job_id={matching_job_id}&amp;resume_step=2"'
            in response.text
        )
        assert (
            f'hx-get="/import?tab=collection&amp;resume_job_id={matching_job_id}&amp;resume_step=2"'
            in response.text
        )

    async def test_import_top_level_tab_switch_returns_content_bundle(
        self,
        authenticated_client,
    ) -> None:  # type: ignore[no-untyped-def]
        response = await authenticated_client.get(
            "/import?tab=history",
            headers={"HX-Request": "true", "HX-Target": "import-content"},
        )

        assert response.status_code == 200
        assert 'data-testid="import-header"' in response.text
        assert 'data-testid="import-tabs"' in response.text
        assert 'hx-swap-oob="outerHTML"' in response.text
        assert 'data-testid="import-content"' in response.text
        assert 'data-testid="page-footer-dock"' in response.text
        assert 'data-testid="import-history-page"' in response.text
        assert 'data-testid="import-page"' not in response.text

    async def test_import_history_surfaces_resume_and_rollback_controls(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        matching_job_id = await _seed_import_progress_job(sec_db, status="matching")
        review_job_id = await _seed_import_review_job(sec_db)
        paused_job_id = await _seed_import_execute_job(sec_db, status="paused")
        cancelled_job_id = await _seed_import_cancelled_job(sec_db)
        rollback_job_id = await _seed_import_execute_job(sec_db, status="completed")
        empty_job_id = await _seed_import_execute_job(sec_db, status="completed")
        from pullbox.models.import_job import ImportJobAction

        async with sec_db.begin() as session:
            session.add(
                ImportJobAction(
                    import_job_id=rollback_job_id,
                    sequence_no=1,
                    phase="import",
                    action_type="series_created",
                    payload={"series_id": 1},
                )
            )
        rolled_back_job_id = await _seed_import_rolled_back_job(sec_db)

        response = await authenticated_client.get("/import?tab=history")

        assert response.status_code == 200
        assert f'data-testid="import-history-resume-{matching_job_id}"' in response.text
        assert f'data-testid="import-history-resume-{review_job_id}"' in response.text
        assert f'data-testid="import-history-resume-{paused_job_id}"' in response.text
        assert f'data-testid="import-history-rollback-{rollback_job_id}"' in response.text
        assert f'data-testid="import-history-rollback-{empty_job_id}"' not in response.text
        assert f'data-testid="import-history-retry-{cancelled_job_id}"' in response.text
        assert f'data-testid="import-history-delete-{cancelled_job_id}"' in response.text
        assert f'data-testid="import-history-retry-{rolled_back_job_id}"' in response.text
        assert f'data-testid="import-history-delete-{rolled_back_job_id}"' in response.text
        assert f'data-testid="import-history-delete-{rollback_job_id}"' not in response.text
        assert f'data-testid="import-history-rollback-{paused_job_id}"' not in response.text
        assert f"resumeActiveImport({matching_job_id}, 2," in response.text
        assert f"resumeActiveImport({review_job_id}, 3," in response.text
        assert f"resumeActiveImport({paused_job_id}, 4," in response.text

    async def test_import_progress_partial_uses_shared_progress_contract(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_progress_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/progress-partial")

        assert response.status_code == 200
        assert 'data-testid="import-collection-progress"' in response.text
        assert "Scan run" not in response.text
        assert "app-progress-track" in response.text
        assert "app-progress-fill" in response.text
        assert "app-progress-value" in response.text
        assert 'data-testid="import-progress-phase-detail"' in response.text
        assert 'data-testid="import-progress-eta"' in response.text
        assert 'data-testid="import-progress-current-file"' in response.text
        assert 'data-testid="import-progress-current-file-name"' in response.text
        assert 'data-testid="import-progress-current-file-stage"' in response.text
        assert 'data-testid="import-progress-current-file-detail"' in response.text
        assert "Current item" in response.text
        assert 'data-testid="import-progress-recent-log"' not in response.text
        assert 'data-log-viewer-contract="v1"' not in response.text
        assert 'data-testid="import-progress-log-download"' in response.text
        assert f'href="/api/v1/import/{job_id}/logs/download"' in response.text
        log_download = response.text.split(
            'data-testid="import-progress-log-download"', maxsplit=1
        )[1].split("</a>", maxsplit=1)[0]
        assert 'class="btn-ghost btn-sm inline-flex items-center gap-2 shrink-0"' in (log_download)

    async def test_import_progress_partial_hydrates_review_snapshot(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/progress-partial")

        assert response.status_code == 200
        assert 'x-init="init()"' in response.text
        assert "&#34;status&#34;" in response.text
        assert "&#34;review&#34;" in response.text
        assert "&#34;review_summary&#34;" in response.text
        assert "&#34;recent_logs&#34;" in response.text
        assert 'data-testid="import-progress-phase-label"' in response.text
        assert 'data-testid="import-progress-continue"' in response.text
        action_bar_index = response.text.index('data-testid="import-progress-action-bar"')
        progress_card_index = response.text.index('class="section-card"')
        assert action_bar_index < progress_card_index

    async def test_import_progress_partial_restores_collection_footer_dock(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/progress-partial")

        assert response.status_code == 200
        assert (
            'id="page-footer-dock" data-testid="page-footer-dock" hx-swap-oob="innerHTML"'
        ) in response.text
        assert 'data-testid="import-collection-footer-dock"' in response.text
        assert 'data-testid="page-dock-pagination"' not in response.text
        assert 'data-testid="import-review-pagination"' not in response.text
        assert 'data-testid="import-conflicts-pagination"' not in response.text

    async def test_import_execute_progress_uses_top_action_bar_contract(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/progress-partial?next_step=5")

        assert response.status_code == 200
        action_bar_index = response.text.index('data-testid="import-progress-action-bar"')
        progress_card_index = response.text.index('class="section-card"')
        assert action_bar_index < progress_card_index

    async def test_import_execute_progress_holds_on_completion(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_execute_job(sec_db, status="completed")

        response = await authenticated_client.get(
            f"/import/{job_id}/progress-partial?next_step=5&mode=import"
        )

        assert response.status_code == 200
        assert 'data-testid="import-progress-continue-results"' in response.text
        assert "Continue to results" in response.text

    async def test_collection_restores_rollback_that_finished_before_navigation(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_execute_job(sec_db, status="rolled_back")

        response = await authenticated_client.get(
            f"/import?tab=collection&resume_job_id={job_id}&resume_step=4"
        )

        assert response.status_code == 200
        assert "resumeStep: 4" in response.text
        assert f"resumeJobId: {job_id}" in response.text
        assert "resumeJobStatus: &#34;rolled_back&#34;" in response.text
        assert "&#34;mode&#34;: &#34;rollback&#34;" in response.text

    async def test_rollback_progress_holds_on_completion(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_execute_job(sec_db, status="rolled_back")

        response = await authenticated_client.get(
            f"/import/{job_id}/progress-partial?next_step=3&mode=rollback"
        )

        assert response.status_code == 200
        assert 'data-testid="import-progress-view-history"' in response.text
        assert 'data-testid="import-progress-log-download"' in response.text
        assert "Rollback log" not in response.text

    async def test_import_results_partial_restores_collection_footer_dock(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_execute_job(sec_db, status="completed")

        response = await authenticated_client.get(f"/import/{job_id}/results-partial")

        assert response.status_code == 200
        assert (
            'id="page-footer-dock" data-testid="page-footer-dock" hx-swap-oob="innerHTML"'
        ) in response.text
        assert 'data-testid="import-collection-footer-dock"' in response.text
        assert 'data-testid="page-dock-pagination"' not in response.text
        assert 'data-testid="import-review-pagination"' not in response.text
        assert 'data-testid="import-conflicts-pagination"' not in response.text

    async def test_import_progress_state_returns_durable_snapshot(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_progress_job(sec_db)
        from pullbox.models.import_job import ImportJob

        async with sec_db() as session:
            job = await session.get(ImportJob, job_id)
            assert job is not None
            job.progress_snapshot = {
                "snapshot_version": 2,
                "job_id": job_id,
                "status": "scanning",
                "mode": "scan",
                "phase": "scanning",
                "progress": 27,
                "message": "Discovered 3 series · 12/42 files processed.",
                "current_series": "Batman",
                "current_series_name": "Batman",
                "estimated_seconds_remaining": 91,
                "progress_revision": 4,
            }
            job.progress_revision = 4
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/progress-state")

        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "scanning"
        assert payload["phase"] == "scanning"
        assert payload["progress"] == 27
        assert payload["mode"] == "scan"
        assert payload["progress_revision"] == 4
        assert payload["message"] == "Discovered 3 series · 12/42 files processed."
        assert payload["current_series"] == "Batman"
        assert payload["estimated_seconds_remaining"] == 91
        assert payload["scan_total_files"] == 42
        assert payload["review_summary"]["files_total"] == 42
        assert "recent_logs" in payload

    async def test_import_progress_state_prefers_cancelled_job_state_over_stale_live_event(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from datetime import UTC, datetime

        from pullbox.models.import_job import ImportJob, ImportJobStatus, ImportSourceType
        from pullbox.schemas.import_job import ImportProgressEvent
        from pullbox.tasks.import_task import remove_progress_queue, set_latest_progress_event

        async with sec_db() as session:
            job = ImportJob(
                source_path="/tmp/import-progress-cancelled",
                source_type=ImportSourceType.FILESYSTEM,
                status=ImportJobStatus.CANCELLED,
                import_started_at=datetime.now(UTC),
                progress_snapshot={
                    "status": "paused",
                    "phase": "importing",
                    "progress": 76,
                    "message": "Processed 19/25 review groups",
                },
                error_message="Import cancelled by user.",
            )
            session.add(job)
            await session.commit()
            job_id = job.id

        set_latest_progress_event(
            ImportProgressEvent(
                job_id=job_id,
                status=ImportJobStatus.IMPORTING,
                phase="importing",
                progress=76,
                message="Processed 19/25 review groups",
                current_series="Stale series",
            )
        )

        try:
            response = await authenticated_client.get(f"/import/{job_id}/progress-state")
        finally:
            remove_progress_queue(job_id)

        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "cancelled"
        assert payload["phase"] == "done"
        assert payload["progress"] == 100
        assert payload["message"] == "Import cancelled by user."

    async def test_import_progress_state_ignores_stale_live_event_cache(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportJob, ImportJobStatus
        from pullbox.schemas.import_job import ImportProgressEvent
        from pullbox.tasks.import_task import remove_progress_queue, set_latest_progress_event

        job_id = await _seed_import_progress_job(sec_db)

        async with sec_db() as session:
            job = await session.get(ImportJob, job_id)
            assert job is not None
            job.progress_snapshot = {
                "snapshot_version": 2,
                "job_id": job_id,
                "status": "scanning",
                "mode": "scan",
                "phase": "matching",
                "progress": 63,
                "message": "Matching against ComicVine...",
                "current_item_stage": "matching",
                "current_item_stage_label": "Matching series against ComicVine",
                "progress_revision": 9,
            }
            job.progress_revision = 9
            await session.commit()

        set_latest_progress_event(
            ImportProgressEvent(
                job_id=job_id,
                status=ImportJobStatus.SCANNING,
                mode="scan",
                phase="scanning",
                progress=12,
                message="Stale cache event",
                progress_revision=3,
            )
        )

        try:
            response = await authenticated_client.get(f"/import/{job_id}/progress-state")
        finally:
            remove_progress_queue(job_id)

        assert response.status_code == 200
        payload = response.json()
        assert payload["phase"] == "matching"
        assert payload["progress"] == 63
        assert payload["message"] == "Matching series..."
        assert payload["current_item_stage_label"] == "Matching series"
        assert payload["progress_revision"] == 9

    async def test_import_progress_state_review_revision_beats_live_heartbeat(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from unittest.mock import AsyncMock, patch

        from pullbox.models.import_job import ImportJob, ImportJobStatus, ImportSourceType
        from pullbox.schemas.import_job import ImportProgressEvent
        from pullbox.tasks.import_task import _publish_progress_event, remove_progress_queue

        async with sec_db() as session:
            job = ImportJob(
                source_path="/tmp/import-progress-review",
                source_type=ImportSourceType.FILESYSTEM,
                status=ImportJobStatus.REVIEW,
                progress_revision=13,
                progress_snapshot={
                    "snapshot_version": 2,
                    "status": "review",
                    "mode": "scan",
                    "phase": "review",
                    "progress": 100,
                    "message": "Ready for review",
                    "progress_revision": 13,
                },
            )
            session.add(job)
            await session.commit()
            job_id = job.id

        try:
            with patch("pullbox.tasks.import_task.publish", new_callable=AsyncMock):
                await _publish_progress_event(
                    ImportProgressEvent(
                        job_id=job_id,
                        status=ImportJobStatus.FILE_MATCHING,
                        mode="scan",
                        phase="file_matching",
                        progress=74,
                        message="Still loading issue targets...",
                        progress_revision=27,
                        ephemeral_progress=True,
                        current_item_kind="series",
                        current_item_stage="issue_targets",
                    )
                )

            response = await authenticated_client.get(f"/import/{job_id}/progress-state")
        finally:
            remove_progress_queue(job_id)

        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "review"
        assert payload["phase"] == "review"
        assert payload["progress"] == 100
        assert payload["message"] == "Ready for review"
        assert payload["progress_revision"] == 28

    async def test_import_review_partial_renders_series_no_match_diagnostics(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 1)
            assert series is not None
            series.cv_id = 9001
            series.cv_title = "Review Series 1"
            series.cv_year = 2021
            series.cv_url = "https://comicvine.gamespot.com/review-series-1/4050-9001/"
            series.cv_publisher = "Test Publisher"
            series.cv_issue_count = 18
            series.cv_match_method = "exact_title_year"
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/review-partial?status=series")

        assert response.status_code == 200
        assert 'data-testid="import-review-workspace-table"' in response.text
        assert "4050-None" not in response.text
        assert "4050-410" in response.text
        assert "Test Publisher" in response.text
        assert "ready series" in response.text
        assert "Follow-up" in response.text
        assert "Below 70% threshold" in response.text
        assert "Candidate Series 11" in response.text
        assert 'data-import-review-selectable="1"' in response.text
        assert 'data-import-review-selectable="11"' not in response.text
        assert "Save conflict choices" not in response.text
        assert "Import settings" not in response.text
        assert "Review your library" not in response.text
        assert response.text.index('data-testid="import-review-action-bar"') < response.text.index(
            'data-testid="import-review-subtabs"'
        )

    async def test_import_review_partial_explains_selected_layout_review(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 11)
            assert series is not None
            series.diagnostics = {
                "kind": "source_layout_review",
                "reason": "selected_layout_no_match",
                "rejection_reason": (
                    "This file does not fit the selected source layout. "
                    "Review its series before importing."
                ),
                "source_layout_review_files": 1,
            }
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/review-partial")

        assert response.status_code == 200
        assert 'data-testid="import-review-layout-review"' in response.text
        assert "Layout review" in response.text
        assert "1 file does not fit the selected source layout" in response.text
        assert "will not be matched automatically" in response.text

    async def test_import_review_partial_explains_uncertain_volume_without_custom_layout(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        message = "The volume folder does not identify a unique series release."
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 11)
            assert series is not None
            series.diagnostics = {
                "kind": "source_layout_review",
                "reason": "volume_leaf_release_unconfirmed",
                "rejection_reason": message,
            }
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/review-partial")

        assert response.status_code == 200
        assert message in response.text
        assert "not fit the selected source layout" not in response.text

    async def test_import_review_partial_explains_incompatible_mylar_path(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 11)
            assert series is not None
            series.diagnostics = {
                "kind": "mylar3_path_incompatible",
                "reason": "mapped_path_missing",
                "rejection_reason": ("The mapped Mylar comic folder is not available to Pullbox."),
                "mylar3_path": {
                    "status": "missing",
                    "mapping_applied": True,
                },
            }
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/review-partial")

        assert response.status_code == 200
        assert 'data-testid="import-review-mylar-path-review"' in response.text
        assert "Mylar path review" in response.text
        assert "The mapped Mylar comic folder is not available to Pullbox." in response.text
        assert "Correct the Mylar path mapping and retry this import." in response.text

    async def test_import_review_hides_confirmed_mylar_mapping_snapshot(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportJob, ImportSourceType

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            job = await session.get(ImportJob, job_id)
            assert job is not None
            job.source_type = ImportSourceType.MYLAR3
            job.mylar3_path_map = {
                "/books/current": "/comics/current",
                "/books/archive": "/comics/archive",
            }
            job.mylar3_path_map_confirmed = True
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/review-partial")

        assert response.status_code == 200
        assert 'data-testid="import-review-mylar-path-snapshot"' not in response.text
        assert "Confirmed Mylar path mapping" not in response.text
        assert "frozen Step 1 snapshot" not in response.text

    async def test_import_review_partial_renders_matched_file_target_tables(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import (
            ImportedFile,
            ImportedFileStatus,
            ImportedSeries,
        )

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            matched_series = (
                await session.execute(
                    select(ImportedSeries).where(
                        ImportedSeries.import_job_id == job_id,
                        ImportedSeries.raw_series_name == "Review Series 1",
                    )
                )
            ).scalar_one()
            duplicate_series = (
                await session.execute(
                    select(ImportedSeries).where(
                        ImportedSeries.import_job_id == job_id,
                        ImportedSeries.raw_series_name == "Review Series 9",
                    )
                )
            ).scalar_one()
            matched_file = (
                await session.execute(
                    select(ImportedFile)
                    .where(
                        ImportedFile.import_series_id == matched_series.id,
                        ImportedFile.status == ImportedFileStatus.MATCHED,
                    )
                    .order_by(ImportedFile.id.asc())
                    .limit(1)
                )
            ).scalar_one()
            duplicate_file = (
                await session.execute(
                    select(ImportedFile)
                    .where(
                        ImportedFile.import_series_id == duplicate_series.id,
                        ImportedFile.status == ImportedFileStatus.MATCHED,
                    )
                    .order_by(ImportedFile.id.asc())
                    .limit(1)
                )
            ).scalar_one()

            matched_file.matched_issue_cv_id = 81001
            matched_file.parsed_issue_number = 1.0
            matched_file.diagnostics = {"target_issue_number": 4.0}
            duplicate_file.matched_issue_cv_id = 89001
            duplicate_file.parsed_issue_number = 1.0
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/review-partial?status=series")

        assert response.status_code == 200
        assert 'data-testid="import-review-file-target"' in response.text
        assert "CV 81001" in response.text
        assert "Review Series 1 #1.cbz" in response.text
        assert "Review Series 9 #1.cbz" in response.text
        assert 'href="https://comicvine.gamespot.com/issue/4000-81001/"' in response.text
        assert 'href="https://comicvine.gamespot.com/issue/4000-89001/"' in response.text
        assert "Issue 4" in response.text
        assert "Issue 1" in response.text

    async def test_import_review_needs_series_keeps_files_in_read_only_inventory(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedFile, ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            needs_series = (
                await session.execute(
                    select(ImportedSeries).where(
                        ImportedSeries.import_job_id == job_id,
                        ImportedSeries.raw_series_name == "Review Series 11",
                    )
                )
            ).scalar_one()
            first_file = (
                await session.execute(
                    select(ImportedFile)
                    .where(ImportedFile.import_series_id == needs_series.id)
                    .order_by(ImportedFile.id.asc())
                    .limit(1)
                )
            ).scalar_one()
            first_file.has_comicinfo = True
            first_file.diagnostics = {
                "source_metadata": {
                    "filename_parse": {
                        "series_name": "Parsed Series 11",
                        "issue_number": 1.0,
                        "year": 2031,
                    },
                    "comicinfo": {
                        "series": "Embedded Series 11",
                        "number": "1",
                        "year": "2031",
                        "title": "Embedded Title",
                        "web": "https://comicvine.gamespot.com/example/4000-111111/",
                    },
                }
            }
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=needs_series"
        )

        assert response.status_code == 200
        assert 'data-testid="import-review-series-file-details"' not in response.text
        assert 'data-testid="import-review-series-file-group-no_match"' not in response.text
        assert "Files in this folder" not in response.text
        assert "Review Series 11 #1.cbz" not in response.text
        inventory = await authenticated_client.get(
            f"/import/{job_id}/series/{needs_series.id}/files"
        )
        assert inventory.status_code == 200
        assert "Review Series 11 #1.cbz" in inventory.text
        assert "/tmp/review-11" in inventory.text
        assert "Change issue" not in inventory.text
        assert "Files tied to this unresolved series row" not in response.text
        assert "/tmp/review-11/file-1.cbz" not in response.text
        assert "Parsed From File Name" not in response.text
        assert "Parsed Series 11" not in response.text
        assert "Embedded ComicInfo.xml" not in response.text
        assert "Embedded Series 11" not in response.text
        assert "https://comicvine.gamespot.com/example/4000-111111/" not in response.text

    async def test_import_review_series_status_views_keep_connected_table_contract(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        for status_filter in ("", "matched", "no_match", "duplicate"):
            query = f"?status={status_filter}" if status_filter else ""
            response = await authenticated_client.get(f"/import/{job_id}/review-partial{query}")

            assert response.status_code == 200
            assert 'data-testid="import-review-subtabs"' in response.text
            assert 'class="downloads-table-wrap is-clipped"' in response.text
            assert 'data-testid="import-review-workspace-table"' in response.text
            assert response.text.index(
                'class="downloads-table-wrap is-clipped"'
            ) < response.text.index('data-testid="import-review-workspace-table"')
            assert 'data-testid="import-collection-conflicts"' not in response.text
            assert "Save conflict choices" not in response.text

    async def test_import_review_conflicts_filter_uses_series_count(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/review-partial")

        assert response.status_code == 200
        conflict_filter = re.search(
            r'data-testid="import-review-lane-confirm"[\s\S]*?</button>', response.text
        )
        assert conflict_filter is not None
        assert ">(2)</span>" in conflict_filter.group(0)
        assert ">(4)</span>" not in conflict_filter.group(0)

    async def test_import_review_conflicts_view_expands_file_keep_choices_by_default(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=conflicts"
        )

        assert response.status_code == 200
        assert 'data-testid="import-review-keep-selected-copy"' in response.text
        assert 'data-testid="import-review-conflict-card"' in response.text
        assert "data-import-review-detail-row" in response.text
        assert 'aria-expanded="false"' in response.text
        assert "Duplicate copies" in response.text
        assert "Keep selected copy" in response.text
        assert "Save conflict choices" not in response.text
        assert 'data-testid="import-review-copy-choice"' in response.text
        assert 'type="radio"' in response.text

    async def test_import_review_conflicts_view_hides_file_choice_toolbar_for_series_conflicts(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import (
            ImportedFile,
            ImportedFileStatus,
            ImportedSeries,
            ImportSeriesStatus,
        )

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = (
                (
                    await session.execute(
                        select(ImportedSeries)
                        .where(ImportedSeries.import_job_id == job_id)
                        .order_by(ImportedSeries.id.asc())
                    )
                )
                .scalars()
                .first()
            )
            assert series is not None
            series.status = ImportSeriesStatus.NO_MATCH
            series.cv_id = None
            series.cv_title = None
            series.cv_match_score = None
            series.diagnostics = {
                "kind": "series_conflict",
                "reason": "ambiguous_candidates",
                "normalized_query": "review series 1",
                "selected_candidate": {
                    "title": "Review Series One",
                    "year": 2021,
                    "score_pct": 98,
                },
                "competing_candidate": {
                    "title": "Review Series",
                    "year": 2020,
                    "score_pct": 92,
                },
                "top_candidates": [
                    {
                        "title": "Review Series One",
                        "year": 2021,
                        "publisher": "Candidate Publisher",
                        "score_pct": 98,
                        "rejection_reasons": ["Highest score"],
                    },
                    {
                        "title": "Review Series",
                        "year": 2020,
                        "publisher": "Candidate Publisher",
                        "score_pct": 92,
                        "rejection_reasons": ["Ambiguous near match"],
                    },
                ],
            }

            conflict_files = (
                (
                    await session.execute(
                        select(ImportedFile).where(
                            ImportedFile.import_job_id == job_id,
                            ImportedFile.status == ImportedFileStatus.CONFLICT,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for imp_file in conflict_files:
                imp_file.status = ImportedFileStatus.MATCHED
                imp_file.conflict_group_id = None
                imp_file.is_preferred = False
            conflict_series = (
                (
                    await session.execute(
                        select(ImportedSeries).where(
                            ImportedSeries.import_job_id == job_id,
                            ImportedSeries.files_conflict > 0,
                        )
                    )
                )
                .scalars()
                .all()
            )
            for item in conflict_series:
                item.files_conflict = 0
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=conflicts"
        )

        assert response.status_code == 200
        assert "Choose between series matches" in response.text
        assert "Review Series One" in response.text
        assert "Ambiguous near match" in response.text
        assert 'data-testid="import-review-search-cv-action"' in response.text
        assert "Save conflict choices" not in response.text
        assert 'type="radio"' not in response.text

    async def test_import_review_partial_uses_shared_pagination_contract(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_large_conflict_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/review-partial?page=2")

        assert response.status_code == 200
        assert 'name="review_page" value="2"' in response.text
        assert (
            'id="page-footer-dock" data-testid="page-footer-dock" hx-swap-oob="innerHTML"'
        ) in response.text
        assert 'data-testid="import-review-pagination"' in response.text
        assert 'data-testid="page-dock-pagination"' in response.text
        assert (
            f'hx-get="/import/{job_id}/review-partial?status=confirm&amp;sort=confidence&amp;page=1"'
            in response.text
        )
        assert 'hx-push-url="false"' in response.text
        assert "per page" in response.text
        assert ">25<" in response.text
        table_shell_index = response.text.index('class="downloads-table-wrap is-clipped"')
        footer_index = response.text.index('data-testid="page-footer-dock"')
        assert table_shell_index < footer_index
        assert (
            'data-testid="import-review-pagination"'
            not in response.text[table_shell_index:footer_index]
        )

    async def test_import_review_partial_renders_series_candidate_conflict(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedSeries, ImportSeriesStatus

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 1)
            assert series is not None
            series.status = ImportSeriesStatus.NO_MATCH
            series.cv_id = None
            series.cv_title = None
            series.cv_year = None
            series.cv_publisher = None
            series.cv_issue_count = None
            series.cv_match_score = None
            series.cv_match_method = None
            series.diagnostics = {
                "kind": "series_conflict",
                "reason": "ambiguous_candidates",
                "normalized_query": "chicken devil",
                "raw_year": 2022,
                "threshold": 0.7,
                "selected_candidate": {
                    "title": "Chicken Devils",
                    "year": 2022,
                },
                "competing_candidate": {
                    "title": "Chicken Devil",
                    "year": 2021,
                },
                "top_candidates": [
                    {
                        "title": "Chicken Devils",
                        "year": 2022,
                        "publisher": "AfterShock Comics",
                        "issue_count": 4,
                        "score_pct": 97,
                        "rejection_reasons": ["Pluralized title outranked an exact-title near-tie"],
                    },
                    {
                        "title": "Chicken Devil",
                        "year": 2021,
                        "publisher": "AfterShock Comics",
                        "issue_count": 4,
                        "score_pct": 90,
                        "rejection_reasons": [
                            "Exact title candidate stayed within the ambiguity margin"
                        ],
                    },
                ],
            }
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/review-partial")

        assert response.status_code == 200
        assert "Choose between series matches" in response.text
        assert "Chicken Devils" in response.text
        assert "Chicken Devil" in response.text
        assert "Exact title candidate stayed within the ambiguity margin" in response.text
        assert "Pluralized title outranked an exact-title near-tie" in response.text
        assert 'data-testid="import-review-search-cv-action"' in response.text
        assert "Save conflict choices" not in response.text

    async def test_import_series_details_partial_renders_grouped_diagnostics(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/series/9/details-partial")

        assert response.status_code == 200
        assert 'data-testid="import-series-details-modal"' in response.text
        assert "max-h-[calc(100vh-5rem)]" in response.text
        assert 'class="modal-body min-h-0"' in response.text
        assert "Series details" in response.text
        assert "All the files tied to this series for review." in response.text
        assert "Importable files" in response.text
        assert "Already Owned" in response.text
        assert "Extra Incoming Files" in response.text
        assert "No Match" in response.text
        assert (
            "No import action is available for this file from the Series view." not in response.text
        )
        assert 'data-testid="import-series-details-group-' in response.text
        assert "rounded-xl border border-pb-border bg-pb-card/70" not in response.text
        assert 'data-testid="import-series-details-select-all-duplicate"' in response.text
        assert 'data-testid="import-series-details-deselect-all-duplicate"' in response.text
        assert 'data-testid="import-file-assign-action"' not in response.text
        assert 'data-testid="import-file-reassign-action"' not in response.text
        assert 'data-testid="import-file-repair-action"' not in response.text

    async def test_import_series_details_partial_links_conflicts_without_keep_controls(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/series/7/details-partial")

        assert response.status_code == 200
        assert "Conflicts" in response.text
        assert "Use Conflicts tab" in response.text
        assert 'data-testid="import-series-details-open-conflicts"' not in response.text

    async def test_import_series_details_partial_shows_pending_files_for_no_match_series(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id, series_id = await _seed_import_pending_no_match_series_job(sec_db)

        response = await authenticated_client.get(
            f"/import/{job_id}/series/{series_id}/details-partial"
        )

        assert response.status_code == 200
        assert 'data-testid="import-series-details-group-no_match"' in response.text
        assert "Negation 02 (CrossGen 2003).cbz" in response.text
        assert "Negation 04 (CrossGen 2004).cbz" in response.text
        assert "Diagnostics only" in response.text
        assert 'type="radio"' not in response.text

    async def test_import_review_partial_omits_removed_import_settings_card(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)
        response = await authenticated_client.get(f"/import/{job_id}/review-partial")

        assert response.status_code == 200
        assert "Import settings" not in response.text
        assert "Update embedded ComicInfo.xml from matched issue" not in response.text
        assert "Ingest behavior now follows the global Media settings" not in response.text
        assert 'data-testid="import-review-update-comicinfo-toggle"' not in response.text

    async def test_import_series_details_partial_renders_metadata_conflict_diagnostics(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import (
            ImportedFile,
            ImportedFileStatus,
            ImportedSeries,
            ImportSeriesStatus,
        )

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 1)
            assert series is not None
            series.status = ImportSeriesStatus.NO_MATCH
            series.diagnostics = {
                "kind": "series_no_match",
                "reason": "file_metadata_conflict",
                "normalized_query": "chicken devil",
                "raw_year": 2022,
                "threshold": 0.7,
                "top_candidates": [
                    {
                        "title": "Chicken Devils",
                        "year": 2022,
                        "publisher": "Aftershock Comics",
                        "issue_count": 4,
                        "score_pct": 97,
                        "rejection_reasons": [
                            (
                                "ComicInfo issue ID points to 'Chicken Devils', "
                                "but the source series title is 'Chicken Devil'."
                            )
                        ],
                    }
                ],
            }
            file_row = (
                (
                    await session.execute(
                        select(ImportedFile)
                        .where(ImportedFile.import_series_id == series.id)
                        .order_by(ImportedFile.id.asc())
                    )
                )
                .scalars()
                .first()
            )
            assert file_row is not None
            file_row.status = ImportedFileStatus.NO_MATCH
            file_row.parsed_series = "Chicken Devil"
            file_row.parsed_year = 2022
            file_row.has_comicinfo = True
            file_row.diagnostics = {
                "kind": "metadata_conflict",
                "rejection_reason": (
                    "ComicInfo issue ID points to 'Chicken Devils', "
                    "but the source series title is 'Chicken Devil'."
                ),
                "source_series": "Chicken Devil",
                "target_series": "Chicken Devils",
                "target_series_year": 2022,
                "series_similarity": 0.9741,
                "series_match_type": "fuzzy",
                "comicinfo": {
                    "series": "Chicken Devil",
                    "number": "4",
                    "year": 2022,
                    "title": "The Chicken is in the Details",
                    "web": "https://comicvine.gamespot.com/chicken-devil-4-the-chicken-is-in-the-details/4000-905404/",
                },
            }
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/series/1/details-partial")

        assert response.status_code == 200
        assert 'data-testid="import-series-details-metadata-conflict"' in response.text
        assert "ComicInfo.xml" in response.text
        assert (
            "The file name and embedded ComicInfo.xml point to different series." in response.text
        )
        assert "Review this file manually to verify its provenance." in response.text
        assert "Parsed From File Name" in response.text
        assert "Embedded ComicInfo.xml" in response.text
        assert "Chicken Devils" in response.text
        assert (
            "https://comicvine.gamespot.com/chicken-devil-4-the-chicken-is-in-the-details/4000-905404/"
            in response.text
        )

    async def test_import_series_details_partial_duplicate_series_shows_selection_controls(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/series/9/details-partial")

        assert response.status_code == 200
        assert 'data-testid="import-series-details-select-all-duplicate"' in response.text
        assert 'data-testid="import-series-details-deselect-all-duplicate"' in response.text
        assert 'data-testid="import-series-details-duplicate-file-select"' in response.text
        assert "Import this matched file" in response.text
        assert "importable selected" in response.text

    async def test_import_series_details_partial_duplicate_copy_rows_are_read_only(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from sqlalchemy import select

        from pullbox.models.import_job import (
            ImportedFile,
            ImportedFileStatus,
            ImportedSeries,
        )

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 9)
            assert series is not None
            series.files_duplicate = 1
            files = list(
                (
                    await session.execute(
                        select(ImportedFile)
                        .where(ImportedFile.import_series_id == series.id)
                        .order_by(ImportedFile.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            files[2].status = ImportedFileStatus.DUPLICATE_FILE
            files[2].include_in_import = False
            files[2].duplicate_group_id = 77
            files[2].duplicate_of_file_id = files[0].id
            files[2].diagnostics = {
                "kind": "duplicate_copy",
                "duplicate_group_id": 77,
                "duplicate_of_file_id": files[0].id,
                "representative_file_name": files[0].file_name,
                "duplicate_reason": "exact_duplicate",
                "target_state": "wanted",
            }
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/series/9/details-partial")

        assert response.status_code == 200
        assert "Extra Incoming Files" in response.text
        assert (
            "Excluded because another incoming file for this same issue was kept" in response.text
        )
        assert "Kept incoming file Review Series 9 #1.cbz" in response.text
        assert "/tmp/review-9/file-3.cbz" in response.text
        assert 'data-testid="import-file-assign-action"' not in response.text
        assert 'data-testid="import-file-reassign-action"' not in response.text

    async def test_import_review_partial_non_actionable_duplicate_hides_review_action(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 9)
            assert series is not None
            series.files_matched = 0
            series.files_already_owned = 2
            series.files_no_match = 1
            series.diagnostics = {
                **(series.diagnostics or {}),
                "actionable_duplicate_merge": False,
                "fully_owned_series": True,
                "existing_issue_count": 1,
                "owned_issue_count": 1,
            }
            files = list(
                (
                    await session.execute(
                        select(ImportedFile).where(ImportedFile.import_series_id == series.id)
                    )
                )
                .scalars()
                .all()
            )
            files[0].status = ImportedFileStatus.ALREADY_OWNED
            files[0].include_in_import = False
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=duplicate"
        )

        assert response.status_code == 200
        assert 'aria-label="Import ready files for Review Series 9"' not in response.text
        assert 'aria-label="Import ready files for Review Series 10"' in response.text
        assert "2 already owned" in response.text
        assert "Only missing issues can be added" in response.text

    async def test_import_review_duplicate_rows_with_issue_work_hide_series_menu(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=duplicate"
        )

        assert response.status_code == 200
        assert "Some files need an issue match" in response.text
        assert 'data-testid="import-review-unmatch-action"' not in response.text

    async def test_import_review_matched_rows_show_not_this_series_action(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = (
                (
                    await session.execute(
                        select(ImportedSeries)
                        .where(ImportedSeries.import_job_id == job_id)
                        .order_by(ImportedSeries.id.asc())
                        .limit(1)
                    )
                )
                .scalars()
                .first()
            )
            assert series is not None
            series.cv_id = 143970
            series.cv_title = "Savage Tales One-Shot"
            series.cv_year = 2022
            series.cv_match_score = 0.84
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/review-partial?status=matched")

        assert response.status_code == 200
        assert 'data-testid="import-review-unmatch-action"' in response.text
        assert "unmatchSeriesMatch(1)" in response.text
        assert "Not this series" in response.text

    async def test_import_series_details_partial_non_actionable_duplicate_is_read_only(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 9)
            assert series is not None
            series.files_matched = 0
            series.files_already_owned = 2
            series.files_no_match = 1
            series.diagnostics = {
                **(series.diagnostics or {}),
                "actionable_duplicate_merge": False,
                "fully_owned_series": True,
                "existing_issue_count": 1,
                "owned_issue_count": 1,
            }
            files = list(
                (
                    await session.execute(
                        select(ImportedFile).where(ImportedFile.import_series_id == series.id)
                    )
                )
                .scalars()
                .all()
            )
            files[0].status = ImportedFileStatus.ALREADY_OWNED
            files[0].include_in_import = False
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/series/9/details-partial")

        assert response.status_code == 200
        assert 'data-testid="import-series-details-select-all-duplicate"' not in response.text
        assert 'data-testid="import-series-details-deselect-all-duplicate"' not in response.text
        assert "informational only" in response.text
        assert 'data-testid="import-file-assign-action"' not in response.text
        assert 'data-testid="import-file-reassign-action"' not in response.text

    async def test_import_review_no_match_filter_hides_selection_column_and_disables_bulk_buttons(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)
        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=no_match"
        )

        assert response.status_code == 200
        assert 'data-import-review-selectable="11"' not in response.text
        assert 'data-import-review-selectable="12"' not in response.text
        assert "Select all ready" not in response.text
        assert "Deselect all" not in response.text
        assert "Search ComicVine" in response.text

    async def test_import_review_no_match_filter_excludes_series_conflicts(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 11)
            assert series is not None
            series.diagnostics = {
                "kind": "series_conflict",
                "reason": "metadata_signal_conflict",
                "normalized_query": "review series 11",
                "top_candidates": [
                    {"title": "Review Series 11", "score_pct": 91},
                    {"title": "Review Series Eleven", "score_pct": 89},
                ],
            }
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=no_match"
        )

        assert response.status_code == 200
        assert "Review Series 11" not in response.text
        assert "Review Series 12" in response.text
        assert "Review conflict" not in response.text

    async def test_import_review_no_match_filter_labels_series_found_file_mismatches(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 11)
            assert series is not None
            series.cv_id = 170538
            series.cv_title = "Absolute Wonder Woman 2026 Annual"
            series.user_selected_cv_id = 170538
            series.diagnostics = {
                "kind": "series_no_match",
                "reason": "file_no_match",
                "normalized_query": "absolute wonder woman",
                "raw_year": 2026,
                "top_candidates": [
                    {
                        "title": "Absolute Wonder Woman 2026 Annual",
                        "score_pct": 100,
                        "rejection_reasons": [
                            (
                                "Series matched, but no files could be matched "
                                "to issues in that series."
                            )
                        ],
                    }
                ],
                "unmatched_files": [
                    {
                        "file_name": "Absolute Wonder Woman 2026 Annual.cbz",
                        "parsed_series": "Absolute Wonder Woman",
                        "parsed_issue_number": 1.0,
                    }
                ],
            }
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=no_match"
        )

        assert response.status_code == 200
        assert "Some files need an issue match" in response.text
        assert 'data-testid="import-review-reconcile-action"' in response.text
        assert "Match issues" in response.text
        assert "Change ComicVine match" in response.text

    async def test_import_review_needs_issue_match_view_uses_reconcile_action(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 11)
            assert series is not None
            series.cv_id = 166903
            series.cv_title = "Powers 25"
            series.user_selected_cv_id = 166903
            series.files_matched = 0
            series.files_no_match = 1
            series.diagnostics = {
                "kind": "series_no_match",
                "reason": "file_no_match",
                "normalized_query": "powers 25",
                "raw_year": 2026,
                "unmatched_files": [
                    {
                        "file_name": "Powers 009.cbz",
                        "parsed_issue_number": 25.0,
                    }
                ],
            }
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=needs_issue"
        )

        assert response.status_code == 200
        assert 'data-testid="import-review-reconcile-action"' in response.text
        assert 'hx-get="/import/' in response.text
        assert "/reconcile" in response.text
        assert "Match issues" in response.text
        assert 'data-testid="import-review-more-actions"' not in response.text
        known_series_row = response.text.split(f'data-import-review-series-row="{series.id}"', 1)[
            1
        ].split("</tbody>", 1)[0]
        choose_issue = re.search(
            r'<button[^>]*data-testid="import-review-choose-issue"[^>]*>', known_series_row
        )
        assert choose_issue is not None
        assert 'aria-expanded="false"' in choose_issue.group(0)
        assert 'aria-controls="import-review-issue-choices-' in choose_issue.group(0)
        assert "toggleReviewIssueChoices(" in choose_issue.group(0)
        assert "hx-get=" not in choose_issue.group(0)

    async def test_import_review_needs_issue_match_includes_duplicate_rows(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=needs_issue"
        )

        assert response.status_code == 200
        assert "Review Series 9" in response.text
        assert "Review Series 10" in response.text
        assert "Match issues" in response.text
        assert "Already in library" in response.text

    async def test_import_review_same_comic_rows_omit_more_actions_menu(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from sqlalchemy import select

        from pullbox.models.import_job import ImportedFile, ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 7)
            assert series is not None
            files = list(
                (
                    await session.scalars(
                        select(ImportedFile).where(ImportedFile.import_series_id == series.id)
                    )
                ).all()
            )
            for file in files:
                if file.status.value == "conflict":
                    file.diagnostics = {
                        **file.diagnostics,
                        "conflict_class": "series_mismatch",
                    }
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=decide&reason=same_comic_review"
        )

        assert response.status_code == 200
        assert "Files disagree about the comic" in response.text
        row = response.text.split(f'data-import-review-series-row="{series.id}"', 1)[1]
        row = row.split("</tbody>", 1)[0]
        assert 'data-testid="import-review-more-actions"' not in row

    async def test_import_review_duplicate_copy_actions_preserve_styled_menu_options(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 7)
            assert series is not None
            series.cv_id = 507
            series.cv_title = "Review Series 7"
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=confirm&reason=duplicate_copy_confirm"
        )

        assert response.status_code == 200
        assert "Choose which copy to import" in response.text
        row = response.text.split('data-import-review-series-row="7"', 1)[1]
        row = row.split("</tbody>", 1)[0]
        assert "Keep suggested" in row
        change = re.search(r'<button[^>]*data-testid="import-review-change-copies"[^>]*>', row)
        assert change is not None
        assert "btn-ghost" in change.group(0)
        assert "btn-sm" in change.group(0)
        assert 'data-testid="import-review-more-actions"' in row
        assert 'data-testid="import-review-copy-menu"' in row
        assert 'role="menu"' in row
        assert 'role="menuitem"' in row
        assert row.count('class="import-review-row-menu-item"') == 4
        assert "Change ComicVine match" in row
        assert "Not this series" in row
        assert "View files" in row
        assert "Skip series" in row
        assert "Skip this row" not in row
        input_css = Path("src/pullbox/ui/static/css/input.css").read_text(encoding="utf-8")
        assert (
            ".import-review-row-menu-item:hover,\n"
            ".import-review-row-menu-item:focus-visible {\n"
            "  background: var(--pb-interactive-dim);\n"
            "  color: var(--pb-interactive);\n"
            "}"
        ) in input_css

    async def test_import_review_fix_source_menu_omits_series_matching_actions(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 1)
            assert series is not None
            series.cv_id = 9001
            series.cv_title = "Review Series 1"
            session.add(
                ImportedFile(
                    import_job_id=job_id,
                    import_series_id=series.id,
                    file_path="/tmp/review-1/corrupt.cbz",
                    file_name="Corrupt Download.cbz",
                    file_size=694,
                    file_format="cbz",
                    status=ImportedFileStatus.SAFETY_BLOCKED,
                    diagnostics={
                        "safety_block": {
                            "category": "archive_inspection_failed",
                            "code": "archive_inspection_failed",
                            "reason": "Archive could not be inspected",
                            "overrideable": False,
                        }
                    },
                )
            )
            series_id = series.id
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=fix_source&reason=archive_inspection_failed"
        )

        assert response.status_code == 200
        assert "Technical detail" not in response.text
        menu = response.text.split(f'id="import-review-menu-{series_id}"', 1)[1]
        menu = menu.split("</div>", 1)[0]
        assert "View files" in menu
        assert "Skip series" in menu
        assert "Change ComicVine match" not in menu
        assert "Not this series" not in menu
        assert 'data-testid="import-review-unmatch-action"' not in menu

    async def test_import_review_needs_series_match_keeps_only_primary_search_action(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=needs_series"
        )

        assert response.status_code == 200
        assert "Search ComicVine" in response.text
        assert 'data-testid="import-review-primary-action"' in response.text
        assert 'data-testid="import-review-search-cv-action"' not in response.text
        assert 'data-testid="import-review-more-actions"' not in response.text
        assert 'data-testid="import-review-reconcile-action"' not in response.text
        assert "Candidate Series 11" in response.text

    async def test_import_review_large_file_filter_shows_direct_actions_without_summary_card(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 1)
            assert series is not None
            series.files_matched = 0
            series.diagnostics = {"safety_blocked_files": 1}
            session.add(
                ImportedFile(
                    import_job_id=job_id,
                    import_series_id=series.id,
                    file_path="/tmp/review-1/oversized.cbz",
                    file_name="Oversized Omnibus.cbz",
                    file_size=4_248_712_282,
                    file_format="cbz",
                    status=ImportedFileStatus.SAFETY_BLOCKED,
                    error_message="Archive decompressed size exceeds limit",
                    diagnostics={
                        "safety_block": {
                            "kind": "file_safety_blocked",
                            "reason": "Archive decompressed size exceeds limit",
                            "details": ["/tmp/review-1/oversized.cbz"],
                            "overrideable": True,
                        }
                    },
                )
            )
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=decide&reason=decompression_size_limit"
        )

        assert response.status_code == 200
        assert "Large file needs approval" in response.text
        assert "Oversized Omnibus.cbz" in response.text
        assert 'data-testid="import-review-safety-category-summary"' not in response.text
        assert 'data-testid="import-review-safety-category-details"' not in response.text
        assert "Decompression-size limit" not in response.text
        assert "Code: archive_decompressed_size_limit" not in response.text
        assert "Inspection details" not in response.text
        assert "Retry alone will not help" not in response.text
        assert "A one-time exception is available for eligible files" not in response.text
        assert "/tmp/review-1/oversized.cbz" not in response.text
        assert response.text.count('data-testid="import-review-allow-safety-file"') == 1
        assert response.text.count('data-testid="import-review-skip-safety-file"') == 1
        assert ">Allow</button>" in response.text
        assert ">Skip</button>" in response.text
        assert ">Allow once</button>" not in response.text
        assert ">Review file</button>" not in response.text
        assert 'data-testid="import-review-primary-action"' not in response.text
        assert 'data-testid="import-review-more-actions"' not in response.text
        assert 'data-testid="import-review-expand"' in response.text
        assert 'data-testid="import-review-safety-file-size">4.0 GB</p>' in response.text
        assert f'hx-post="/import/{job_id}/files/' in response.text
        assert "/safety/allow-once?status=decide&reason=decompression_size_limit" in response.text
        assert "/safety/skip?status=decide&reason=decompression_size_limit" in response.text
        assert 'hx-target="#import-step-review-shell"' in response.text

    async def test_import_review_non_overrideable_safety_block_hides_allow_action(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 1)
            assert series is not None
            series.files_matched = 0
            series.diagnostics = {"safety_blocked_files": 1}
            session.add(
                ImportedFile(
                    import_job_id=job_id,
                    import_series_id=series.id,
                    file_path="/tmp/review-1/corrupt.cbz",
                    file_name="Corrupt Download.cbz",
                    file_size=694,
                    file_format="cbz",
                    status=ImportedFileStatus.SAFETY_BLOCKED,
                    error_message="Archive could not be inspected",
                    diagnostics={
                        "safety_block": {
                            "kind": "file_safety_blocked",
                            "reason": "Archive could not be inspected",
                            "details": ["/tmp/review-1/corrupt.cbz"],
                            "overrideable": False,
                        }
                    },
                )
            )
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=safety_blocked"
        )

        assert response.status_code == 200
        assert "Corrupt Download.cbz" in response.text
        assert "Archive inspection failed" in response.text
        assert "Fix the source, then recheck" in response.text
        assert "This check cannot be overridden" in response.text
        assert 'data-testid="import-review-skip-safety-file"' in response.text
        assert 'data-testid="import-review-allow-safety-file"' not in response.text
        assert "/safety/allow-once?status=safety_blocked" not in response.text
        assert 'data-testid="import-review-skip-safety-file"' in response.text
        assert "/safety/skip?status=safety_blocked" in response.text

    async def test_import_review_one_page_category_offers_source_preserving_bulk_skip(
        self,
        authenticated_client,
        sec_db,
        tmp_path,
    ) -> None:  # type: ignore[no-untyped-def]
        from sqlalchemy import select

        from pullbox.core.library_file_ownership import build_file_identity_signature
        from pullbox.models.config import SystemConfig
        from pullbox.models.import_job import (
            ImportedFile,
            ImportedFileStatus,
            ImportedSeries,
            ImportJob,
        )

        job_id = await _seed_import_review_job(sec_db)
        source = tmp_path / "possible-cover.cbz"
        source.write_bytes(b"one-page source")
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 1)
            assert series is not None
            series.diagnostics = {"safety_blocked_files": 1}
            job = await session.get(ImportJob, job_id)
            assert job is not None
            job.source_path = str(tmp_path)
            trash_config = await session.scalar(
                select(SystemConfig).where(SystemConfig.key == "utility_trash_folder")
            )
            if trash_config is None:
                session.add(
                    SystemConfig(
                        key="utility_trash_folder",
                        value=str(tmp_path / "trash"),
                        value_type="string",
                    )
                )
            else:
                trash_config.value = str(tmp_path / "trash")
            imported_file = ImportedFile(
                import_job_id=job_id,
                import_series_id=series.id,
                file_path=str(source),
                file_name=source.name,
                file_size=source.stat().st_size,
                file_format="cbz",
                status=ImportedFileStatus.SAFETY_BLOCKED,
                include_in_import=True,
                source_signature=build_file_identity_signature(source),
                diagnostics={
                    "safety_block": {
                        "kind": "file_safety_blocked",
                        "code": "single_page_comic",
                        "category": "single_page_comic",
                        "reason": "The archive contains one image page.",
                        "details": [],
                        "overrideable": True,
                    }
                },
            )
            session.add(imported_file)
            await session.flush()
            file_id = imported_file.id
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=safety_blocked"
        )
        assert response.status_code == 200
        assert "One-page archive" in response.text
        assert 'data-testid="import-review-safety-bulk-skip-preview-single_page_comic"' in (
            response.text
        )
        assert 'data-testid="import-review-source-cleanup-preview"' not in response.text

        preview = await authenticated_client.get(
            f"/import/{job_id}/safety/categories/single_page_comic/skip-preview"
        )
        assert preview.status_code == 200
        assert "Skip these files from this import" in preview.text
        assert "SKIP FILES" not in preview.text
        assert "Source files will not be changed or deleted." in preview.text

        cleanup_preview = await authenticated_client.get(
            f"/import/{job_id}/files/{file_id}/safety/source-cleanup-preview"
        )
        assert cleanup_preview.status_code == 200
        assert 'data-testid="import-source-cleanup-modal"' in cleanup_preview.text
        assert "Move source to Trash" in cleanup_preview.text
        assert "This changes the source library" in cleanup_preview.text
        assert "Type MOVE TO TRASH" not in cleanup_preview.text

    async def test_import_review_keeps_approved_file_in_safety_view_while_rematching(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 1)
            assert series is not None
            series.files_matched = 0
            series.diagnostics = {"safety_blocked_files": 1, "rematch_pending": True}
            session.add(
                ImportedFile(
                    import_job_id=job_id,
                    import_series_id=series.id,
                    file_path="/tmp/review-1/oversized.cbz",
                    file_name="Oversized Omnibus.cbz",
                    file_size=4_248_712_282,
                    file_format="cbz",
                    status=ImportedFileStatus.SAFETY_APPROVED,
                    diagnostics={"safety_exception": {"allowed_once": True}},
                )
            )
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=safety_blocked"
        )

        assert response.status_code == 200
        assert "Preparing this file for matching" in response.text
        assert "Preparing match" in response.text
        assert 'data-testid="import-review-safety-rematch-spinner"' in response.text
        assert 'id="import-safety-rematch-poll"' in response.text
        assert f'hx-get="/import/{job_id}/review-rematch-status"' in response.text
        assert 'hx-trigger="every 2s [window.pullboxLiveUpdatesEnabled()]"' in response.text
        assert 'data-testid="import-review-allow-safety-file"' not in response.text
        assert 'data-testid="import-review-skip-safety-file"' not in response.text

        pending_response = await authenticated_client.get(f"/import/{job_id}/review-rematch-status")
        assert pending_response.status_code == 200
        assert 'id="import-safety-rematch-poll"' in pending_response.text
        assert 'hx-trigger="every 2s [window.pullboxLiveUpdatesEnabled()]"' in (
            pending_response.text
        )
        assert "HX-Trigger" not in pending_response.headers

        async with sec_db() as session:
            refreshed_series = await session.get(ImportedSeries, 1)
            assert refreshed_series is not None
            diagnostics = dict(refreshed_series.diagnostics or {})
            diagnostics.pop("rematch_pending", None)
            refreshed_series.diagnostics = diagnostics
            approved_file = await session.scalar(
                select(ImportedFile).where(
                    ImportedFile.import_job_id == job_id,
                    ImportedFile.status == ImportedFileStatus.SAFETY_APPROVED,
                )
            )
            assert approved_file is not None
            approved_file.status = ImportedFileStatus.MATCHED
            await session.commit()

        completed_response = await authenticated_client.get(
            f"/import/{job_id}/review-rematch-status"
        )
        assert completed_response.status_code == 200
        assert 'id="import-safety-rematch-poll"' in completed_response.text
        assert "hx-trigger=" not in completed_response.text
        assert completed_response.headers["HX-Trigger"] == "import:review-refresh"

    async def test_import_review_rematch_poll_escapes_job_id_in_html_attribute(
        self,
    ) -> None:
        from unittest.mock import AsyncMock, patch

        from pullbox.ui.import_routes import import_review_rematch_status

        session = AsyncMock()
        session.get.return_value = object()
        hostile_job_id = '1" autofocus onfocus="alert(1)'

        with patch(
            "pullbox.ui.import_routes.has_pending_import_review_rematch",
            new=AsyncMock(return_value=True),
        ):
            response = await import_review_rematch_status(  # type: ignore[arg-type]
                hostile_job_id,
                object(),  # type: ignore[arg-type]
                session,
            )

        body = response.body.decode("utf-8")
        assert hostile_job_id not in body
        assert "&quot; autofocus onfocus=&quot;alert(1)" in body

    async def test_import_review_returns_to_all_when_safety_tab_becomes_empty(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=safety_blocked"
        )

        assert response.status_code == 200
        assert 'name="review_status_filter" value="series"' in response.text
        assert 'data-testid="import-review-workspace-table"' in response.text
        assert "Preparing match" not in response.text

    async def test_import_review_reports_remaining_subitems_after_each_safety_skip(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.api.middleware import SESSION_COOKIE_NAME
        from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportedSeries
        from pullbox.services.auth_service import AuthService

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 1)
            assert series is not None
            files = list(
                (
                    await session.execute(
                        select(ImportedFile)
                        .where(ImportedFile.import_series_id == series.id)
                        .order_by(ImportedFile.id.asc())
                    )
                )
                .scalars()
                .all()
            )
            assert len(files) == 3
            for imp_file in files[:2]:
                imp_file.status = ImportedFileStatus.SAFETY_BLOCKED
                imp_file.include_in_import = False
                imp_file.error_message = "Archive requires safety review"
                imp_file.diagnostics = {
                    "safety_block": {
                        "kind": "file_safety_blocked",
                        "reason": "Archive requires safety review",
                        "overrideable": True,
                    }
                }
            series.files_matched = 1
            series.diagnostics = {"safety_blocked_files": 2}
            await session.commit()
            series_id = series.id
            blocked_file_ids = [imp_file.id for imp_file in files[:2]]

        response = await authenticated_client.get(f"/import/{job_id}/review-partial?status=series")
        assert response.status_code == 200
        assert f'id="import-review-series-row-series-{series_id}"' in response.text
        assert 'data-import-review-pending-subitems="2"' in response.text

        session_token = authenticated_client.cookies.get(SESSION_COOKIE_NAME)
        assert session_token
        csrf_header = {"x-csrf-token": AuthService.get_csrf_token_from_session(session_token) or ""}
        first_skip = await authenticated_client.post(
            f"/import/{job_id}/files/{blocked_file_ids[0]}/safety/skip?status=series",
            headers=csrf_header,
        )
        assert first_skip.status_code == 200
        assert f'id="import-review-series-row-series-{series_id}"' in first_skip.text
        assert 'data-import-review-pending-subitems="1"' in first_skip.text
        assert files[0].file_name not in first_skip.text
        assert files[1].file_name in first_skip.text

        final_skip = await authenticated_client.post(
            f"/import/{job_id}/files/{blocked_file_ids[1]}/safety/skip?status=series",
            headers=csrf_header,
        )
        assert final_skip.status_code == 200
        assert f'id="import-review-series-row-series-{series_id}"' in final_skip.text
        assert 'data-import-review-pending-subitems="0"' in final_skip.text

    async def test_import_review_allow_safety_file_post_refreshes_review(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from sqlalchemy import select

        from pullbox.api.middleware import SESSION_COOKIE_NAME
        from pullbox.models.import_job import (
            ImportedFile,
            ImportedFileStatus,
            ImportedSeries,
            ImportSeriesStatus,
        )
        from pullbox.services.auth_service import AuthService

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = (
                (
                    await session.execute(
                        select(ImportedSeries)
                        .where(ImportedSeries.import_job_id == job_id)
                        .order_by(ImportedSeries.id.asc())
                        .limit(1)
                    )
                )
                .scalars()
                .first()
            )
            assert series is not None
            series.status = ImportSeriesStatus.NO_MATCH
            series.files_matched = 0
            series.diagnostics = {"safety_blocked_files": 1}
            blocked_file = ImportedFile(
                import_job_id=job_id,
                import_series_id=series.id,
                file_path="/tmp/review-1/oversized.cbz",
                file_name="Oversized Omnibus.cbz",
                file_size=4_248_712_282,
                file_format="cbz",
                status=ImportedFileStatus.SAFETY_BLOCKED,
                error_message="Archive decompressed size exceeds limit",
                diagnostics={
                    "safety_block": {
                        "kind": "file_safety_blocked",
                        "reason": "Archive decompressed size exceeds limit",
                        "details": ["/tmp/review-1/oversized.cbz"],
                    }
                },
            )
            session.add(blocked_file)
            await session.flush()
            blocked_file_id = blocked_file.id
            await session.commit()

        session_token = authenticated_client.cookies.get(SESSION_COOKIE_NAME)
        assert session_token
        response = await authenticated_client.post(
            (f"/import/{job_id}/files/{blocked_file_id}/safety/allow-once?status=safety_blocked"),
            headers={"x-csrf-token": AuthService.get_csrf_token_from_session(session_token) or ""},
        )

        assert response.status_code == 200
        assert 'data-testid="import-collection-review"' in response.text
        async with sec_db() as session:
            refreshed_file = await session.get(ImportedFile, blocked_file_id)
            assert refreshed_file is not None
            assert refreshed_file.status == ImportedFileStatus.SAFETY_APPROVED
            assert refreshed_file.include_in_import is True
            assert refreshed_file.diagnostics["safety_exception"]["allowed_once"] is True

    async def test_import_review_duplicate_filter_shows_deliberate_file_selection(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)
        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=duplicate"
        )

        assert response.status_code == 200
        assert 'data-testid="import-review-duplicate-select"' in response.text
        assert 'aria-label="Import ready files for Review Series 9"' in response.text
        assert "toggleDuplicateSeriesFiles(9" in response.text
        assert "Select all ready" not in response.text
        assert "Deselect all" not in response.text

    async def test_import_review_non_actionable_duplicate_hides_file_selection_checkbox(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedFile, ImportedFileStatus, ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 9)
            assert series is not None
            series.files_matched = 0
            series.files_already_owned = 2
            series.files_no_match = 1
            series.diagnostics = {
                **(series.diagnostics or {}),
                "actionable_duplicate_merge": False,
                "fully_owned_series": True,
                "existing_issue_count": 1,
                "owned_issue_count": 1,
            }
            files = list(
                (
                    await session.execute(
                        select(ImportedFile).where(ImportedFile.import_series_id == series.id)
                    )
                )
                .scalars()
                .all()
            )
            files[0].status = ImportedFileStatus.ALREADY_OWNED
            files[0].include_in_import = False
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=duplicate"
        )

        assert response.status_code == 200
        assert 'aria-label="Import ready files for Review Series 9"' not in response.text
        assert 'aria-label="Import ready files for Review Series 10"' in response.text

    async def test_import_review_conflicted_rows_can_select_their_other_matched_files(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/review-partial?status=confirm")

        assert response.status_code == 200
        assert 'data-testid="import-review-keep-selected-copy"' in response.text
        assert "Choose which copy to import" in response.text
        assert 'data-import-review-selectable="7"' in response.text
        assert 'data-import-review-selectable="7"' in response.text
        assert 'aria-label="Select Review Series 7 for import"' in response.text

    async def test_import_review_terminal_status_rows_leave_the_active_lanes(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedSeries, ImportSeriesStatus

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 6)
            assert series is not None
            series.status = ImportSeriesStatus.SKIPPED
            series.selected_for_import = False
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/review-partial?status=info")

        assert response.status_code == 200
        assert "Review Series 6" not in response.text
        assert 'data-import-review-selectable="6"' not in response.text
        assert 'aria-label="Select Review Series 6 for import"' not in response.text

    async def test_import_review_matched_filter_excludes_conflicted_matched_rows(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/review-partial?status=matched")

        assert response.status_code == 200
        assert "Review Series 1" in response.text
        assert "Review Series 6" in response.text
        assert "Review Series 7" not in response.text
        assert "Review Series 8" not in response.text
        assert "Resolve file conflicts before selecting this series." not in response.text

    async def test_import_review_duplicate_owned_only_files_show_zero_importable_with_tooltip(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import ImportedSeries

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 9)
            assert series is not None
            series.files_total = 1
            series.files_matched = 0
            series.files_already_owned = 1
            series.files_duplicate = 0
            series.files_conflict = 0
            series.files_no_match = 0
            await session.commit()

        response = await authenticated_client.get(
            f"/import/{job_id}/review-partial?status=duplicate"
        )

        assert response.status_code == 200
        assert "1 already owned" in response.text
        assert 'aria-label="Import ready files for Review Series 9"' not in response.text
        assert "Only missing issues can be added" in response.text

    async def test_import_conflicts_partial_renders_conflict_diagnostics(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/conflicts-partial")

        assert response.status_code == 200
        assert 'data-testid="import-conflict-why-action"' in response.text
        assert "Auto-resolution details" in response.text
        assert "Selected file includes embedded ComicInfo.xml metadata." in response.text
        assert 'pill pill-success">ComicInfo' not in response.text
        assert "Choose one file to keep" in response.text
        assert "Review the auto-selected keep choice below." not in response.text
        assert "Preferred file:" not in response.text
        assert "Save file conflict choices" not in response.text
        assert "#?" not in response.text

    async def test_import_conflicts_partial_uses_connected_table_with_detail_rows(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/conflicts-partial")

        assert response.status_code == 200
        assert 'data-testid="import-conflicts-table-shell"' in response.text
        assert 'data-testid="import-conflicts-table"' in response.text
        assert 'class="downloads-table min-w-[980px] text-sm"' in response.text
        assert "Conflict review" not in response.text
        assert "Resolve same-issue file collisions" not in response.text
        assert 'class="downloads-history-toolbar"' not in response.text
        assert 'data-testid="import-conflict-detail-row"' in response.text
        for field in ("series", "conflict", "files", "signal", "status"):
            assert f'data-testid="import-conflicts-sort-{field}"' in response.text
        assert "<article" not in response.text
        assert "rounded-xl border border-pb-border bg-pb-card/60" not in response.text

    async def test_import_conflicts_partial_sorts_by_series_descending(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_unsorted_conflict_review_job(sec_db)

        response = await authenticated_client.get(
            f"/import/{job_id}/conflicts-partial?sort=-series"
        )

        assert response.status_code == 200
        assert 'name="conflicts_sort" value="-series"' in response.text
        zulu_index = response.text.index("Zulu Force")
        chicken_index = response.text.index("Chicken Devil")
        abattoir_index = response.text.index("Abattoir")
        assert zulu_index < chicken_index < abattoir_index

    async def test_import_conflicts_partial_surfaces_mixed_series_bucket(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_mixed_conflict_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/conflicts-partial")

        assert response.status_code == 200
        assert "Mixed series bucket" in response.text
        assert "Absolute Martian Manhunter" in response.text
        assert "Abattoir" in response.text
        assert "Chicken Devil" in response.text

    async def test_import_conflicts_partial_uses_filename_parse_for_mixed_bucket_warning(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_filename_consistent_conflict_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/conflicts-partial")

        assert response.status_code == 200
        assert "Mixed series bucket" not in response.text
        assert (
            "This group contains files that parsed to different series names." not in response.text
        )
        assert "Chicken Devil" in response.text
        assert "Chicken Devils" not in response.text

    async def test_import_conflicts_partial_renders_series_candidate_conflict_details(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        from pullbox.models.import_job import (
            ImportedFile,
            ImportedSeries,
            ImportSeriesStatus,
        )

        job_id = await _seed_import_review_job(sec_db)
        async with sec_db() as session:
            series = await session.get(ImportedSeries, 1)
            assert series is not None
            series.status = ImportSeriesStatus.NO_MATCH
            series.cv_id = None
            series.cv_title = None
            series.cv_year = None
            series.cv_publisher = None
            series.cv_issue_count = None
            series.cv_match_score = None
            series.cv_match_method = None
            series.diagnostics = {
                "kind": "series_conflict",
                "reason": "metadata_signal_conflict",
                "normalized_query": "chicken devil",
                "raw_year": 2022,
                "threshold": 0.7,
                "selected_signal": "comicinfo",
                "competing_signal": "filename",
                "signal_file_name": "Chicken Devil 004 (2022).cb7",
                "selected_candidate": {
                    "title": "Chicken Devils",
                    "year": 2022,
                    "score_pct": 97,
                    "match_method": "fuzzy_title",
                },
                "competing_candidate": {
                    "title": "Chicken Devil",
                    "year": 2021,
                    "score_pct": 90,
                },
                "top_candidates": [
                    {
                        "title": "Chicken Devils",
                        "year": 2022,
                        "publisher": "AfterShock Comics",
                        "issue_count": 4,
                        "score_pct": 97,
                        "rejection_reasons": ["Pluralized title outranked an exact-title near-tie"],
                    },
                    {
                        "title": "Chicken Devil",
                        "year": 2021,
                        "publisher": "AfterShock Comics",
                        "issue_count": 4,
                        "score_pct": 90,
                        "rejection_reasons": [
                            "Exact title candidate stayed within the ambiguity margin"
                        ],
                    },
                ],
            }
            file_row = (
                (
                    await session.execute(
                        select(ImportedFile)
                        .where(ImportedFile.import_series_id == series.id)
                        .order_by(ImportedFile.id.asc())
                    )
                )
                .scalars()
                .first()
            )
            assert file_row is not None
            file_row.has_comicinfo = True
            file_row.file_name = "Chicken Devil 004 (2022).cb7"
            file_row.file_path = "/Users/adam/Downloads/test/Chicken Devil 004 (2022).cb7"
            file_row.parsed_series = "Chicken Devils"
            file_row.parsed_year = 2023
            file_row.diagnostics = {
                "source_metadata": {
                    "has_comicinfo": True,
                    "comicinfo": {
                        "series": "Chicken Devils",
                        "number": "4",
                        "year": 2023,
                        "title": "The Chickens Made Me Do IT",
                        "web": (
                            "https://comicvine.gamespot.com/"
                            "chicken-devils-4-the-chickens-made-me-do-it/4000-996957/"
                        ),
                    },
                }
            }
            await session.commit()

        response = await authenticated_client.get(f"/import/{job_id}/conflicts-partial")

        assert response.status_code == 200
        assert "Series match conflict" in response.text
        assert "Review ComicVine match" in response.text
        assert "Conflicting candidates" in response.text
        assert "The file name and embedded ComicInfo.xml point to different series" in response.text
        assert (
            "Review this file manually to verify its provenance before assigning a series"
            in response.text
        )
        assert "Metadata mismatch" in response.text
        assert "Parsed From File Name" in response.text
        assert "Embedded ComicInfo.xml" in response.text
        assert "ComicInfo.xml" in response.text
        assert (
            'data-testid="import-conflict-metadata-grid" '
            'class="mt-3 grid gap-4 sm:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]"'
        ) in response.text
        assert re.search(
            (
                r"Parsed From File Name.*?"
                r"<dt class=\"text-pb-text-dim\">Series</dt>\s*"
                r"<dd class=\"text-pb-text\">\s*Chicken Devil\s*</dd>"
            ),
            response.text,
            re.S,
        )
        assert re.search(
            (
                r"Embedded ComicInfo\.xml.*?"
                r"<dt class=\"text-pb-text-dim\">Series</dt>\s*"
                r"<dd class=\"text-pb-text\">\s*Chicken Devils\s*</dd>"
            ),
            response.text,
            re.S,
        )
        assert (
            "https://comicvine.gamespot.com/chicken-devils-4-the-chickens-made-me-do-it/4000-996957/"
            in response.text
        )

    async def test_import_conflicts_partial_uses_60_40_auto_resolution_split(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_import_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/conflicts-partial")

        assert response.status_code == 200
        assert (
            'data-testid="import-conflict-auto-resolution-grid" '
            'class="mt-2 grid gap-4 sm:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]"'
        ) in response.text

    async def test_import_conflicts_partial_uses_shared_pagination_contract(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_large_conflict_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/conflicts-partial?page=2")

        assert response.status_code == 200
        assert 'name="conflicts_page" value="2"' in response.text
        assert (
            'id="page-footer-dock" data-testid="page-footer-dock" hx-swap-oob="innerHTML"'
        ) in response.text
        assert 'data-testid="import-conflicts-pagination"' in response.text
        assert 'data-testid="page-dock-pagination"' in response.text
        assert f"/import/{job_id}/conflicts-partial" in response.text
        assert "sort=series" in response.text
        assert "page=1" in response.text
        assert 'hx-push-url="false"' in response.text
        assert "per page" in response.text
        assert ">25<" in response.text
        assert response.text.count('data-testid="import-conflict-detail-row"') == 5
        table_shell_index = response.text.index('data-testid="import-conflicts-table-shell"')
        footer_index = response.text.index('data-testid="page-footer-dock"')
        assert table_shell_index < footer_index
        assert (
            'data-testid="import-conflicts-pagination"'
            not in response.text[table_shell_index:footer_index]
        )

    async def test_import_conflicts_partial_sorts_groups_by_series_name(
        self,
        authenticated_client,
        sec_db,
    ) -> None:  # type: ignore[no-untyped-def]
        job_id = await _seed_unsorted_conflict_review_job(sec_db)

        response = await authenticated_client.get(f"/import/{job_id}/conflicts-partial")

        assert response.status_code == 200
        abattoir_index = response.text.index("Abattoir")
        chicken_index = response.text.index("Chicken Devil")
        zulu_index = response.text.index("Zulu Force")
        assert abattoir_index < chicken_index < zulu_index
