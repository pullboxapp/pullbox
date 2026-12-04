"""Completed imports distinguish settled matches from actionable recovery."""

import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from pullbox.core.library_file_ownership import (
    ReferencedFileValidationError,
    build_file_identity_signature,
)
from pullbox.models.import_job import (
    ImportedFileStatus,
    ImportedSeries,
    ImportFileHandlingMode,
    ImportJobStatus,
    ImportSourceType,
)
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryRoot
from pullbox.models.series import Series
from pullbox.services.import_completed_cleanup import (
    CompletedImportCleanupAction,
    count_completed_import_cleanup_scope,
    list_completed_import_cleanup_files,
    summarize_completed_import_cleanup_scope,
)
from pullbox.services.import_recovery_source import refresh_recovery_source
from pullbox.services.import_reference_recovery import reference_candidates
from pullbox.services.import_referenced_sources import MYLAR_REFERENCE_ROOT_ID_SIGNATURE_KEY
from pullbox.services.import_service import register_library_file
from tests.unit.test_import_file_execution import (
    _make_service,
    _setup_full_scenario,
)
from tests.unit.test_import_reference_recovery import reference_case


@pytest.mark.parametrize("hydrated", [False, True])
@pytest.mark.parametrize("embedded", [False, True])
async def test_settled_provisional_reference_is_not_a_followup(
    db_session, tmp_path, hydrated, embedded
):
    job, file, library, issue, _metadata, _path = await reference_case(db_session, tmp_path)
    item = await db_session.get(ImportedSeries, file.import_series_id)
    item.raw_series_name = item.cv_title = file.parsed_series
    item.files_no_match = 1
    file.match_method = "import_reconcile_provisional_issue"
    file.diagnostics = {
        "source_metadata": {"comicinfo": {"series": file.parsed_series}} if embedded else {},
        "metadata_signals": {
            "series_name": "comicinfo" if embedded else "release_title",
            "issue_number": "release_title",
        },
    }
    linked_series = await db_session.get(Series, item.series_id)
    linked_series.title = item.cv_title
    if not hydrated:
        issue.comicvine_id = file.matched_issue_cv_id = None
    job.status = ImportJobStatus.COMPLETED
    job.progress_snapshot = {}
    await db_session.flush()
    action = CompletedImportCleanupAction.RECHECK_DEFERRED_FILES

    assert await reference_candidates(db_session, job.id) == {}
    assert await count_completed_import_cleanup_scope(db_session, job.id, action) == (0, 0)
    summary = await summarize_completed_import_cleanup_scope(db_session, job.id, action)
    assert summary.affected_count == summary.affected_file_count == 0
    assert summary.examples == ()
    page = await list_completed_import_cleanup_files(db_session, job.id, action)
    assert page.total == 0
    assert file.matched_issue_id == library.issue_id == issue.id
    assert file.match_method == "import_reconcile_provisional_issue"


@pytest.mark.parametrize("provisional_method", [False, True])
async def test_reference_followup_compares_source_with_selected_catalog_title(
    db_session, tmp_path, provisional_method
):
    job, file, _library, _issue, _metadata, _path = await reference_case(db_session, tmp_path)
    item = await db_session.get(ImportedSeries, file.import_series_id)
    item.cv_title = item.raw_series_name
    item.raw_series_name = file.parsed_series
    item.files_no_match = 0
    file.diagnostics = {}
    if provisional_method:
        file.match_method = "import_reconcile_provisional_issue"
    await db_session.flush()

    assert await count_completed_import_cleanup_scope(
        db_session, job.id, CompletedImportCleanupAction.RECHECK_DEFERRED_FILES
    ) == (1, 1)
    assert set(await reference_candidates(db_session, job.id)) == {str(file.id)}


async def test_provisional_reference_with_only_an_inherited_title_can_still_recover(
    db_session, tmp_path
):
    job, file, _library, _issue, _metadata, _path = await reference_case(db_session, tmp_path)
    item = await db_session.get(ImportedSeries, file.import_series_id)
    file.parsed_series = item.cv_title = item.raw_series_name
    item.files_no_match = 0
    file.match_method = "import_reconcile_provisional_issue"
    await db_session.flush()
    candidates = await reference_candidates(db_session, job.id)
    assert candidates[str(file.id)]["query"] == "Thunderbolts"


@pytest.mark.parametrize("source_type", list(ImportSourceType))
@pytest.mark.parametrize(
    "problem", [None, "wrong_issue", "missing_id", "changed_source", "unsafe_archive"]
)
async def test_approved_recovery_resolves_missing_issue_before_remount_check(
    db_session, monkeypatch, source_type, problem
):
    job, item, files, series, issues = await _setup_full_scenario(db_session, num_issues=1)
    file, issue = files[0], issues[0]
    path = Path(file.file_path)
    embedded_id = 999999 if problem == "wrong_issue" else issue.comicvine_id
    web = (
        ""
        if problem == "missing_id"
        else f"<Web>https://comicvine.gamespot.com/issue/4000-{embedded_id}/</Web>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "ComicInfo.xml",
            f"<ComicInfo><Series>Batman</Series><Number>1</Number>{web}</ComicInfo>",
        )
        archive.writestr("1.jpg", b"first page")
        archive.writestr("2.jpg", b"second page")
        if problem == "unsafe_archive":
            archive.writestr("../escaped.jpg", b"unsafe page")
    root = LibraryRoot(name="Source", path=str(path.parent), enabled=True)
    db_session.add(root)
    await db_session.flush()
    signature = build_file_identity_signature(path)
    if source_type is ImportSourceType.MYLAR3:
        signature[MYLAR_REFERENCE_ROOT_ID_SIGNATURE_KEY] = root.id
    file.source_signature = {**signature, "device": int(signature["device"]) + 1}
    if problem == "changed_source":
        file.source_signature = {**file.source_signature, "mtime_ns": 1}
    file.file_size = path.stat().st_size
    file.matched_issue_id = file.matched_issue_cv_id = file.comicvine_issue_id = None
    file.match_method = None
    file.diagnostics = {
        "safety_exception": {
            "allowed_once": True,
            "previous_block": {
                "code": "archive_decompressed_size_limit",
                "overrideable": True,
            },
        }
    }
    item.diagnostics = {}
    item.source_folder = str(path.parent)
    job.source_type = source_type
    job.file_handling_mode = ImportFileHandlingMode.IN_PLACE
    job.move_to_library = False
    job.effective_transfer_method = "leave_in_place"
    job.convert_to_preferred_format = False
    job.update_embedded_comicinfo_from_match = False
    monkeypatch.setattr(
        "pullbox.services.import_recovery_source.get_archive_size_limit_bytes",
        AsyncMock(return_value=1),
    )
    before = path.read_bytes(), path.stat().st_mtime_ns
    old_signature = dict(file.source_signature)
    await db_session.flush()
    register = AsyncMock(wraps=register_library_file)
    series_service = AsyncMock()
    series_service.add_from_comicvine.return_value = series
    service = _make_service(series_service=series_service)

    with patch("pullbox.services.import_service.register_library_file", register):
        await service.run_import(db_session, job.id)

    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    if problem is None:
        assert file.status is ImportedFileStatus.IMPORTED, file.error_message
        assert register.call_count == 1
        assert file.matched_issue_id == issue.id
        assert file.source_signature == signature
    else:
        assert file.status is not ImportedFileStatus.IMPORTED
        assert file.library_file_id is None
        assert file.source_signature == old_signature


@pytest.mark.parametrize(
    "problem", ["candidate_series", "saved_issue", "saved_cv_id", "series_cv_id", "recorded_cv_id"]
)
async def test_resolved_recovery_candidate_cannot_override_reviewed_identity(db_session, problem):
    job, item, files, _series, issues = await _setup_full_scenario(db_session, num_issues=1)
    file, issue = files[0], issues[0]
    foreign_series = Series(
        title="Unrelated series", sort_title="Unrelated series", comicvine_id=999999
    )
    db_session.add(foreign_series)
    await db_session.flush()
    foreign_issue = Issue(series_id=foreign_series.id, comicvine_id=999998, issue_number=1)
    db_session.add(foreign_issue)
    await db_session.flush()
    item.diagnostics = {"kind": "known_series_recovery"}
    file.source_signature = {
        **file.source_signature,
        "device": int(file.source_signature["device"]) + 1,
    }
    file.matched_issue_id = foreign_issue.id if problem == "saved_issue" else None
    file.matched_issue_cv_id = foreign_issue.comicvine_id if problem == "saved_cv_id" else None
    file.comicvine_issue_id = foreign_issue.comicvine_id if problem == "recorded_cv_id" else None
    file.diagnostics = {
        "safety_exception": {
            "allowed_once": True,
            "previous_block": {"code": "archive_decompressed_size_limit", "overrideable": True},
        }
    }
    if problem == "series_cv_id":
        item.cv_id = foreign_series.comicvine_id
    candidate = foreign_issue.id if problem == "candidate_series" else issue.id
    signature = dict(file.source_signature)
    saved_ids = file.matched_issue_id, file.matched_issue_cv_id
    path = Path(file.file_path)
    original = path.read_bytes(), path.stat().st_mtime_ns

    with pytest.raises(ReferencedFileValidationError):
        await refresh_recovery_source(db_session, job, item, file, resolved_issue_id=candidate)

    assert file.source_signature == signature
    assert (file.matched_issue_id, file.matched_issue_cv_id) == saved_ids
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original
