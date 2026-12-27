"""Tests for Task R-5.1 — Import execution with file placement.

Verifies that run_import() processes confirmed files via
register_library_file(), handles move vs leave-in-place, updates
file-level counters, and gracefully handles per-file errors.
"""

from __future__ import annotations

import os
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from tempfile import mkdtemp
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from pullbox.core.exceptions import ValidationError
from pullbox.core.library_file_ownership import (
    build_file_identity_signature,
    build_managed_placement_signature,
)
from pullbox.models.config import SystemConfig
from pullbox.models.import_job import (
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
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import (
    FileFormat,
    LibraryFile,
    LibraryFileStorageMode,
    LibraryRoot,
    MatchConfidence,
)
from pullbox.models.publisher import Publisher
from pullbox.models.series import Series
from pullbox.schemas.import_job import (
    ConfirmImportRequest,
    ConflictResolution,
    FileMatchOverride,
)
from pullbox.services.import_referenced_sources import MYLAR_REFERENCE_ROOT_ID_SIGNATURE_KEY
from pullbox.services.import_service import ImportService
from scripts.mylar3_import_fixture import create_minimal_cbz

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


# ── Helpers ──────────────────────────────────────────────────────────────


def _make_service(
    *,
    series_service: AsyncMock | None = None,
    metadata_service: AsyncMock | None = None,
    event_bus: AsyncMock | None = None,
) -> ImportService:
    return ImportService(
        series_service=series_service or AsyncMock(),
        metadata_service=metadata_service or AsyncMock(),
        event_bus=event_bus or AsyncMock(),
    )


async def test_nested_repair_import_and_rollback_preserve_wrapper(db_session, tmp_path):
    from pullbox.core.nested_comics import inspect_nested_comic
    from pullbox.services.import_rollback_execution import RollbackActionPlan
    from tests.unit.test_nested_comics import XML, wrapper

    job, _item, files, series, _issues = await _setup_full_scenario(db_session, num_issues=1)
    source = wrapper(tmp_path, outer=XML)
    original = source.read_bytes()
    file = files[0]
    file.file_path, file.file_name = str(source), source.name
    file.file_size = source.stat().st_size
    file.source_signature = build_file_identity_signature(source)
    file.diagnostics = {
        "source_metadata": {"nested_comic": inspect_nested_comic(source)},
        "nested_repair": {"approved": True, "source_signature": file.source_signature},
    }
    file.has_comicinfo = True
    job.source_path = str(tmp_path)
    job.file_handling_mode = ImportFileHandlingMode.MANAGED_COPY
    job.effective_transfer_method = "copy"
    job.update_embedded_comicinfo_from_match = True
    await db_session.commit()
    series_service = AsyncMock()
    series_service.add_from_comicvine.return_value = series
    service = _make_service(series_service=series_service)
    await service.run_import(db_session, job.id)
    await db_session.refresh(file)
    assert file.status == ImportedFileStatus.IMPORTED, file.error_message
    registered = await db_session.get(LibraryFile, file.library_file_id)
    destination = Path(registered.file_path)
    with zipfile.ZipFile(destination) as archive:
        assert archive.read("ComicInfo.xml") == XML
        assert archive.namelist() == ["001.jpg", "002.jpg", "ComicInfo.xml"]
    assert source.read_bytes() == original
    action = await db_session.scalar(
        select(ImportJobAction).where(
            ImportJobAction.import_job_id == job.id,
            ImportJobAction.action_type == "library_file_registered",
        )
    )
    assert action.payload["transfer_method"] == "copy"
    await service._rollback_action(
        db_session,
        RollbackActionPlan(
            action_id=action.id,
            sequence_no=action.sequence_no,
            action_type=action.action_type,
            payload=dict(action.payload),
        ),
    )
    assert not destination.exists()
    assert source.read_bytes() == original


@pytest.mark.parametrize("source_type", list(ImportSourceType))
@pytest.mark.parametrize("in_place", [True, False])
@pytest.mark.parametrize("manual", [True, False])
@pytest.mark.parametrize("approval", [None, "archive_decompressed_size_limit", "single_page_comic"])
async def test_recovery_rechecks_device_renumbering_without_changing_sources(
    db_session, monkeypatch, source_type, in_place, manual, approval
):
    job, item, files, series, _issues = await _setup_full_scenario(db_session, num_issues=1)
    file = files[0]
    path = Path(file.file_path)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "ComicInfo.xml",
            (
                "<ComicInfo><Series>Batman</Series><Number>1</Number>"
                "<Web>https://comicvine.gamespot.com/issue/4000-100001/</Web></ComicInfo>"
            ),
        )
        archive.writestr("1.jpg", b"image")
        if approval != "single_page_comic":
            archive.writestr("2.jpg", b"image")
    root = LibraryRoot(name="Source", path=str(path.parent), enabled=True)
    db_session.add(root)
    await db_session.flush()
    signature = build_file_identity_signature(path)
    if source_type is ImportSourceType.MYLAR3:
        signature[MYLAR_REFERENCE_ROOT_ID_SIGNATURE_KEY] = root.id
    file.source_signature = {**signature, "device": int(signature["device"]) + 1}
    file.file_size = path.stat().st_size
    file.comicvine_issue_id = 100001
    file.matched_issue_cv_id = 100001
    file.diagnostics = {"target_issue_summary": {"provider_id": "100001", "issue_number": 1.0}}
    if approval:
        file.diagnostics["safety_exception"] = {
            "allowed_once": True,
            "previous_block": {"code": approval, "overrideable": True},
        }
    if approval == "archive_decompressed_size_limit":
        monkeypatch.setattr(
            "pullbox.services.import_recovery_source.get_archive_size_limit_bytes",
            AsyncMock(return_value=1),
        )
    if manual:
        file.match_method = "orphan_recovery"
        item.user_selected_cv_id = item.cv_id
        (path.parent / "series.json").write_text('{"metadata":{"comicid":97508}}')
        (path.parent / "cvinfo").write_text("https://comicvine.gamespot.com/other/4050-53301/")
        file.diagnostics["source_metadata"] = {
            "identity_conflicts": [
                {"field": "comicvine_series_id", "series.json": 97508, "cvinfo": 53301}
            ]
        }
    item.diagnostics = {"kind": "known_series_recovery"}
    item.source_folder = str(path.parent)
    job.source_type = source_type
    job.file_handling_mode = (
        ImportFileHandlingMode.IN_PLACE if in_place else ImportFileHandlingMode.MANAGED_COPY
    )
    job.move_to_library = not in_place
    job.effective_transfer_method = "leave_in_place" if in_place else "copy"
    job.convert_to_preferred_format = False
    job.update_embedded_comicinfo_from_match = False
    before = path.read_bytes(), path.stat().st_mtime_ns
    await db_session.flush()
    register = _mock_register_library_file()
    series_service = AsyncMock()
    series_service.add_from_comicvine.return_value = series
    service = _make_service(series_service=series_service)

    with patch("pullbox.services.import_service.register_library_file", register):
        await service.run_import(db_session, job.id)

    assert register.call_count == 1
    assert file.source_signature == signature
    assert file.diagnostics["source_recheck"]["reason"] == "device_renumbered"
    assert file.status is ImportedFileStatus.IMPORTED
    if manual:
        assert file.diagnostics["source_metadata"]["reviewed_folder_identity"]["issue_id"] == 100001
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


@pytest.mark.parametrize("source_type", list(ImportSourceType))
@pytest.mark.parametrize(
    "problem",
    [
        "mtime",
        "inode",
        "size",
        "path",
        "wrong_issue",
        "wrong_series",
        "no_embedded_id",
        "unsafe_archive",
        "lost_root",
        "changed_during_inspection",
    ],
)
async def test_recovery_device_refresh_keeps_source_safety_guards(
    db_session, monkeypatch, source_type, problem
):
    from pullbox.core.library_file_ownership import ReferencedFileValidationError
    from pullbox.services import import_review_recheck
    from pullbox.services.import_recovery_source import refresh_recovery_source

    job, item, files, _series, _issues = await _setup_full_scenario(db_session, num_issues=1)
    file = files[0]
    path = Path(file.file_path)
    issue_id = 999999 if problem == "wrong_issue" else 100001
    web = (
        ""
        if problem == "no_embedded_id"
        else f"https://comicvine.gamespot.com/issue/4000-{issue_id}/"
    )
    if problem == "wrong_series":
        web += " https://comicvine.gamespot.com/series/4050-999999/"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "ComicInfo.xml",
            f"<ComicInfo><Series>Batman</Series><Number>1</Number><Web>{web}</Web></ComicInfo>",
        )
        archive.writestr("1.jpg", b"image")
        archive.writestr("2.jpg", b"image")
        if problem == "unsafe_archive":
            archive.writestr("../escaped.jpg", b"image")
    root = LibraryRoot(name="Source", path=str(path.parent), enabled=problem != "lost_root")
    db_session.add(root)
    await db_session.flush()
    signature = build_file_identity_signature(path)
    signature["device"] = int(signature["device"]) + 1
    if source_type is ImportSourceType.MYLAR3:
        signature[MYLAR_REFERENCE_ROOT_ID_SIGNATURE_KEY] = root.id
    for field, mutation in {"mtime": "mtime_ns", "size": "size", "inode": "inode"}.items():
        if problem == field:
            signature[mutation] = int(signature[mutation]) + 1
    if problem == "path":
        signature["resolved_path"] = str(path.parent / "different.cbz")
    file.source_signature = signature
    file.matched_issue_cv_id = 100001
    file.diagnostics = {"target_issue_summary": {"provider_id": "100001", "issue_number": 1.0}}
    item.diagnostics = {"kind": "known_series_recovery"}
    job.source_type = source_type
    job.file_handling_mode = ImportFileHandlingMode.IN_PLACE
    if problem == "lost_root" and source_type is ImportSourceType.FILESYSTEM:
        job.source_path = str(path.parent / "unavailable")
    before = dict(signature)
    if problem == "changed_during_inspection":
        inspect = import_review_recheck.run_safety_checks

        def replacing_inspection(path, **kwargs):
            result = inspect(path, **kwargs)
            path.write_bytes(b"replacement during inspection")
            return result

        monkeypatch.setattr(import_review_recheck, "run_safety_checks", replacing_inspection)
    await db_session.flush()

    with pytest.raises(ReferencedFileValidationError):
        await refresh_recovery_source(db_session, job, item, file)

    assert file.source_signature == before


def test_placeholder_issue_target_preserves_only_base_compatible_exact_text() -> None:
    from pullbox.services.import_file_execution import (
        _placeholder_issue_target_from_diagnostics,
    )

    imp_file = ImportedFile(
        issue_number_raw="4au",
        diagnostics={
            "kind": "provider_missing_issue_placeholder",
            "target_issue_number": 4.0,
            "target_issue_type": IssueType.ISSUE.value,
        },
    )

    compatible = _placeholder_issue_target_from_diagnostics(imp_file)
    assert compatible is not None
    assert compatible.issue_number_text == "4AU"

    imp_file.issue_number_raw = "5AU"
    incompatible = _placeholder_issue_target_from_diagnostics(imp_file)
    assert incompatible is not None
    assert incompatible.issue_number_text is None


async def _setup_full_scenario(
    session: AsyncSession,
    *,
    file_statuses: list[ImportedFileStatus] | None = None,
    series_status: ImportSeriesStatus = ImportSeriesStatus.CONFIRMED,
    job_status: ImportJobStatus = ImportJobStatus.IMPORTING,
    num_issues: int = 3,
    create_library_root: bool = True,
) -> tuple[ImportJob, ImportedSeries, list[ImportedFile], Series, list[Issue]]:
    """Create a full import scenario with series, issues, and import records.

    Returns (job, imp_series, imp_files, series, issues).
    """
    pub = Publisher(name="DC Comics", comicvine_id=10)
    session.add(pub)
    await session.flush()

    series = Series(
        title="Batman",
        sort_title="batman",
        year_start=2016,
        comicvine_id=97508,
        publisher_id=pub.id,
    )
    session.add(series)
    await session.flush()

    issues: list[Issue] = []
    for i in range(1, num_issues + 1):
        issue = Issue(
            series_id=series.id,
            issue_number=float(i),
            comicvine_id=100000 + i,
            title=f"Issue #{i}",
            status=IssueStatus.WANTED,
        )
        session.add(issue)
        issues.append(issue)
    await session.flush()

    if create_library_root:
        scenario_root = Path(mkdtemp(prefix="pullbox-import-execution-"))
        source_root = scenario_root / "source"
        target_root = scenario_root / "library"
        source_root.mkdir()
        target_root.mkdir()
        root = LibraryRoot(
            name="Comics",
            path=str(target_root),
            enabled=True,
            is_default_managed_destination=True,
        )
        session.add(root)
        await session.flush()
    else:
        scenario_root = Path(mkdtemp(prefix="pullbox-import-execution-"))
        source_root = scenario_root / "source"
        source_root.mkdir()

    job = ImportJob(
        source_path=str(source_root),
        source_type=ImportSourceType.FILESYSTEM,
        status=job_status,
        target_library_root_id=root.id if create_library_root else None,
    )
    session.add(job)
    await session.flush()

    imp_series = ImportedSeries(
        import_job_id=job.id,
        raw_series_name="Batman",
        raw_year=2016,
        status=series_status,
        cv_id=97508,
        cv_match_score=0.95,
        cv_match_method="exact_title_year",
        series_id=series.id,
        file_count=num_issues,
    )
    session.add(imp_series)
    await session.flush()

    if file_statuses is None:
        file_statuses = [ImportedFileStatus.CONFIRMED] * num_issues

    imp_files: list[ImportedFile] = []
    for i, status in enumerate(file_statuses):
        idx = i + 1
        source_file = source_root / f"Batman {idx:03d}.cbz"
        source_file.write_bytes(b"x" * (1024 * idx))
        imp_file = ImportedFile(
            import_job_id=job.id,
            import_series_id=imp_series.id,
            file_path=str(source_file),
            file_name=f"Batman {idx:03d}.cbz",
            file_size=1024 * idx,
            file_format="cbz",
            parsed_series="Batman",
            parsed_issue_number=float(idx),
            status=status,
            matched_issue_id=issues[i].id if i < len(issues) else None,
            match_confidence="high",
            match_method="issue_number",
            source_signature=build_file_identity_signature(source_file),
        )
        session.add(imp_file)
        imp_files.append(imp_file)
    await session.flush()

    return job, imp_series, imp_files, series, issues


def _mock_register_library_file() -> AsyncMock:
    """Create a mock for register_library_file that creates real LibraryFile rows."""
    mock = AsyncMock()

    async def _side_effect(
        session: object,
        source_path: object,
        issue: object,
        confidence: object,
        **kwargs: object,
    ) -> LibraryFile:
        from datetime import UTC, datetime

        from sqlalchemy import select as sa_sel
        from sqlalchemy.ext.asyncio import AsyncSession as AsyncSess

        from pullbox.models.library import FileFormat

        assert isinstance(session, AsyncSess)
        # Find the existing library root
        root_result = await session.execute(sa_sel(LibraryRoot).limit(1))
        root = root_result.scalars().first()
        explicit_root_id = kwargs.get("library_root_id")
        root_id = int(explicit_root_id) if explicit_root_id is not None else root.id if root else 1

        # Create a real LibraryFile so FK constraints are satisfied
        lf = LibraryFile(
            file_path=str(source_path),
            file_name=Path(str(source_path)).name,
            file_size=1024,
            file_format=FileFormat.CBZ,
            file_modified_at=datetime.now(tz=UTC),
            match_confidence=confidence,
            issue_id=issue.id,  # type: ignore[union-attr]
            library_root_id=root_id,
            storage_mode=kwargs.get("storage_mode", LibraryFileStorageMode.MANAGED),
            source_signature=dict(kwargs.get("expected_source_signature") or {}),
        )
        session.add(lf)
        await session.flush()  # type: ignore[attr-defined]
        return lf

    mock.side_effect = _side_effect
    return mock


# ── R-5.1: File Processing During Import ─────────────────────────────────


class TestConfirmedFilesCallRegister:
    """Confirmed files call register_library_file() for each file."""

    @pytest.mark.asyncio
    async def test_register_called_per_confirmed_file(self, db_session: AsyncSession) -> None:
        job, _imp_series, _imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=3
        )
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        assert mock_register.call_count == 3


class TestFileStatusUpdatedOnSuccess:
    """ImportedFile.status is set to IMPORTED and library_file_id is set."""

    @pytest.mark.asyncio
    async def test_file_imported_status_and_library_file_id(self, db_session: AsyncSession) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=1
        )
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        await db_session.refresh(imp_files[0])
        assert imp_files[0].status == ImportedFileStatus.IMPORTED
        assert imp_files[0].library_file_id is not None

    @pytest.mark.asyncio
    async def test_source_comicinfo_truth_is_propagated_to_library_file(
        self,
        db_session: AsyncSession,
    ) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        imp_files[0].has_comicinfo = True
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        await db_session.refresh(imp_files[0])
        assert imp_files[0].library_file_id is not None
        library_file = await db_session.get(LibraryFile, imp_files[0].library_file_id)
        assert library_file is not None
        assert library_file.has_comicinfo is True

    @pytest.mark.asyncio
    async def test_zero_issue_special_placeholder_creates_resolvable_issue(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        from datetime import UTC, datetime

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        pub = Publisher(name="King Features", comicvine_id=123)
        db_session.add(pub)
        await db_session.flush()
        series = Series(
            title="Flash Gordon: The 1995 Special",
            sort_title="flash gordon the 1995 special",
            year_start=None,
            comicvine_id=172262,
            publisher_id=pub.id,
            issue_count=0,
        )
        db_session.add(series)
        root = LibraryRoot(name="Comics", path=str(tmp_path / "library"), enabled=True)
        db_session.add(root)
        await db_session.flush()
        job = ImportJob(
            source_path="/tmp/comics",
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.IMPORTING,
        )
        db_session.add(job)
        await db_session.flush()
        imported = ImportedSeries(
            import_job_id=job.id,
            raw_series_name="Flash Gordon - The 1995 Special",
            status=ImportSeriesStatus.CONFIRMED,
            cv_id=172262,
            cv_title="Flash Gordon: The 1995 Special",
            cv_issue_count=0,
            series_id=series.id,
            file_count=1,
        )
        db_session.add(imported)
        await db_session.flush()
        source = tmp_path / "Flash Gordon - The 1995 Special.cbr"
        source.write_text("comic")
        imp_file = ImportedFile(
            import_job_id=job.id,
            import_series_id=imported.id,
            file_path=str(source),
            file_name=source.name,
            file_size=source.stat().st_size,
            file_format="cbr",
            parsed_series="Flash Gordon - The 1995",
            parsed_issue_number=None,
            parsed_year=2026,
            status=ImportedFileStatus.MATCHED,
            match_confidence="medium",
            match_method="provider_zero_issue_single_issue",
            diagnostics={
                "kind": "provider_zero_issue_placeholder",
                "target_issue_number": 1.0,
                "target_issue_type": IssueType.SPECIAL.value,
                "target_issue_title": "Flash Gordon: The 1995 Special",
            },
        )
        db_session.add(imp_file)
        await db_session.flush()

        captured_issue_ids: list[int] = []

        async def _register_file(
            session: AsyncSession,
            _source_path: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **_: object,
        ) -> LibraryFile:
            assert confidence == MatchConfidence.MEDIUM
            assert issue_arg.id is not None
            captured_issue_ids.append(issue_arg.id)
            library_file = LibraryFile(
                file_path=str(tmp_path / "library" / source.name),
                file_name=source.name,
                file_size=source.stat().st_size,
                file_format=FileFormat.CBR,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=root.id,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        files_imported, files_failed = await process_import_series_files(
            db_session,
            job,
            imported,
            load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
            load_trash_dir=AsyncMock(return_value=tmp_path / ".trash"),
            load_ingest_policy=AsyncMock(return_value=object()),
            load_permission_policy=AsyncMock(return_value=object()),
            raise_if_cancelled=AsyncMock(),
            prepare_file=AsyncMock(
                return_value=SimpleNamespace(
                    registration_source=str(source),
                    original_source=source,
                    converted=False,
                )
            ),
            build_comicinfo_payload=AsyncMock(return_value={}),
            apply_comicinfo=lambda *_args, **_kwargs: None,
            cleanup_prepared_file=lambda *_args, **_kwargs: None,
            record_action=AsyncMock(),
            log_event=AsyncMock(),
            register_file=_register_file,
            move_to_trash=AsyncMock(),
        )

        await db_session.refresh(series)
        await db_session.refresh(imp_file)
        created_issue = await db_session.get(Issue, captured_issue_ids[0])
        assert files_imported == 1
        assert files_failed == 0
        assert created_issue is not None
        assert created_issue.series_id == series.id
        assert created_issue.issue_number == 1.0
        assert created_issue.comicvine_id is None
        assert created_issue.issue_type == IssueType.SPECIAL
        assert created_issue.title == "Flash Gordon: The 1995 Special"
        assert series.issue_count == 1
        assert imp_file.status == ImportedFileStatus.IMPORTED
        assert imp_file.matched_issue_id == created_issue.id

    @pytest.mark.asyncio
    async def test_missing_provider_issue_placeholder_creates_provisional_issue(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        from datetime import UTC, datetime

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        pub = Publisher(name="Zenescope Entertainment", comicvine_id=321)
        db_session.add(pub)
        await db_session.flush()
        series = Series(
            title="King Dracula",
            sort_title="king dracula",
            year_start=2025,
            comicvine_id=169964,
            publisher_id=pub.id,
            issue_count=3,
        )
        db_session.add(series)
        root = LibraryRoot(name="Comics", path=str(tmp_path / "library"), enabled=True)
        db_session.add(root)
        await db_session.flush()
        job = ImportJob(
            source_path="/tmp/comics",
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.IMPORTING,
        )
        db_session.add(job)
        await db_session.flush()
        imported = ImportedSeries(
            import_job_id=job.id,
            raw_series_name="King Dracula",
            status=ImportSeriesStatus.CONFIRMED,
            cv_id=169964,
            cv_title="King Dracula",
            cv_issue_count=3,
            series_id=series.id,
            file_count=1,
        )
        db_session.add(imported)
        await db_session.flush()
        source = tmp_path / "King Dracula 04 (of 04) (2026).cbr"
        source.write_text("comic")
        imp_file = ImportedFile(
            import_job_id=job.id,
            import_series_id=imported.id,
            file_path=str(source),
            file_name=source.name,
            file_size=source.stat().st_size,
            file_format="cbr",
            parsed_series="King Dracula",
            parsed_issue_number=4.0,
            issue_number_raw="4au",
            parsed_year=2026,
            status=ImportedFileStatus.MATCHED,
            match_confidence="manual",
            match_method="import_reconcile_provisional_issue",
            diagnostics={
                "kind": "provider_missing_issue_placeholder",
                "target_issue_number": 4.0,
                "target_issue_type": IssueType.ISSUE.value,
                "target_issue_title": None,
            },
        )
        db_session.add(imp_file)
        await db_session.flush()

        captured_issue_ids: list[int] = []
        progress_events: list[tuple[str, int, int, str, bool, int]] = []
        original_commit = db_session.commit
        commit_count = 0

        async def _register_file(
            session: AsyncSession,
            _source_path: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **_: object,
        ) -> LibraryFile:
            assert confidence == MatchConfidence.MEDIUM
            assert issue_arg.id is not None
            captured_issue_ids.append(issue_arg.id)
            library_file = LibraryFile(
                file_path=str(tmp_path / "library" / source.name),
                file_name=source.name,
                file_size=source.stat().st_size,
                file_format=FileFormat.CBR,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=root.id,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        async def _tracked_commit(*args: object, **kwargs: object) -> None:
            nonlocal commit_count
            commit_count += 1
            await original_commit(*args, **kwargs)

        async def _report_file_progress(
            *,
            imp_file: ImportedFile,
            file_index: int,
            total_files: int,
            stage: str,
            current: int,
            total: int,
            unit: str,
            live_only: bool = False,
        ) -> None:
            _ = imp_file, file_index, total_files
            progress_events.append((stage, current, total, unit, live_only, commit_count))

        with patch.object(db_session, "commit", side_effect=_tracked_commit):
            files_imported, files_failed = await process_import_series_files(
                db_session,
                job,
                imported,
                load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
                load_trash_dir=AsyncMock(return_value=tmp_path / ".trash"),
                load_ingest_policy=AsyncMock(return_value=object()),
                load_permission_policy=AsyncMock(return_value=object()),
                raise_if_cancelled=AsyncMock(),
                prepare_file=AsyncMock(
                    return_value=SimpleNamespace(
                        registration_source=str(source),
                        original_source=source,
                        converted=False,
                    )
                ),
                build_comicinfo_payload=AsyncMock(return_value={}),
                apply_comicinfo=lambda *_args, **_kwargs: None,
                cleanup_prepared_file=lambda *_args, **_kwargs: None,
                record_action=AsyncMock(),
                log_event=AsyncMock(),
                register_file=_register_file,
                move_to_trash=AsyncMock(),
                report_file_progress=_report_file_progress,
            )

        await db_session.refresh(series)
        await db_session.refresh(imp_file)
        created_issue = await db_session.get(Issue, captured_issue_ids[0])
        assert files_imported == 1
        assert files_failed == 0
        assert created_issue is not None
        assert created_issue.series_id == series.id
        assert created_issue.issue_number == 4.0
        assert created_issue.issue_number_text == "4AU"
        assert created_issue.comicvine_id is None
        assert created_issue.issue_type == IssueType.ISSUE
        assert created_issue.metadata_source == "provisional_import"
        assert series.issue_count == 4
        assert imp_file.status == ImportedFileStatus.IMPORTED
        assert imp_file.matched_issue_id == created_issue.id
        precommit_progress_events = [event for event in progress_events if event[-1] == 0]
        assert precommit_progress_events
        assert all(event[4] is True for event in precommit_progress_events)
        assert progress_events[-1] == ("finalizing", 4, 4, "steps", False, 1)


class TestFileStatusSetToFailedOnError:
    """ImportedFile.status set to FAILED with error_message on exception."""

    @pytest.mark.asyncio
    async def test_file_failure_sets_status_and_error(self, db_session: AsyncSession) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=1
        )
        mock_register = AsyncMock(side_effect=FileNotFoundError("Source file missing"))
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        await db_session.refresh(imp_files[0])
        assert imp_files[0].status == ImportedFileStatus.FAILED
        assert "Source file missing" in (imp_files[0].error_message or "")

    @pytest.mark.asyncio
    async def test_referenced_source_change_records_retryable_diagnostics(
        self,
        db_session: AsyncSession,
    ) -> None:
        from pullbox.core.library_file_ownership import ReferencedFileValidationError

        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        job.file_handling_mode = ImportFileHandlingMode.IN_PLACE
        job.move_to_library = False
        job.effective_transfer_method = "leave_in_place"
        await db_session.flush()
        mock_register = AsyncMock(
            side_effect=ReferencedFileValidationError(
                "source_changed",
                "Referenced file changed after it was scanned.",
            )
        )
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        await db_session.refresh(imp_files[0])
        assert imp_files[0].status == ImportedFileStatus.FAILED
        assert imp_files[0].include_in_import is False
        assert imp_files[0].diagnostics["source_revalidation"] == {
            "kind": "source_revalidation",
            "category": "source_changed",
            "code": "source_changed",
            "reason": (
                "The source changed or became unavailable after scanning. Rescan before retrying."
            ),
            "sanitized_reason": (
                "The source changed or became unavailable after scanning. Rescan before retrying."
            ),
            "source": "source_revalidation",
            "retryable": True,
            "overrideable": False,
        }

    @pytest.mark.asyncio
    async def test_managed_copy_source_change_is_rejected_before_preparation(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        source = tmp_path / "incoming" / "Batman 001.cbz"
        source.parent.mkdir()
        source.write_bytes(b"scanned comic")
        imp_files[0].file_path = str(source)
        imp_files[0].file_name = source.name
        imp_files[0].file_size = source.stat().st_size
        imp_files[0].source_signature = build_file_identity_signature(source)
        job.source_path = str(source.parent)
        job.file_handling_mode = ImportFileHandlingMode.MANAGED_COPY
        job.effective_transfer_method = "copy"
        target_root = await db_session.scalar(select(LibraryRoot))
        assert target_root is not None
        target_library = tmp_path / "library"
        target_library.mkdir()
        target_root.path = str(target_library)
        job.target_library_root_id = target_root.id
        await db_session.flush()
        source.write_bytes(b"changed after scan")
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with (
            patch(
                "pullbox.services.import_service.register_library_file",
                mock_register,
            ),
            patch.object(svc, "_prepare_import_file", wraps=svc._prepare_import_file) as prepare,
        ):
            await svc.run_import(db_session, job.id)

        await db_session.refresh(imp_files[0])
        assert prepare.await_count == 0
        assert mock_register.await_count == 0
        assert imp_files[0].status == ImportedFileStatus.FAILED
        assert imp_files[0].include_in_import is False
        assert imp_files[0].diagnostics["source_revalidation"]["code"] == "source_changed"
        assert source.read_bytes() == b"changed after scan"

    @pytest.mark.asyncio
    async def test_completed_direct_move_resumes_without_missing_source_metadata_read(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        job, _imp_series, imp_files, series, issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        source = Path(imp_files[0].file_path)
        target_root = await db_session.get(LibraryRoot, job.target_library_root_id)
        assert target_root is not None
        destination = Path(target_root.path) / "Batman (2016)" / source.name
        destination.parent.mkdir()
        source.rename(destination)
        job.effective_transfer_method = "move"
        job.update_embedded_comicinfo_from_match = True
        action = ImportJobAction(
            import_job_id=job.id,
            sequence_no=1,
            phase="import",
            action_type="library_file_placement_started",
            status=ImportJobActionStatus.COMPLETED,
            payload={
                "imported_file_id": imp_files[0].id,
                "issue_id": issues[0].id,
                "destination_path": str(destination),
                "original_source_path": str(source),
                "artifact_source_path": str(source),
                "transfer_method": "move",
                "created_series_folder": True,
                "created_series_folder_path": str(destination.parent),
                "temp_paths": [],
                "placement_completed": True,
                "destination_signature": build_managed_placement_signature(destination),
            },
        )
        db_session.add(action)
        await db_session.commit()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch.object(
            svc,
            "_build_cached_comicinfo_payload_for_issue",
            wraps=svc._build_cached_comicinfo_payload_for_issue,
        ) as payload_builder:
            await svc.run_import(db_session, job.id)

        await db_session.refresh(imp_files[0])
        library_file = await db_session.get(LibraryFile, imp_files[0].library_file_id)
        assert imp_files[0].status == ImportedFileStatus.IMPORTED
        assert library_file is not None
        assert Path(library_file.file_path).resolve() == destination.resolve()
        assert library_file.source_signature == build_managed_placement_signature(destination)
        assert not source.exists()
        assert destination.exists()
        payload_builder.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_managed_destination_collision_is_excluded_for_review(
        self,
        db_session: AsyncSession,
    ) -> None:
        from pullbox.core.exceptions import ImportDestinationValidationError

        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        mock_register = AsyncMock(
            side_effect=ImportDestinationValidationError(
                "destination_collision",
                "Managed import target already exists and must be reviewed.",
            )
        )
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        await db_session.refresh(imp_files[0])
        assert imp_files[0].status == ImportedFileStatus.FAILED
        assert imp_files[0].include_in_import is False
        assert imp_files[0].diagnostics["destination_review"] == {
            "kind": "managed_destination_review",
            "code": "destination_collision",
            "reason": (
                "The planned managed-library destination is not a new, disjoint path. "
                "Review the existing artifact or choose another destination."
            ),
            "retryable": False,
            "overrideable": False,
        }

    @pytest.mark.asyncio
    async def test_resource_safety_failure_sets_safety_blocked_not_failed(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        from pullbox.services.import_file_execution import process_import_series_files

        job, imp_series, imp_files, _series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        source = tmp_path / "The Joker - Endgame.pdf"
        source.write_bytes(b"%PDF-1.7 placeholder")
        imp_files[0].file_path = str(source)
        imp_files[0].file_name = source.name
        imp_files[0].file_format = "pdf"
        await db_session.commit()

        async def _prepare_file(*_args: object, **_kwargs: object) -> object:
            raise RuntimeError(
                "Archive worker failed during convert: DecompressionBombError: "
                "Image size exceeds limit of 178956970 pixels"
            )

        files_imported, files_failed = await process_import_series_files(
            db_session,
            job,
            imp_series,
            load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
            load_trash_dir=AsyncMock(return_value=tmp_path / ".trash"),
            load_ingest_policy=AsyncMock(return_value=object()),
            load_permission_policy=AsyncMock(return_value=object()),
            raise_if_cancelled=AsyncMock(),
            prepare_file=_prepare_file,
            build_comicinfo_payload=AsyncMock(return_value={}),
            apply_comicinfo=lambda *_args, **_kwargs: None,
            cleanup_prepared_file=lambda *_args, **_kwargs: None,
            record_action=AsyncMock(),
            log_event=AsyncMock(),
            register_file=AsyncMock(),
            move_to_trash=AsyncMock(),
        )

        await db_session.refresh(imp_files[0])
        assert files_imported == 0
        assert files_failed == 0
        assert imp_files[0].status == ImportedFileStatus.SAFETY_BLOCKED
        assert imp_files[0].include_in_import is False
        assert imp_files[0].diagnostics["safety_block"]["kind"] == "pillow_decompression_bomb"
        assert "safe image processing limit" in (imp_files[0].error_message or "")

    @pytest.mark.asyncio
    async def test_post_placement_failure_restores_source_and_removes_library_artifact(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        from datetime import UTC, datetime

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files
        from pullbox.utilities.settings import move_file_to_utility_trash

        job, imp_series, imp_files, _series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        await db_session.commit()
        job = await db_session.get(ImportJob, job.id)
        assert job is not None
        imp_series = await db_session.get(ImportedSeries, imp_series.id)
        assert imp_series is not None
        imp_file = await db_session.get(ImportedFile, imp_files[0].id)
        assert imp_file is not None

        original_source = tmp_path / "imports" / "Henchgirl.expanded.Edition.pdf"
        registration_source = tmp_path / "work" / "Henchgirl (2020) TPB 01.cbz"
        destination_path = tmp_path / "library" / "Henchgirl (2020) TPB 01.cbz"
        trash_dir = tmp_path / ".trash"
        original_source.parent.mkdir(parents=True)
        registration_source.parent.mkdir(parents=True)
        destination_path.parent.mkdir(parents=True)
        original_source.write_text("original-pdf")
        registration_source.write_text("converted-cbz")

        async def _register_file(
            session: AsyncSession,
            source_path: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **_: object,
        ) -> LibraryFile:
            destination_path.write_text(source_path.read_text())
            library_file = LibraryFile(
                file_path=str(destination_path),
                file_name=destination_path.name,
                file_size=destination_path.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
                source_signature=build_managed_placement_signature(destination_path),
            )
            session.add(library_file)
            await session.flush()
            return library_file

        files_imported, files_failed = await process_import_series_files(
            db_session,
            job,
            imp_series,
            load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
            load_trash_dir=AsyncMock(return_value=trash_dir),
            load_ingest_policy=AsyncMock(return_value=object()),
            load_permission_policy=AsyncMock(return_value=object()),
            raise_if_cancelled=AsyncMock(),
            prepare_file=AsyncMock(
                return_value=SimpleNamespace(
                    registration_source=str(registration_source),
                    original_source=original_source,
                    converted=True,
                )
            ),
            build_comicinfo_payload=AsyncMock(return_value={}),
            apply_comicinfo=lambda *_args, **_kwargs: None,
            cleanup_prepared_file=lambda *_args, **_kwargs: None,
            record_action=AsyncMock(side_effect=RuntimeError("journal write failed")),
            log_event=AsyncMock(),
            register_file=_register_file,
            move_to_trash=move_file_to_utility_trash,
        )

        await db_session.refresh(imp_file)

        assert files_imported == 0
        assert files_failed == 1
        assert imp_file.status == ImportedFileStatus.FAILED
        assert "journal write failed" in (imp_file.error_message or "")
        assert original_source.exists()
        assert not destination_path.exists()
        assert not any(trash_dir.rglob("Henchgirl.expanded.Edition.pdf"))


class TestImportExecutionAutoflushDiscipline:
    """Heavy file placement work should begin before import rows become dirty."""

    @pytest.mark.asyncio
    async def test_register_file_starts_before_imported_file_becomes_dirty(
        self,
        db_session: AsyncSession,
    ) -> None:
        from datetime import UTC, datetime

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        job, imp_series, imp_files, _series, issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        imp_file = imp_files[0]
        issue = issues[0]
        imp_file.matched_issue_id = None
        await db_session.flush()
        observations: dict[str, object] = {}

        async def _register_file(
            session: AsyncSession,
            source_path: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **_: object,
        ) -> LibraryFile:
            observations["dirty_before_register"] = bool(
                session.is_modified(imp_file, include_collections=False)
                or imp_file in session.dirty
            )
            observations["matched_issue_id_before_register"] = imp_file.matched_issue_id
            library_file = LibraryFile(
                file_path=str(source_path),
                file_name=Path(source_path).name,
                file_size=1024,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        files_imported, files_failed = await process_import_series_files(
            db_session,
            job,
            imp_series,
            load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
            load_trash_dir=AsyncMock(return_value=Path("/tmp/pullbox-trash")),
            load_ingest_policy=AsyncMock(return_value=object()),
            load_permission_policy=AsyncMock(return_value=object()),
            raise_if_cancelled=AsyncMock(),
            prepare_file=AsyncMock(
                return_value=SimpleNamespace(
                    registration_source=imp_file.file_path,
                    original_source=Path(imp_file.file_path),
                    converted=False,
                )
            ),
            build_comicinfo_payload=AsyncMock(return_value={}),
            apply_comicinfo=lambda *_args, **_kwargs: None,
            cleanup_prepared_file=lambda *_args, **_kwargs: None,
            record_action=AsyncMock(),
            log_event=AsyncMock(),
            register_file=_register_file,
            move_to_trash=lambda *args, **kwargs: Path("/tmp/trash.cbz"),
        )

        assert files_imported == 1
        assert files_failed == 0
        assert observations["dirty_before_register"] is False
        assert observations["matched_issue_id_before_register"] is None
        assert imp_file.matched_issue_id == issue.id

    @pytest.mark.asyncio
    async def test_series_file_processing_keeps_comicinfo_payloads_source_specific(
        self,
        db_session: AsyncSession,
    ) -> None:
        from datetime import UTC, datetime

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        job, imp_series, imp_files, _series, issues = await _setup_full_scenario(
            db_session,
            num_issues=2,
        )
        job.update_embedded_comicinfo_from_match = True
        imp_files[1].matched_issue_id = issues[0].id
        await db_session.flush()

        ingest_policy = object()
        permission_policy = object()
        comicinfo_payloads = [
            {"Series": "Batman", "Number": "1", "PageCount": 24},
            {"Series": "Batman", "Number": "1", "PageCount": 36},
        ]
        seen_kwargs: list[dict[str, object]] = []

        async def _register_file(
            session: AsyncSession,
            source_path: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **kwargs: object,
        ) -> LibraryFile:
            seen_kwargs.append(
                {
                    "issue_id": issue_arg.id,
                    "ingest_policy": kwargs["ingest_policy"],
                    "permission_policy": kwargs["permission_policy"],
                    "loaded_issue": kwargs["loaded_issue"],
                    "comicinfo_payload": kwargs["comicinfo_payload"],
                    "update_embedded_comicinfo_from_match": kwargs[
                        "update_embedded_comicinfo_from_match"
                    ],
                }
            )
            library_file = LibraryFile(
                file_path=str(source_path),
                file_name=Path(source_path).name,
                file_size=1024,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        build_payload = AsyncMock(side_effect=comicinfo_payloads)
        load_ingest_policy = AsyncMock(return_value=ingest_policy)
        load_permission_policy = AsyncMock(return_value=permission_policy)

        files_imported, files_failed = await process_import_series_files(
            db_session,
            job,
            imp_series,
            load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
            load_trash_dir=AsyncMock(return_value=Path("/tmp/pullbox-trash")),
            load_ingest_policy=load_ingest_policy,
            load_permission_policy=load_permission_policy,
            raise_if_cancelled=AsyncMock(),
            prepare_file=AsyncMock(
                side_effect=[
                    SimpleNamespace(
                        registration_source=imp_files[0].file_path,
                        original_source=Path(imp_files[0].file_path),
                        converted=False,
                    ),
                    SimpleNamespace(
                        registration_source=imp_files[1].file_path,
                        original_source=Path(imp_files[1].file_path),
                        converted=False,
                    ),
                ]
            ),
            build_comicinfo_payload=build_payload,
            apply_comicinfo=lambda *_args, **_kwargs: None,
            cleanup_prepared_file=lambda *_args, **_kwargs: None,
            record_action=AsyncMock(),
            log_event=AsyncMock(),
            register_file=_register_file,
            move_to_trash=lambda *args, **kwargs: Path("/tmp/trash.cbz"),
        )

        assert files_imported == 2
        assert files_failed == 0
        assert load_ingest_policy.await_count == 1
        assert load_permission_policy.await_count == 1
        assert build_payload.await_count == 2
        assert [call.kwargs["source_path"] for call in build_payload.await_args_list] == [
            Path(imp_files[0].file_path),
            Path(imp_files[1].file_path),
        ]
        assert [call["issue_id"] for call in seen_kwargs] == [issues[0].id, issues[0].id]
        assert all(call["ingest_policy"] is ingest_policy for call in seen_kwargs)
        assert all(call["permission_policy"] is permission_policy for call in seen_kwargs)
        assert all(call["loaded_issue"] is issues[0] for call in seen_kwargs)
        assert [call["comicinfo_payload"] for call in seen_kwargs] == comicinfo_payloads
        assert all(call["update_embedded_comicinfo_from_match"] is True for call in seen_kwargs)

    @pytest.mark.asyncio
    async def test_source_preserving_series_file_processing_does_not_adopt_source_folder(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        from datetime import UTC, datetime

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        library_root_path = tmp_path / "comics"
        source_folder = library_root_path / "Old Mylar Folder"
        target_folder = library_root_path / "Batman (2016)"
        source_folder.mkdir(parents=True)
        source_path = source_folder / "Batman 001.cbz"
        source_path.write_text("comic", encoding="utf-8")
        (source_folder / "series.json").write_text("mylar", encoding="utf-8")

        root = LibraryRoot(name="Comics", path=str(library_root_path), enabled=True)
        series = Series(
            title="Batman",
            sort_title="batman",
            year_start=2016,
            comicvine_id=97508,
            path=str(target_folder),
        )
        db_session.add_all([root, series])
        await db_session.flush()
        issue = Issue(
            series_id=series.id,
            issue_number=1.0,
            comicvine_id=100001,
            title="Issue #1",
            status=IssueStatus.WANTED,
        )
        job = ImportJob(
            source_path=str(library_root_path),
            source_type=ImportSourceType.FILESYSTEM,
            status=ImportJobStatus.IMPORTING,
            target_library_root_id=root.id,
            move_to_library=True,
            transfer_method="move",
            effective_transfer_method="copy",
            source_preserved=True,
        )
        db_session.add_all([issue, job])
        await db_session.flush()
        imp_series = ImportedSeries(
            import_job_id=job.id,
            raw_series_name="Batman",
            status=ImportSeriesStatus.CONFIRMED,
            series_id=series.id,
            source_folder=str(source_folder),
            file_count=1,
            files_total=1,
        )
        db_session.add(imp_series)
        await db_session.flush()
        imp_file = ImportedFile(
            import_job_id=job.id,
            import_series_id=imp_series.id,
            file_path=str(source_path),
            file_name=source_path.name,
            file_size=source_path.stat().st_size,
            file_format="cbz",
            parsed_series="Batman",
            parsed_issue_number=1.0,
            status=ImportedFileStatus.CONFIRMED,
            matched_issue_id=issue.id,
            match_confidence="high",
            include_in_import=True,
        )
        db_session.add(imp_file)
        await db_session.flush()

        async def _prepare_file(
            _session: AsyncSession,
            _job: ImportJob,
            current_file: ImportedFile,
            **_kwargs: object,
        ) -> SimpleNamespace:
            return SimpleNamespace(
                registration_source=current_file.file_path,
                original_source=Path(current_file.file_path),
                converted=False,
            )

        async def _register_file(
            session: AsyncSession,
            source: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **_kwargs: object,
        ) -> LibraryFile:
            assert source == source_path
            assert _kwargs["transfer_method"] == "copy"
            library_file = LibraryFile(
                file_path=str(target_folder / "Batman 001.cbz"),
                file_name="Batman 001.cbz",
                file_size=source.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=root.id,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        record_action = AsyncMock()

        files_imported, files_failed = await process_import_series_files(
            db_session,
            job,
            imp_series,
            load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
            load_trash_dir=AsyncMock(return_value=tmp_path / "trash"),
            load_ingest_policy=AsyncMock(return_value=SimpleNamespace(rename_on_import=True)),
            load_permission_policy=AsyncMock(return_value=SimpleNamespace(enabled=False)),
            raise_if_cancelled=AsyncMock(),
            prepare_file=_prepare_file,
            build_comicinfo_payload=AsyncMock(),
            apply_comicinfo=lambda *_args, **_kwargs: None,
            cleanup_prepared_file=lambda *_args, **_kwargs: None,
            record_action=record_action,
            log_event=AsyncMock(),
            register_file=_register_file,
            move_to_trash=lambda *args, **kwargs: Path("/tmp/trash.cbz"),
        )

        assert files_imported == 1
        assert files_failed == 0
        assert source_folder.exists()
        assert (source_folder / "series.json").exists()
        assert imp_file.file_path == str(source_path)
        assert [call.kwargs["action_type"] for call in record_action.await_args_list] == [
            "library_file_registered"
        ]

    @pytest.mark.asyncio
    async def test_import_logs_conversion_comicinfo_and_final_destination_name(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        from datetime import UTC, datetime

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        job, imp_series, imp_files, _series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        source_path = tmp_path / "Batman 001.cbr"
        source_path.write_text("source-cbr")
        converted_path = tmp_path / "staged" / "Batman 001.cbz"
        converted_path.parent.mkdir()
        converted_path.write_text("converted-cbz")
        final_path = tmp_path / "library" / "Batman (2016) #001.cbz"
        imp_files[0].file_path = str(source_path)
        imp_files[0].file_name = source_path.name
        imp_files[0].file_format = "cbr"
        job.convert_to_preferred_format = True
        job.update_embedded_comicinfo_from_match = True
        await db_session.flush()

        async def _register_file(
            session: AsyncSession,
            source: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **kwargs: object,
        ) -> LibraryFile:
            assert source == converted_path
            assert kwargs["recovery_original_source_path"] == source_path
            assert kwargs["comicinfo_payload"] == {"Series": "Batman", "Number": "1"}
            library_file = LibraryFile(
                file_path=str(final_path),
                file_name=final_path.name,
                file_size=converted_path.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        log_event = AsyncMock()
        record_action = AsyncMock()

        def _unexpected_trash(*_args: object, **_kwargs: object) -> Path:
            raise AssertionError("Collection import must preserve the original source")

        files_imported, files_failed = await process_import_series_files(
            db_session,
            job,
            imp_series,
            load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
            load_trash_dir=AsyncMock(return_value=tmp_path / ".trash"),
            load_ingest_policy=AsyncMock(return_value=object()),
            load_permission_policy=AsyncMock(return_value=object()),
            raise_if_cancelled=AsyncMock(),
            prepare_file=AsyncMock(
                return_value=SimpleNamespace(
                    registration_source=converted_path,
                    original_source=source_path,
                    cleanup_paths=[converted_path.parent],
                    converted=True,
                )
            ),
            build_comicinfo_payload=AsyncMock(return_value={"Series": "Batman", "Number": "1"}),
            apply_comicinfo=lambda *_args, **_kwargs: None,
            cleanup_prepared_file=lambda *_args, **_kwargs: None,
            record_action=record_action,
            log_event=log_event,
            register_file=_register_file,
            move_to_trash=_unexpected_trash,
        )

        assert files_imported == 1
        assert files_failed == 0
        events = [call.args[3] for call in log_event.await_args_list]
        assert events[-3:] == [
            "import_file_converted_to_cbz",
            "import_file_comicinfo_updated",
            "import_file_placed",
        ]
        messages = [call.kwargs["message"] for call in log_event.await_args_list]
        assert messages[-3:] == [
            "Converted to CBZ: Batman 001.cbz",
            "ComicInfo.xml written: Batman (2016) #001.cbz",
            "File placed: Batman (2016) #001.cbz",
        ]
        placed_call = log_event.await_args_list[-1]
        assert placed_call.kwargs["source_path"] == str(source_path)
        assert placed_call.kwargs["destination_path"] == str(final_path)
        assert placed_call.kwargs["destination_file_name"] == final_path.name
        assert source_path.read_text() == "source-cbr"
        assert record_action.await_args.kwargs["payload"]["transfer_method"] == "copy"
        assert record_action.await_args.kwargs["payload"]["original_trash_path"] == ""

    @pytest.mark.asyncio
    async def test_import_builds_comicinfo_payload_from_prepared_archive_path(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        from datetime import UTC, datetime

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        job, imp_series, imp_files, _series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        prepared_path = tmp_path / "prepared.cbz"
        with zipfile.ZipFile(prepared_path, "w") as archive:
            archive.writestr("001.jpg", b"page one")
            archive.writestr("002.png", b"page two")
            archive.writestr("ComicInfo.xml", b"<ComicInfo />")
        final_path = tmp_path / "library" / "Batman (2016) #001.cbz"
        imp_files[0].file_path = str(prepared_path)
        imp_files[0].file_name = prepared_path.name
        job.update_embedded_comicinfo_from_match = True
        await db_session.flush()

        seen_payloads: list[dict[str, object]] = []

        async def _build_payload(
            session: AsyncSession,
            issue: Issue,
            *,
            source_path: Path | None = None,
        ) -> dict[str, object]:
            assert source_path == prepared_path
            return {"Series": "Batman", "PageCount": 2}

        async def _register_file(
            session: AsyncSession,
            source: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **kwargs: object,
        ) -> LibraryFile:
            assert source == prepared_path
            seen_payloads.append(dict(kwargs["comicinfo_payload"]))  # type: ignore[arg-type]
            library_file = LibraryFile(
                file_path=str(final_path),
                file_name=final_path.name,
                file_size=prepared_path.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        files_imported, files_failed = await process_import_series_files(
            db_session,
            job,
            imp_series,
            load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
            load_trash_dir=AsyncMock(return_value=tmp_path / ".trash"),
            load_ingest_policy=AsyncMock(return_value=object()),
            load_permission_policy=AsyncMock(return_value=object()),
            raise_if_cancelled=AsyncMock(),
            prepare_file=AsyncMock(
                return_value=SimpleNamespace(
                    registration_source=prepared_path,
                    original_source=prepared_path,
                    cleanup_paths=[],
                    converted=False,
                )
            ),
            build_comicinfo_payload=_build_payload,
            apply_comicinfo=lambda *_args, **_kwargs: None,
            cleanup_prepared_file=lambda *_args, **_kwargs: None,
            record_action=AsyncMock(),
            log_event=AsyncMock(),
            register_file=_register_file,
            move_to_trash=lambda *args, **kwargs: tmp_path / ".trash" / prepared_path.name,
        )

        assert files_imported == 1
        assert files_failed == 0
        assert seen_payloads == [{"Series": "Batman", "PageCount": 2}]
        await db_session.refresh(imp_files[0])
        assert imp_files[0].library_file_id is not None
        library_file = await db_session.get(LibraryFile, imp_files[0].library_file_id)
        assert library_file is not None
        assert library_file.has_comicinfo is True

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("paired_import_writer_setting")
    @pytest.mark.parametrize("has_comicvine_id", [True, False])
    async def test_import_marks_deferred_comicinfo_enrichment_after_file_placement(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        has_comicvine_id: bool,
    ) -> None:
        from datetime import UTC, datetime

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        job, imp_series, imp_files, _series, issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        prepared_path = tmp_path / "Batman 001.cbz"
        prepared_path.write_text("prepared")
        final_path = tmp_path / "library" / "Batman (2016) #001.cbz"
        job.update_embedded_comicinfo_from_match = True
        if not has_comicvine_id:
            issues[0].comicvine_id = None
        await db_session.flush()

        async def _build_payload(
            session: AsyncSession,
            issue: Issue,
            *,
            source_path: Path | None = None,
            defer_issue_enrichment: bool = False,
        ) -> dict[str, object]:
            assert issue.id == issues[0].id
            assert source_path == prepared_path
            assert defer_issue_enrichment is True
            return {"Series": "Batman", "Number": "1"}

        async def _register_file(
            session: AsyncSession,
            source: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **kwargs: object,
        ) -> LibraryFile:
            assert kwargs["comicinfo_payload"] is None
            assert kwargs["update_embedded_comicinfo_from_match"] is False
            library_file = LibraryFile(
                file_path=str(final_path),
                file_name=final_path.name,
                file_size=prepared_path.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        record_action = AsyncMock()
        log_event = AsyncMock()

        files_imported, files_failed = await process_import_series_files(
            db_session,
            job,
            imp_series,
            load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
            load_trash_dir=AsyncMock(return_value=tmp_path / ".trash"),
            load_ingest_policy=AsyncMock(return_value=object()),
            load_permission_policy=AsyncMock(return_value=object()),
            raise_if_cancelled=AsyncMock(),
            prepare_file=AsyncMock(
                return_value=SimpleNamespace(
                    registration_source=prepared_path,
                    original_source=prepared_path,
                    converted=False,
                )
            ),
            build_comicinfo_payload=_build_payload,
            apply_comicinfo=lambda *_args, **_kwargs: None,
            cleanup_prepared_file=lambda *_args, **_kwargs: None,
            record_action=record_action,
            log_event=log_event,
            register_file=_register_file,
            move_to_trash=lambda *args, **kwargs: tmp_path / ".trash" / prepared_path.name,
            defer_comicinfo_enrichment=True,
        )

        assert files_imported == 1
        assert files_failed == 0
        await db_session.refresh(imp_files[0])
        pending = imp_files[0].diagnostics["comicinfo_enrichment"]
        assert pending["status"] == "pending"
        assert pending["reason"] == "deferred_during_import"
        assert pending["issue_id"] == issues[0].id
        assert pending["issue_cv_id"] == issues[0].comicvine_id
        assert pending["library_file_id"] is not None
        assert pending["artifact_path"] == str(final_path)
        payload = record_action.await_args.kwargs["payload"]
        assert payload["embedded_comicinfo_enrichment_deferred"] is True
        events = [call.args[3] for call in log_event.await_args_list]
        assert "import_file_comicinfo_enrichment_deferred" in events

    @pytest.mark.asyncio
    async def test_series_file_processing_uses_bounded_parallel_file_workers(
        self,
        async_engine,
        tmp_path: Path,
    ) -> None:
        import asyncio
        from datetime import UTC, datetime

        from sqlalchemy import select as sa_select
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        session_factory = async_sessionmaker(async_engine, expire_on_commit=False)
        async with session_factory() as setup_session:
            job, imp_series, imp_files, _series, _issues = await _setup_full_scenario(
                setup_session,
                num_issues=2,
            )
            await setup_session.commit()
            job_id = job.id
            item_id = imp_series.id
            imported_file_ids = [imp_file.id for imp_file in imp_files]

        current_concurrency = 0
        max_concurrency = 0

        async def _prepare_file(
            session: AsyncSession,
            current_job: ImportJob,
            imp_file: ImportedFile,
            *,
            progress_callback=None,
        ) -> SimpleNamespace:
            _ = session, current_job, progress_callback
            nonlocal current_concurrency, max_concurrency
            current_concurrency += 1
            max_concurrency = max(max_concurrency, current_concurrency)
            try:
                await asyncio.sleep(0.05)
                source_path = tmp_path / imp_file.file_name
                source_path.write_text("prepared")
                return SimpleNamespace(
                    registration_source=source_path,
                    original_source=source_path,
                    converted=False,
                )
            finally:
                current_concurrency -= 1

        async def _register_file(
            session: AsyncSession,
            source: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **kwargs: object,
        ) -> LibraryFile:
            _ = kwargs
            final_path = tmp_path / "library" / source.name
            final_path.parent.mkdir(exist_ok=True)
            final_path.write_text("library")
            library_file = LibraryFile(
                file_path=str(final_path),
                file_name=final_path.name,
                file_size=final_path.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        adoption_mock = AsyncMock(return_value=True)
        async with session_factory() as session:
            job = await session.get(ImportJob, job_id)
            imp_series = await session.get(ImportedSeries, item_id)
            assert job is not None
            assert imp_series is not None
            with patch(
                "pullbox.services.import_file_execution.apply_import_series_folder_adoption",
                adoption_mock,
            ):
                files_imported, files_failed = await process_import_series_files(
                    session,
                    job,
                    imp_series,
                    load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
                    load_trash_dir=AsyncMock(return_value=tmp_path / ".trash"),
                    load_ingest_policy=AsyncMock(return_value=object()),
                    load_permission_policy=AsyncMock(return_value=object()),
                    raise_if_cancelled=AsyncMock(),
                    prepare_file=_prepare_file,
                    build_comicinfo_payload=AsyncMock(return_value={}),
                    apply_comicinfo=lambda *_args, **_kwargs: None,
                    cleanup_prepared_file=lambda *_args, **_kwargs: None,
                    record_action=AsyncMock(),
                    log_event=AsyncMock(),
                    register_file=_register_file,
                    move_to_trash=lambda *args, **kwargs: tmp_path / ".trash" / "source.cbz",
                    session_factory=session_factory,
                    file_worker_count=2,
                )
            await session.commit()

        assert files_imported == 2
        assert files_failed == 0
        assert max_concurrency == 2
        adoption_mock.assert_awaited_once()
        async with session_factory() as session:
            statuses = (
                (
                    await session.execute(
                        sa_select(ImportedFile.status)
                        .where(ImportedFile.id.in_(imported_file_ids))
                        .order_by(ImportedFile.id)
                    )
                )
                .scalars()
                .all()
            )
            imported_series = await session.get(ImportedSeries, item_id)
            assert statuses == [ImportedFileStatus.IMPORTED, ImportedFileStatus.IMPORTED]
            assert imported_series is not None
            assert imported_series.files_imported == 2
            assert imported_series.files_failed == 0

    @pytest.mark.asyncio
    async def test_parallel_processing_serializes_duplicate_targets_when_skipping_existing(
        self,
        async_engine,
        tmp_path: Path,
    ) -> None:
        import asyncio
        from datetime import UTC, datetime

        from sqlalchemy import func as sa_func
        from sqlalchemy import select as sa_select
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        session_factory = async_sessionmaker(async_engine, expire_on_commit=False)
        async with session_factory() as setup_session:
            job, imp_series, imp_files, _series, issues = await _setup_full_scenario(
                setup_session,
                num_issues=2,
            )
            imp_files[1].matched_issue_id = issues[0].id
            imp_files[1].matched_issue_cv_id = issues[0].comicvine_id
            imp_files[1].parsed_issue_number = issues[0].issue_number
            await setup_session.commit()
            job_id = job.id
            item_id = imp_series.id
            duplicate_issue_id = issues[0].id
            imported_file_ids = [imp_file.id for imp_file in imp_files]

        current_concurrency = 0
        max_concurrency = 0

        async def _prepare_file(
            session: AsyncSession,
            current_job: ImportJob,
            imp_file: ImportedFile,
            *,
            progress_callback=None,
        ) -> SimpleNamespace:
            _ = session, current_job, progress_callback
            nonlocal current_concurrency, max_concurrency
            current_concurrency += 1
            max_concurrency = max(max_concurrency, current_concurrency)
            try:
                await asyncio.sleep(0.05)
                source_path = tmp_path / imp_file.file_name
                source_path.write_text("prepared")
                return SimpleNamespace(
                    registration_source=source_path,
                    original_source=source_path,
                    converted=False,
                )
            finally:
                current_concurrency -= 1

        async def _register_file(
            session: AsyncSession,
            source: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **kwargs: object,
        ) -> LibraryFile:
            _ = kwargs
            final_path = tmp_path / "library" / source.name
            final_path.parent.mkdir(exist_ok=True)
            final_path.write_text("library")
            library_file = LibraryFile(
                file_path=str(final_path),
                file_name=final_path.name,
                file_size=final_path.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        async with session_factory() as session:
            job = await session.get(ImportJob, job_id)
            imp_series = await session.get(ImportedSeries, item_id)
            assert job is not None
            assert imp_series is not None
            files_imported, files_failed = await process_import_series_files(
                session,
                job,
                imp_series,
                load_media_settings=AsyncMock(return_value={"skip_existing_files": "true"}),
                load_trash_dir=AsyncMock(return_value=tmp_path / ".trash"),
                load_ingest_policy=AsyncMock(return_value=object()),
                load_permission_policy=AsyncMock(return_value=object()),
                raise_if_cancelled=AsyncMock(),
                prepare_file=_prepare_file,
                build_comicinfo_payload=AsyncMock(return_value={}),
                apply_comicinfo=lambda *_args, **_kwargs: None,
                cleanup_prepared_file=lambda *_args, **_kwargs: None,
                record_action=AsyncMock(),
                log_event=AsyncMock(),
                register_file=_register_file,
                move_to_trash=lambda *args, **kwargs: tmp_path / ".trash" / "source.cbz",
                session_factory=session_factory,
                file_worker_count=2,
            )
            await session.commit()

        assert files_imported == 1
        assert files_failed == 0
        assert max_concurrency == 1
        async with session_factory() as session:
            statuses = (
                (
                    await session.execute(
                        sa_select(ImportedFile.status)
                        .where(ImportedFile.id.in_(imported_file_ids))
                        .order_by(ImportedFile.id)
                    )
                )
                .scalars()
                .all()
            )
            library_file_count = await session.scalar(
                sa_select(sa_func.count())
                .select_from(LibraryFile)
                .where(LibraryFile.issue_id == duplicate_issue_id)
            )
            imported_series = await session.get(ImportedSeries, item_id)
            assert statuses == [ImportedFileStatus.IMPORTED, ImportedFileStatus.SKIPPED]
            assert library_file_count == 1
            assert imported_series is not None
            assert imported_series.files_imported == 1
            assert imported_series.files_failed == 0

    @pytest.mark.asyncio
    async def test_parallel_processing_serializes_duplicate_issue_targets_without_skip_existing(
        self,
        async_engine,
        tmp_path: Path,
    ) -> None:
        import asyncio
        from datetime import UTC, datetime

        from sqlalchemy import select as sa_select
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        session_factory = async_sessionmaker(async_engine, expire_on_commit=False)
        async with session_factory() as setup_session:
            job, imp_series, imp_files, _series, issues = await _setup_full_scenario(
                setup_session,
                num_issues=2,
            )
            imp_files[1].matched_issue_id = issues[0].id
            imp_files[1].matched_issue_cv_id = issues[0].comicvine_id
            imp_files[1].parsed_issue_number = issues[0].issue_number
            await setup_session.commit()
            job_id = job.id
            item_id = imp_series.id
            imported_file_ids = [imp_file.id for imp_file in imp_files]

        current_concurrency = 0
        max_concurrency = 0

        async def _prepare_file(
            session: AsyncSession,
            current_job: ImportJob,
            imp_file: ImportedFile,
            *,
            progress_callback=None,
        ) -> SimpleNamespace:
            _ = session, current_job, progress_callback
            nonlocal current_concurrency, max_concurrency
            current_concurrency += 1
            max_concurrency = max(max_concurrency, current_concurrency)
            try:
                await asyncio.sleep(0.05)
                source_path = tmp_path / imp_file.file_name
                source_path.write_text("prepared")
                return SimpleNamespace(
                    registration_source=source_path,
                    original_source=source_path,
                    converted=False,
                )
            finally:
                current_concurrency -= 1

        async def _register_file(
            session: AsyncSession,
            source: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **kwargs: object,
        ) -> LibraryFile:
            _ = kwargs
            final_path = tmp_path / "library" / source.name
            final_path.parent.mkdir(exist_ok=True)
            final_path.write_text("library")
            library_file = LibraryFile(
                file_path=str(final_path),
                file_name=final_path.name,
                file_size=final_path.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        async with session_factory() as session:
            job = await session.get(ImportJob, job_id)
            imp_series = await session.get(ImportedSeries, item_id)
            assert job is not None
            assert imp_series is not None
            files_imported, files_failed = await process_import_series_files(
                session,
                job,
                imp_series,
                load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
                load_trash_dir=AsyncMock(return_value=tmp_path / ".trash"),
                load_ingest_policy=AsyncMock(return_value=object()),
                load_permission_policy=AsyncMock(return_value=object()),
                raise_if_cancelled=AsyncMock(),
                prepare_file=_prepare_file,
                build_comicinfo_payload=AsyncMock(return_value={}),
                apply_comicinfo=lambda *_args, **_kwargs: None,
                cleanup_prepared_file=lambda *_args, **_kwargs: None,
                record_action=AsyncMock(),
                log_event=AsyncMock(),
                register_file=_register_file,
                move_to_trash=lambda *args, **kwargs: tmp_path / ".trash" / "source.cbz",
                session_factory=session_factory,
                file_worker_count=2,
            )
            await session.commit()

        assert files_imported == 2
        assert files_failed == 0
        assert max_concurrency == 1
        async with session_factory() as session:
            statuses = (
                (
                    await session.execute(
                        sa_select(ImportedFile.status)
                        .where(ImportedFile.id.in_(imported_file_ids))
                        .order_by(ImportedFile.id)
                    )
                )
                .scalars()
                .all()
            )
            imported_series = await session.get(ImportedSeries, item_id)
            assert statuses == [ImportedFileStatus.IMPORTED, ImportedFileStatus.IMPORTED]
            assert imported_series is not None
            assert imported_series.files_imported == 2
            assert imported_series.files_failed == 0

    @pytest.mark.asyncio
    async def test_series_file_processing_emits_comicinfo_metadata_heartbeat(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        import asyncio
        from datetime import UTC, datetime

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        job, imp_series, imp_files, _series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        prepared_path = tmp_path / "Batman 001.cbz"
        with zipfile.ZipFile(prepared_path, "w") as archive:
            archive.writestr("001.jpg", b"page one")
        imp_files[0].file_path = str(prepared_path)
        imp_files[0].file_name = prepared_path.name
        job.update_embedded_comicinfo_from_match = True
        await db_session.flush()

        progress_events: list[tuple[str, int, int, str, bool]] = []

        async def _build_payload(
            session: AsyncSession,
            issue: Issue,
            *,
            source_path: Path | None = None,
        ) -> dict[str, object]:
            _ = session, issue, source_path
            assert progress_events[-1] == (
                "comicinfo_metadata",
                0,
                1,
                "steps",
                True,
            )
            await asyncio.sleep(0.03)
            return {"Series": "Batman", "PageCount": 1}

        async def _register_file(
            session: AsyncSession,
            source: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **kwargs: object,
        ) -> LibraryFile:
            assert kwargs["comicinfo_payload"] == {"Series": "Batman", "PageCount": 1}
            library_file = LibraryFile(
                file_path=str(source),
                file_name=source.name,
                file_size=prepared_path.stat().st_size,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        async def _report_file_progress(
            *,
            imp_file: ImportedFile,
            file_index: int,
            total_files: int,
            stage: str,
            current: int,
            total: int,
            unit: str,
            live_only: bool = False,
        ) -> None:
            _ = imp_file, file_index, total_files
            progress_events.append((stage, current, total, unit, live_only))

        with patch(
            "pullbox.services.import_file_execution._COMICINFO_METADATA_PROGRESS_HEARTBEAT_SECONDS",
            0.01,
        ):
            files_imported, files_failed = await process_import_series_files(
                db_session,
                job,
                imp_series,
                load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
                load_trash_dir=AsyncMock(return_value=tmp_path / ".trash"),
                load_ingest_policy=AsyncMock(return_value=object()),
                load_permission_policy=AsyncMock(return_value=object()),
                raise_if_cancelled=AsyncMock(),
                prepare_file=AsyncMock(
                    return_value=SimpleNamespace(
                        registration_source=prepared_path,
                        original_source=prepared_path,
                        cleanup_paths=[],
                        converted=False,
                    )
                ),
                build_comicinfo_payload=_build_payload,
                apply_comicinfo=lambda *_args, **_kwargs: None,
                cleanup_prepared_file=lambda *_args, **_kwargs: None,
                record_action=AsyncMock(),
                log_event=AsyncMock(),
                register_file=_register_file,
                move_to_trash=lambda *args, **kwargs: tmp_path / ".trash" / prepared_path.name,
                report_file_progress=_report_file_progress,
            )

        assert files_imported == 1
        assert files_failed == 0
        metadata_events = [event for event in progress_events if event[0] == "comicinfo_metadata"]
        assert len(metadata_events) >= 2
        assert all(event[4] is True for event in metadata_events)
        assert metadata_events[0] == ("comicinfo_metadata", 0, 1, "steps", True)
        assert metadata_events[-1] == ("comicinfo_metadata", 1, 1, "steps", True)

    @pytest.mark.asyncio
    async def test_series_file_processing_emits_finalizing_stage_after_file_work(
        self,
        db_session: AsyncSession,
    ) -> None:
        from datetime import UTC, datetime

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        job, imp_series, imp_files, _series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        job.update_embedded_comicinfo_from_match = True
        await db_session.flush()

        progress_events: list[tuple[str, int, int, str, bool, int]] = []
        original_commit = db_session.commit
        commit_count = 0

        async def _register_file(
            session: AsyncSession,
            source_path: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **_kwargs: object,
        ) -> LibraryFile:
            library_file = LibraryFile(
                file_path=str(source_path),
                file_name=Path(source_path).name,
                file_size=1024,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        async def _tracked_commit(*args: object, **kwargs: object) -> None:
            nonlocal commit_count
            commit_count += 1
            await original_commit(*args, **kwargs)

        async def _report_file_progress(
            *,
            imp_file: ImportedFile,
            file_index: int,
            total_files: int,
            stage: str,
            current: int,
            total: int,
            unit: str,
            live_only: bool = False,
        ) -> None:
            _ = imp_file, file_index, total_files
            progress_events.append((stage, current, total, unit, live_only, commit_count))

        with patch.object(db_session, "commit", side_effect=_tracked_commit):
            files_imported, files_failed = await process_import_series_files(
                db_session,
                job,
                imp_series,
                load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
                load_trash_dir=AsyncMock(return_value=Path("/tmp/pullbox-trash")),
                load_ingest_policy=AsyncMock(return_value=object()),
                load_permission_policy=AsyncMock(return_value=object()),
                raise_if_cancelled=AsyncMock(),
                prepare_file=AsyncMock(
                    return_value=SimpleNamespace(
                        registration_source=imp_files[0].file_path,
                        original_source=Path(imp_files[0].file_path),
                        converted=False,
                    )
                ),
                build_comicinfo_payload=AsyncMock(return_value={"Series": "Batman", "Number": "1"}),
                apply_comicinfo=lambda *_args, **_kwargs: None,
                cleanup_prepared_file=lambda *_args, **_kwargs: None,
                record_action=AsyncMock(),
                log_event=AsyncMock(),
                register_file=_register_file,
                move_to_trash=lambda *args, **kwargs: Path("/tmp/trash.cbz"),
                report_file_progress=_report_file_progress,
            )

        assert files_imported == 1
        assert files_failed == 0
        finalizing_events = [event for event in progress_events if event[0] == "finalizing"]
        assert finalizing_events == [
            ("finalizing", 0, 4, "steps", True, 0),
            ("finalizing", 1, 4, "steps", True, 0),
            ("finalizing", 2, 4, "steps", True, 0),
            ("finalizing", 3, 4, "steps", True, 1),
            ("finalizing", 4, 4, "steps", False, 1),
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("failure_stage", ["workspace_cleanup", "terminal_progress"])
    async def test_post_commit_housekeeping_failure_keeps_imported_artifact(
        self,
        db_session: AsyncSession,
        failure_stage: str,
    ) -> None:
        from datetime import UTC, datetime

        from pullbox.models.library import FileFormat
        from pullbox.services.import_file_execution import process_import_series_files

        job, imp_series, imp_files, _series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )

        async def _register_file(
            session: AsyncSession,
            source_path: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **_kwargs: object,
        ) -> LibraryFile:
            library_file = LibraryFile(
                file_path=str(source_path),
                file_name=Path(source_path).name,
                file_size=1024,
                file_format=FileFormat.CBZ,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        def _cleanup_prepared_file(_prepared: object) -> None:
            if failure_stage == "workspace_cleanup":
                raise OSError("workspace cleanup failed")

        async def _report_file_progress(
            *,
            imp_file: ImportedFile,
            file_index: int,
            total_files: int,
            stage: str,
            current: int,
            total: int,
            unit: str,
            live_only: bool = False,
        ) -> None:
            _ = imp_file, file_index, total_files, total, unit
            if failure_stage == "terminal_progress" and stage == "finalizing" and not live_only:
                raise RuntimeError("terminal progress failed")

        with patch(
            "pullbox.services.import_file_execution._cleanup_failed_library_artifact"
        ) as failed_artifact_cleanup:
            files_imported, files_failed = await process_import_series_files(
                db_session,
                job,
                imp_series,
                load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
                load_trash_dir=AsyncMock(return_value=Path("/tmp/pullbox-trash")),
                load_ingest_policy=AsyncMock(return_value=object()),
                load_permission_policy=AsyncMock(return_value=object()),
                raise_if_cancelled=AsyncMock(),
                prepare_file=AsyncMock(
                    return_value=SimpleNamespace(
                        registration_source=imp_files[0].file_path,
                        original_source=Path(imp_files[0].file_path),
                        converted=False,
                    )
                ),
                build_comicinfo_payload=AsyncMock(return_value=None),
                apply_comicinfo=lambda *_args, **_kwargs: None,
                cleanup_prepared_file=_cleanup_prepared_file,
                record_action=AsyncMock(),
                log_event=AsyncMock(),
                register_file=_register_file,
                move_to_trash=lambda *args, **kwargs: Path("/tmp/trash.cbz"),
                report_file_progress=_report_file_progress,
            )

        await db_session.refresh(imp_files[0])
        assert files_imported == 1
        assert files_failed == 0
        assert imp_files[0].status == ImportedFileStatus.IMPORTED
        assert imp_files[0].library_file_id is not None
        failed_artifact_cleanup.assert_not_called()


def test_failed_referenced_registration_cleanup_never_unlinks_source(tmp_path: Path) -> None:
    from pullbox.services.import_file_execution import _cleanup_failed_library_artifact

    source_path = tmp_path / "library" / "Existing Series" / "Issue 001.cbz"
    source_path.parent.mkdir(parents=True)
    source_path.write_text("user-owned comic", encoding="utf-8")

    _cleanup_failed_library_artifact(
        destination_path=source_path,
        original_source=source_path,
        original_trash_path=None,
        transfer_method="leave_in_place",
        storage_mode="referenced",
        created_series_folder=False,
        created_series_folder_path=None,
        expected_destination_signature=None,
    )

    assert source_path.read_text(encoding="utf-8") == "user-owned comic"


def test_failed_managed_registration_cleanup_removes_unchanged_proven_destination(
    tmp_path: Path,
) -> None:
    from pullbox.services.import_file_execution import _cleanup_failed_library_artifact

    source_path = tmp_path / "incoming" / "Issue 001.cbz"
    source_path.parent.mkdir()
    source_path.write_bytes(b"source comic")
    destination_path = tmp_path / "library" / "Series" / "Issue 001.cbz"
    destination_path.parent.mkdir(parents=True)
    destination_path.write_bytes(b"import-created comic")
    signature = build_managed_placement_signature(destination_path)

    _cleanup_failed_library_artifact(
        destination_path=destination_path,
        original_source=source_path,
        original_trash_path=None,
        transfer_method="copy",
        storage_mode="managed",
        created_series_folder=True,
        created_series_folder_path=destination_path.parent,
        expected_destination_signature=signature,
    )

    assert source_path.read_bytes() == b"source comic"
    assert not destination_path.exists()
    assert not destination_path.parent.exists()


def test_failed_managed_registration_cleanup_removes_exact_owned_nested_directories(
    tmp_path: Path,
) -> None:
    from pullbox.services.import_file_execution import _cleanup_failed_library_artifact

    source_path = tmp_path / "incoming" / "Issue 001.cbz"
    source_path.parent.mkdir()
    source_path.write_bytes(b"source comic")
    publisher_folder = tmp_path / "library" / "Image"
    series_folder = publisher_folder / "Series"
    series_folder.mkdir(parents=True)
    destination_path = series_folder / "Issue 001.cbz"
    destination_path.write_bytes(b"import-created comic")

    _cleanup_failed_library_artifact(
        destination_path=destination_path,
        original_source=source_path,
        original_trash_path=None,
        transfer_method="copy",
        storage_mode="managed",
        created_series_folder=True,
        created_series_folder_path=series_folder,
        expected_destination_signature=build_managed_placement_signature(destination_path),
        created_directory_paths=(publisher_folder, series_folder),
        directory_ownership_boundary_path=tmp_path / "library",
    )

    assert not series_folder.exists()
    assert not publisher_folder.exists()


def test_failed_managed_registration_cleanup_preserves_unjournaled_empty_parent(
    tmp_path: Path,
) -> None:
    from pullbox.services.import_file_execution import _cleanup_failed_library_artifact

    source_path = tmp_path / "incoming" / "Issue 001.cbz"
    source_path.parent.mkdir()
    source_path.write_bytes(b"source comic")
    publisher_folder = tmp_path / "library" / "Image"
    publisher_folder.mkdir(parents=True)
    series_folder = publisher_folder / "Series"
    series_folder.mkdir()
    destination_path = series_folder / "Issue 001.cbz"
    destination_path.write_bytes(b"import-created comic")

    _cleanup_failed_library_artifact(
        destination_path=destination_path,
        original_source=source_path,
        original_trash_path=None,
        transfer_method="copy",
        storage_mode="managed",
        created_series_folder=True,
        created_series_folder_path=series_folder,
        expected_destination_signature=build_managed_placement_signature(destination_path),
        created_directory_paths=(series_folder,),
        directory_ownership_boundary_path=tmp_path / "library",
    )

    assert not series_folder.exists()
    assert publisher_folder.exists()


def test_failed_managed_registration_cleanup_preserves_changed_destination(
    tmp_path: Path,
) -> None:
    from pullbox.services.import_file_execution import _cleanup_failed_library_artifact

    source_path = tmp_path / "incoming" / "Issue 001.cbz"
    source_path.parent.mkdir()
    source_path.write_bytes(b"source comic")
    destination_path = tmp_path / "library" / "Series" / "Issue 001.cbz"
    destination_path.parent.mkdir(parents=True)
    destination_path.write_bytes(b"import-created comic")
    signature = build_managed_placement_signature(destination_path)
    destination_path.write_bytes(b"changed after placement")

    _cleanup_failed_library_artifact(
        destination_path=destination_path,
        original_source=source_path,
        original_trash_path=None,
        transfer_method="copy",
        storage_mode="managed",
        created_series_folder=True,
        created_series_folder_path=destination_path.parent,
        expected_destination_signature=signature,
    )

    assert source_path.read_bytes() == b"source comic"
    assert destination_path.read_bytes() == b"changed after placement"
    assert destination_path.parent.exists()


def test_failed_move_cleanup_preserves_reappeared_source_and_owned_destination(
    tmp_path: Path,
) -> None:
    from pullbox.services.import_file_execution import _cleanup_failed_library_artifact

    source_path = tmp_path / "incoming" / "Issue 001.cbz"
    source_path.parent.mkdir()
    source_path.write_bytes(b"reappeared source")
    destination_path = tmp_path / "library" / "Series" / "Issue 001.cbz"
    destination_path.parent.mkdir(parents=True)
    destination_path.write_bytes(b"import-created comic")
    signature = build_managed_placement_signature(destination_path)

    preserved = _cleanup_failed_library_artifact(
        destination_path=destination_path,
        original_source=source_path,
        original_trash_path=None,
        transfer_method="move",
        storage_mode="managed",
        created_series_folder=True,
        created_series_folder_path=destination_path.parent,
        expected_destination_signature=signature,
    )

    assert preserved is True
    assert source_path.read_bytes() == b"reappeared source"
    assert destination_path.read_bytes() == b"import-created comic"
    assert destination_path.parent.exists()


def test_failed_cleanup_digest_rejects_same_size_bytes_with_restored_mtime(
    tmp_path: Path,
) -> None:
    from pullbox.services.import_file_execution import _cleanup_failed_library_artifact

    source_path = tmp_path / "incoming" / "Issue 001.cbz"
    source_path.parent.mkdir()
    source_path.write_bytes(b"source comic")
    destination_path = tmp_path / "library" / "Series" / "Issue 001.cbz"
    destination_path.parent.mkdir(parents=True)
    destination_path.write_bytes(b"owned-content")
    signature = build_managed_placement_signature(destination_path)
    original_stat = destination_path.stat()
    destination_path.write_bytes(b"other-content")
    destination_path.chmod(original_stat.st_mode)
    destination_path.touch()
    os.utime(
        destination_path,
        ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
    )

    preserved = _cleanup_failed_library_artifact(
        destination_path=destination_path,
        original_source=source_path,
        original_trash_path=None,
        transfer_method="copy",
        storage_mode="managed",
        created_series_folder=True,
        created_series_folder_path=destination_path.parent,
        expected_destination_signature=signature,
    )

    assert preserved is True
    assert destination_path.read_bytes() == b"other-content"


class TestOneFileFailsOthersContinue:
    """One file fails but others in the series still get processed."""

    @pytest.mark.asyncio
    async def test_partial_file_failure(self, db_session: AsyncSession) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=3
        )
        # First call fails, second and third succeed
        ok_mock = _mock_register_library_file()
        call_count = 0

        async def _side_effect(*args: object, **kwargs: object) -> LibraryFile:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise OSError("Disk full")
            return await ok_mock(*args, **kwargs)

        mock_register = AsyncMock(side_effect=_side_effect)
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        await db_session.refresh(imp_files[0])
        await db_session.refresh(imp_files[1])
        await db_session.refresh(imp_files[2])
        assert imp_files[0].status == ImportedFileStatus.FAILED
        assert imp_files[1].status == ImportedFileStatus.IMPORTED
        assert imp_files[2].status == ImportedFileStatus.IMPORTED

    @pytest.mark.asyncio
    async def test_file_processing_reloads_future_files_and_issues_after_rollback(
        self,
        db_session: AsyncSession,
    ) -> None:
        from pullbox.services import import_file_execution as file_execution

        job, _imp_series, imp_files, series, issues = await _setup_full_scenario(
            db_session,
            num_issues=2,
        )
        for imp_file in imp_files:
            imp_file.matched_issue_id = None
        await db_session.flush()
        issue_ids = [issue.id for issue in issues]

        loaded_file_ids: list[int] = []
        loaded_issue_ids: list[int] = []
        original_load_file = file_execution._load_imported_file_for_processing
        original_load_issue = file_execution._load_issue_for_processing

        async def _tracked_load_file(session: AsyncSession, imported_file_id: int):
            loaded_file_ids.append(imported_file_id)
            return await original_load_file(session, imported_file_id)

        async def _tracked_load_issue(session: AsyncSession, issue_id: int):
            loaded_issue_ids.append(issue_id)
            return await original_load_issue(session, issue_id)

        ok_mock = _mock_register_library_file()
        register_call_count = 0

        async def _side_effect(*args: object, **kwargs: object) -> LibraryFile:
            nonlocal register_call_count
            register_call_count += 1
            if register_call_count == 1:
                raise OSError("Disk full")
            assert kwargs["loaded_issue"] is not None
            assert kwargs["loaded_issue"].id == issue_ids[1]
            return await ok_mock(*args, **kwargs)

        mock_register = AsyncMock(side_effect=_side_effect)
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with (
            patch.object(
                file_execution,
                "_load_imported_file_for_processing",
                side_effect=_tracked_load_file,
            ),
            patch.object(
                file_execution,
                "_load_issue_for_processing",
                side_effect=_tracked_load_issue,
            ),
            patch(
                "pullbox.services.import_service.register_library_file",
                mock_register,
            ),
        ):
            await svc.run_import(db_session, job.id)

        await db_session.refresh(imp_files[0])
        await db_session.refresh(imp_files[1])
        assert imp_files[0].status == ImportedFileStatus.FAILED
        assert imp_files[1].status == ImportedFileStatus.IMPORTED
        assert loaded_file_ids == [imp_files[0].id, imp_files[1].id]
        assert loaded_issue_ids == issue_ids


class TestSkippedFilesNotProcessed:
    """SKIPPED files are not passed to register_library_file()."""

    @pytest.mark.asyncio
    async def test_skipped_files_ignored(self, db_session: AsyncSession) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=3,
            file_statuses=[
                ImportedFileStatus.CONFIRMED,
                ImportedFileStatus.SKIPPED,
                ImportedFileStatus.CONFIRMED,
            ],
        )
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        # Only 2 calls (file 1 and 3), not 3
        assert mock_register.call_count == 2

        # SKIPPED file stays SKIPPED
        await db_session.refresh(imp_files[1])
        assert imp_files[1].status == ImportedFileStatus.SKIPPED


class TestNoMatchFilesNotProcessed:
    """NO_MATCH files are not passed to register_library_file()."""

    @pytest.mark.asyncio
    async def test_no_match_files_ignored(self, db_session: AsyncSession) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=2,
            file_statuses=[
                ImportedFileStatus.CONFIRMED,
                ImportedFileStatus.NO_MATCH,
            ],
        )
        # NO_MATCH file has no matched_issue_id
        imp_files[1].matched_issue_id = None
        await db_session.flush()

        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        assert mock_register.call_count == 1

        await db_session.refresh(imp_files[1])
        assert imp_files[1].status == ImportedFileStatus.NO_MATCH


class TestFileCountersUpdatedOnSeries:
    """File counters on ImportedSeries are updated after import."""

    @pytest.mark.asyncio
    async def test_series_file_counters(self, db_session: AsyncSession) -> None:
        job, imp_series, _imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=3
        )
        # Make first call fail
        ok_mock = _mock_register_library_file()
        call_count = 0

        async def _side_effect(*args: object, **kwargs: object) -> LibraryFile:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise OSError("Disk full")
            return await ok_mock(*args, **kwargs)

        mock_register = AsyncMock(side_effect=_side_effect)
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        await db_session.refresh(imp_series)
        assert imp_series.files_imported == 2
        assert imp_series.files_failed == 1


class TestJobFileCountersUpdated:
    """File counters on ImportJob are updated after import."""

    @pytest.mark.asyncio
    async def test_job_file_counters(self, db_session: AsyncSession) -> None:
        job, _imp_series, _imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=2
        )
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        await db_session.refresh(job)
        assert job.total_files_imported == 2
        assert job.total_files_failed == 0


class TestMoveToLibraryPassedThrough:
    """move_to_library flag is passed to register_library_file."""

    @pytest.mark.asyncio
    async def test_move_to_library_true(self, db_session: AsyncSession) -> None:
        job, _imp_series, _imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=1
        )
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        # Default is move_to_library=True
        call_kwargs = mock_register.call_args_list[0].kwargs
        assert call_kwargs.get("move_to_library") is True

    @pytest.mark.asyncio
    async def test_clean_library_adoption_replaces_reference_and_bypasses_skip_existing(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        job, _imp_series, imp_files, series, issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        source_file = Path(imp_files[0].file_path)
        source_root = LibraryRoot(
            name="Legacy Mylar",
            path=str(source_file.parent),
            enabled=True,
            allow_managed_writes=False,
        )
        db_session.add(source_root)
        await db_session.flush()
        series.path = str(source_file.parent)
        series.library_root_id = source_root.id
        series.preferred_library_root_id = source_root.id
        referenced_file = LibraryFile(
            file_path=str(source_file),
            file_name=source_file.name,
            file_size=source_file.stat().st_size,
            file_format=FileFormat.CBZ,
            file_modified_at=datetime.now(UTC),
            match_confidence=MatchConfidence.HIGH,
            issue_id=issues[0].id,
            library_root_id=source_root.id,
            storage_mode=LibraryFileStorageMode.REFERENCED,
            source_signature=build_file_identity_signature(source_file),
        )
        db_session.add_all(
            [
                referenced_file,
                SystemConfig(key="skip_existing_files", value="true", value_type="bool"),
            ]
        )
        await db_session.flush()
        source_job = ImportJob(
            source_path=str(source_file.parent),
            source_type=ImportSourceType.MYLAR3,
            status=ImportJobStatus.COMPLETED,
            file_handling_mode=ImportFileHandlingMode.IN_PLACE,
        )
        db_session.add(source_job)
        await db_session.flush()
        source_imported_series = ImportedSeries(
            import_job_id=source_job.id,
            raw_series_name=series.title,
            raw_year=series.year_start,
            status=ImportSeriesStatus.IMPORTED,
            series_id=series.id,
            file_count=1,
        )
        db_session.add(source_imported_series)
        await db_session.flush()
        source_imported_file = ImportedFile(
            import_job_id=source_job.id,
            import_series_id=source_imported_series.id,
            file_path=str(source_file),
            file_name=source_file.name,
            file_size=source_file.stat().st_size,
            file_format="cbz",
            parsed_series=series.title,
            parsed_issue_number=issues[0].issue_number,
            status=ImportedFileStatus.IMPORTED,
            matched_issue_id=issues[0].id,
            match_confidence="high",
            match_method="mylar_reference",
            source_signature=dict(referenced_file.source_signature),
            library_file_id=referenced_file.id,
        )
        db_session.add(source_imported_file)
        await db_session.flush()
        imp_files[0].diagnostics = {
            "library_adoption": {
                "schema_version": 1,
                "source_import_job_id": source_job.id,
                "source_imported_file_id": source_imported_file.id,
                "source_library_file_id": referenced_file.id,
                "source_path": referenced_file.file_path,
                "source_library_root_id": source_root.id,
                "source_signature": dict(referenced_file.source_signature),
                "source_storage_mode": "referenced",
                "source_preserved": True,
            }
        }
        job.file_handling_mode = ImportFileHandlingMode.MANAGED_COPY
        job.effective_transfer_method = "copy"
        job.source_preserved = True
        job.progress_snapshot = {
            "clean_library_adoption": True,
            "source_import_job_id": source_job.id,
        }
        await db_session.flush()

        target_root = await db_session.get(LibraryRoot, job.target_library_root_id)
        assert target_root is not None
        target_path = Path(target_root.path) / "Action Comics 1002.cbz"
        mock_register = AsyncMock()

        async def _adopt_reference(
            _session: AsyncSession,
            _source_path: Path,
            _issue: Issue,
            _confidence: MatchConfidence,
            **_kwargs: object,
        ) -> LibraryFile:
            target_path.write_bytes(source_file.read_bytes())
            signature = build_managed_placement_signature(target_path)
            referenced_file.source_signature = signature
            referenced_file.file_hash = str(signature["content_digest"])
            referenced_file.file_path = str(target_path)
            referenced_file.file_name = target_path.name
            referenced_file.library_root_id = target_root.id
            referenced_file.storage_mode = LibraryFileStorageMode.MANAGED
            return referenced_file

        mock_register.side_effect = _adopt_reference
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        assert mock_register.call_count == 1
        call_kwargs = mock_register.call_args.kwargs
        assert call_kwargs["replace_existing_library_file"] is True
        assert call_kwargs["replacement_trash_dir"] is None
        assert call_kwargs["preserve_replaced_artifact"] is True
        assert source_file.exists()
        assert series.path == str(target_path.parent)
        assert series.library_root_id == target_root.id
        assert series.preferred_library_root_id == target_root.id
        await db_session.refresh(imp_files[0])
        assert imp_files[0].status is ImportedFileStatus.IMPORTED
        action = await db_session.scalar(
            select(ImportJobAction).where(
                ImportJobAction.import_job_id == job.id,
                ImportJobAction.action_type == "library_file_registered",
            )
        )
        assert action is not None
        adoption_snapshot = dict(action.payload or {}).get("adopted_reference")
        assert isinstance(adoption_snapshot, dict)
        assert adoption_snapshot["source_imported_file_id"] == source_imported_file.id
        assert adoption_snapshot["source_library_file_id"] == referenced_file.id
        assert adoption_snapshot["file_path"] == str(source_file)
        assert adoption_snapshot["previous_series_path"] == str(source_file.parent)
        assert adoption_snapshot["previous_series_library_root_id"] == source_root.id
        assert adoption_snapshot["installed_series_path"] == str(target_path.parent)
        assert adoption_snapshot["installed_series_library_root_id"] == target_root.id

    @pytest.mark.asyncio
    async def test_mylar_managed_copy_uses_series_source_folder_as_strict_boundary(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        job, imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        source_folder = tmp_path / "existing-mylar-library" / "Batman (2016)"
        source_folder.mkdir(parents=True)
        comic = source_folder / "Batman 001.cbz"
        comic.write_bytes(b"source comic")
        database = tmp_path / "mylar.db"
        database.write_bytes(b"sqlite database placeholder")
        imp_series.source_folder = str(source_folder)
        imp_files[0].file_path = str(comic)
        imp_files[0].file_name = comic.name
        imp_files[0].file_size = comic.stat().st_size
        imp_files[0].source_signature = build_file_identity_signature(comic)
        job.source_type = ImportSourceType.MYLAR3
        job.source_path = str(database)
        job.file_handling_mode = ImportFileHandlingMode.MANAGED_COPY
        job.effective_transfer_method = "copy"
        target_root = await db_session.scalar(select(LibraryRoot))
        assert target_root is not None
        target_library = tmp_path / "library"
        target_library.mkdir()
        target_root.path = str(target_library)
        job.target_library_root_id = target_root.id
        await db_session.flush()
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        call_kwargs = mock_register.call_args_list[0].kwargs
        assert call_kwargs["source_scan_root"] == source_folder
        assert call_kwargs["source_scan_root"] != database
        assert call_kwargs["strict_import_target"] is True
        assert comic.read_bytes() == b"source comic"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("series_folder_available", [False, True])
    async def test_mylar_managed_copy_uses_issue_parent_when_comic_location_is_missing(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        series_folder_available: bool,
    ) -> None:
        job, imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        issue_parent = tmp_path / "existing-mylar-library" / "Shared"
        issue_parent.mkdir(parents=True)
        comic = issue_parent / "Batman Special 001.cbz"
        comic.write_bytes(b"source comic")
        series_folder = tmp_path / "existing-mylar-library" / "Batman"
        if series_folder_available:
            series_folder.mkdir()
        database = tmp_path / "mylar.db"
        database.write_bytes(b"sqlite database placeholder")
        imp_series.source_folder = str(series_folder) if series_folder_available else ""
        imp_files[0].file_path = str(comic)
        imp_files[0].file_name = comic.name
        imp_files[0].file_size = comic.stat().st_size
        imp_files[0].source_signature = build_file_identity_signature(comic)
        job.source_type = ImportSourceType.MYLAR3
        job.source_path = str(database)
        job.file_handling_mode = ImportFileHandlingMode.MANAGED_COPY
        job.effective_transfer_method = "copy"
        target_root = await db_session.scalar(select(LibraryRoot))
        assert target_root is not None
        target_library = tmp_path / "library"
        target_library.mkdir()
        target_root.path = str(target_library)
        job.target_library_root_id = target_root.id
        await db_session.flush()
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        call_kwargs = mock_register.call_args_list[0].kwargs
        assert call_kwargs["source_scan_root"] == issue_parent
        assert call_kwargs["strict_import_target"] is True
        assert comic.read_bytes() == b"source comic"

    @pytest.mark.asyncio
    async def test_in_place_execution_passes_typed_referenced_contract(
        self,
        db_session: AsyncSession,
    ) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
        )
        signature = {
            "schema_version": 1,
            "resolved_path": imp_files[0].file_path,
            "size": 1024,
            "mtime_ns": 123,
            "device": 1,
            "inode": 2,
        }
        imp_files[0].source_signature = signature
        preferred_root = await db_session.scalar(select(LibraryRoot))
        assert preferred_root is not None
        job.file_handling_mode = ImportFileHandlingMode.IN_PLACE
        job.target_library_root_id = preferred_root.id
        job.move_to_library = False
        job.effective_transfer_method = "leave_in_place"
        job.convert_to_preferred_format = False
        job.update_embedded_comicinfo_from_match = False
        await db_session.flush()
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        call_kwargs = mock_register.call_args_list[0].kwargs
        assert call_kwargs["move_to_library"] is False
        assert call_kwargs["storage_mode"] == LibraryFileStorageMode.REFERENCED
        assert call_kwargs["expected_source_signature"] == signature
        assert call_kwargs["transfer_method"] == "leave_in_place"
        assert call_kwargs["library_root_id"] is None
        assert call_kwargs["normalize_to_cbz"] is False
        assert call_kwargs["update_embedded_comicinfo_from_match"] is False

    @pytest.mark.asyncio
    async def test_mylar_in_place_execution_uses_each_files_scan_selected_root(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
    ) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
            create_library_root=False,
        )
        preferred_path = tmp_path / "preferred"
        archive_path = tmp_path / "archive"
        preferred_path.mkdir()
        comic = archive_path / "Batman" / "Batman 001.cbz"
        create_minimal_cbz(comic)
        before = comic.read_bytes(), comic.stat().st_mtime_ns, comic.stat().st_mode
        preferred_root = LibraryRoot(name="Preferred", path=str(preferred_path), enabled=True)
        archive_root = LibraryRoot(name="Archive", path=str(archive_path), enabled=True)
        db_session.add_all([preferred_root, archive_root])
        await db_session.flush()

        signature = build_file_identity_signature(comic)
        signature[MYLAR_REFERENCE_ROOT_ID_SIGNATURE_KEY] = archive_root.id
        imp_files[0].file_path = str(comic)
        imp_files[0].file_name = comic.name
        imp_files[0].file_size = comic.stat().st_size
        imp_files[0].source_signature = signature
        job.source_type = ImportSourceType.MYLAR3
        job.file_handling_mode = ImportFileHandlingMode.IN_PLACE
        job.target_library_root_id = preferred_root.id
        job.move_to_library = False
        job.effective_transfer_method = "leave_in_place"
        job.convert_to_preferred_format = False
        job.update_embedded_comicinfo_from_match = False
        await db_session.flush()
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        call_kwargs = mock_register.call_args_list[0].kwargs
        assert call_kwargs["library_root_id"] == archive_root.id
        assert call_kwargs["expected_source_signature"] == signature
        await db_session.refresh(imp_files[0])
        library_file = await db_session.get(LibraryFile, imp_files[0].library_file_id)
        assert library_file is not None
        assert library_file.library_root_id == archive_root.id
        assert job.target_library_root_id == preferred_root.id
        assert (comic.read_bytes(), comic.stat().st_mtime_ns, comic.stat().st_mode) == before

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("root_mutation", "expected_code"),
        [
            ("capability_loss", "source_outside_root"),
            ("nested_ambiguity", "source_root_ambiguous"),
        ],
    )
    async def test_mylar_in_place_execution_revalidates_scan_selected_root(
        self,
        db_session: AsyncSession,
        tmp_path: Path,
        root_mutation: str,
        expected_code: str,
    ) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
            create_library_root=False,
        )
        root_path = tmp_path / "library"
        comic = root_path / "Batman" / "Batman 001.cbz"
        create_minimal_cbz(comic)
        before = comic.read_bytes(), comic.stat().st_mtime_ns, comic.stat().st_mode
        root = LibraryRoot(name="Existing", path=str(root_path), enabled=True)
        db_session.add(root)
        await db_session.flush()
        signature = build_file_identity_signature(comic)
        signature[MYLAR_REFERENCE_ROOT_ID_SIGNATURE_KEY] = root.id
        imp_files[0].file_path = str(comic)
        imp_files[0].file_name = comic.name
        imp_files[0].file_size = comic.stat().st_size
        imp_files[0].source_signature = signature
        job.source_type = ImportSourceType.MYLAR3
        job.file_handling_mode = ImportFileHandlingMode.IN_PLACE
        job.target_library_root_id = root.id
        job.move_to_library = False
        job.effective_transfer_method = "leave_in_place"
        if root_mutation == "capability_loss":
            root.allow_referenced_registrations = False
        else:
            db_session.add(
                LibraryRoot(
                    name="Nested conflict",
                    path=str(comic.parent),
                    enabled=True,
                )
            )
        await db_session.flush()
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        assert mock_register.call_count == 0
        await db_session.refresh(imp_files[0])
        assert imp_files[0].status == ImportedFileStatus.FAILED
        assert imp_files[0].include_in_import is False
        assert imp_files[0].diagnostics["source_revalidation"]["code"] == expected_code
        assert (comic.read_bytes(), comic.stat().st_mtime_ns, comic.stat().st_mode) == before

    @pytest.mark.asyncio
    @pytest.mark.parametrize("paired_import_writer_setting", [False, True], indirect=True)
    async def test_import_execution_defers_cbz_metadata_without_nested_normalization(
        self,
        db_session: AsyncSession,
        paired_import_writer_setting: bool,
    ) -> None:
        paired_enabled = paired_import_writer_setting
        job, _imp_series, _imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=1
        )
        job.convert_to_preferred_format = True
        job.update_embedded_comicinfo_from_match = True
        await db_session.flush()

        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        call_kwargs = mock_register.call_args_list[0].kwargs
        assert call_kwargs.get("normalize_to_cbz") is False
        assert call_kwargs.get("update_embedded_comicinfo_from_match") is (not paired_enabled)
        if paired_enabled:
            assert call_kwargs.get("comicinfo_payload") is None
            await db_session.refresh(_imp_files[0])
            assert _imp_files[0].diagnostics["comicinfo_enrichment"]["status"] == "pending"

    @pytest.mark.asyncio
    async def test_import_execution_skips_embedded_metadata_when_pdf_safety_fallback_triggers(
        self,
        db_session: AsyncSession,
    ) -> None:
        from pullbox.services.import_file_execution import process_import_series_files

        job, imp_series, imp_files, _series, _issues = await _setup_full_scenario(
            db_session, num_issues=1
        )
        job.update_embedded_comicinfo_from_match = True
        await db_session.flush()

        log_event = AsyncMock()
        seen_kwargs: list[dict[str, object]] = []

        async def _register_file(
            session: AsyncSession,
            source_path: Path,
            issue_arg: Issue,
            confidence: MatchConfidence,
            **kwargs: object,
        ) -> LibraryFile:
            from datetime import UTC, datetime

            from pullbox.models.library import FileFormat

            seen_kwargs.append(kwargs)
            library_file = LibraryFile(
                file_path=str(source_path),
                file_name=Path(source_path).name,
                file_size=1024,
                file_format=FileFormat.PDF,
                file_modified_at=datetime.now(tz=UTC),
                match_confidence=confidence,
                issue_id=issue_arg.id,
                library_root_id=1,
            )
            session.add(library_file)
            await session.flush()
            return library_file

        files_imported, files_failed = await process_import_series_files(
            db_session,
            job,
            imp_series,
            load_media_settings=AsyncMock(return_value={"skip_existing_files": "false"}),
            load_trash_dir=AsyncMock(return_value=Path("/tmp/pullbox-trash")),
            load_ingest_policy=AsyncMock(return_value=object()),
            load_permission_policy=AsyncMock(return_value=object()),
            raise_if_cancelled=AsyncMock(),
            prepare_file=AsyncMock(
                return_value=SimpleNamespace(
                    registration_source=imp_files[0].file_path,
                    original_source=Path(imp_files[0].file_path),
                    converted=False,
                    skip_embedded_comicinfo=True,
                    preparation_warning=(
                        "Skipped PDF normalization for issue.pdf because it exceeded safe "
                        "rasterization limits; importing the original PDF and skipping "
                        "embedded ComicInfo update."
                    ),
                )
            ),
            build_comicinfo_payload=AsyncMock(return_value={"Series": "Batman", "Number": "1"}),
            apply_comicinfo=lambda *_args, **_kwargs: None,
            cleanup_prepared_file=lambda *_args, **_kwargs: None,
            record_action=AsyncMock(),
            log_event=log_event,
            register_file=_register_file,
            move_to_trash=lambda *args, **kwargs: Path("/tmp/trash.cbz"),
        )

        assert files_imported == 1
        assert files_failed == 0
        assert seen_kwargs
        assert seen_kwargs[0]["update_embedded_comicinfo_from_match"] is False
        assert seen_kwargs[0]["comicinfo_payload"] is None
        warning_calls = [
            call
            for call in log_event.await_args_list
            if call.args[3] == "import_file_normalization_skipped_for_safety"
        ]
        assert len(warning_calls) == 1


class TestProgressEventsIncludeFileStats:
    """Progress events emitted during import include file-level stats."""

    @pytest.mark.asyncio
    async def test_progress_has_file_counters(self, db_session: AsyncSession) -> None:
        job, _imp_series, _imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=2
        )
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        callback = AsyncMock()
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id, progress_callback=callback)

        assert callback.call_count >= 1
        last_event = callback.call_args_list[-1][0][0]
        assert last_event.total_files_imported is not None
        assert last_event.total_files_imported >= 0


class TestConfidenceMapping:
    """Match confidence string is mapped to MatchConfidence enum."""

    @pytest.mark.asyncio
    async def test_high_confidence_maps_correctly(self, db_session: AsyncSession) -> None:
        job, _imp_series, _imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=1
        )
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        call_args = mock_register.call_args_list[0]
        confidence_arg = (
            call_args[0][3] if len(call_args[0]) > 3 else call_args.kwargs.get("confidence")
        )
        assert confidence_arg == MatchConfidence.HIGH


class TestDuplicateSeriesSkipsCreation:
    """Duplicate series (already in library) skips add_from_comicvine."""

    @pytest.mark.asyncio
    async def test_existing_series_files_still_registered(self, db_session: AsyncSession) -> None:
        """When imp_series already has a series_id, skip series creation but
        still register files."""
        job, imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
            series_status=ImportSeriesStatus.CONFIRMED,
        )
        # The series_id is already set — duplicate scenario
        imp_series.status = ImportSeriesStatus.CONFIRMED
        await db_session.flush()

        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        # add_from_comicvine returns the same series (simulating existing)
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        # File should still be registered
        assert mock_register.call_count == 1
        await db_session.refresh(imp_files[0])
        assert imp_files[0].status == ImportedFileStatus.IMPORTED


class TestMediumConfidenceMapping:
    """Medium confidence string maps to MatchConfidence.MEDIUM."""

    @pytest.mark.asyncio
    async def test_medium_confidence(self, db_session: AsyncSession) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=1
        )
        imp_files[0].match_confidence = "medium"
        await db_session.flush()

        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        call_args = mock_register.call_args_list[0]
        confidence_arg = (
            call_args[0][3] if len(call_args[0]) > 3 else call_args.kwargs.get("confidence")
        )
        assert confidence_arg == MatchConfidence.MEDIUM


class TestFileWithNoMatchedIssueSkipped:
    """A MATCHED file with no resolvable issue is skipped gracefully."""

    @pytest.mark.asyncio
    async def test_no_matched_issue_skipped(self, db_session: AsyncSession) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=1
        )
        # Clear all match identifiers so the file cannot be resolved
        imp_files[0].matched_issue_id = None
        imp_files[0].parsed_issue_number = None
        imp_files[0].comicvine_issue_id = None
        await db_session.flush()

        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        assert mock_register.call_count == 0


class TestSeriesFailureDoesNotProcessFiles:
    """If series creation fails, its files are not processed."""

    @pytest.mark.asyncio
    async def test_series_failure_skips_files(self, db_session: AsyncSession) -> None:
        job, imp_series, _imp_files, _series, _issues = await _setup_full_scenario(
            db_session, num_issues=2
        )
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.side_effect = Exception("CV API down")
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        # No files should be registered because the series import failed
        assert mock_register.call_count == 0

        await db_session.refresh(imp_series)
        assert imp_series.status == ImportSeriesStatus.FAILED


class TestPendingFilesNotProcessed:
    """PENDING files are not passed to register_library_file()."""

    @pytest.mark.asyncio
    async def test_pending_files_ignored(self, db_session: AsyncSession) -> None:
        job, _imp_series, imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=2,
            file_statuses=[
                ImportedFileStatus.CONFIRMED,
                ImportedFileStatus.PENDING,
            ],
        )
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        assert mock_register.call_count == 1

        await db_session.refresh(imp_files[1])
        assert imp_files[1].status == ImportedFileStatus.PENDING


class TestConflictFilesNotProcessedUnlessConfirmed:
    """CONFLICT files are only processed if promoted to CONFIRMED."""

    @pytest.mark.asyncio
    async def test_conflict_files_skipped(self, db_session: AsyncSession) -> None:
        job, _imp_series, _imp_files, series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=2,
            file_statuses=[
                ImportedFileStatus.CONFIRMED,
                ImportedFileStatus.CONFLICT,
            ],
        )
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        assert mock_register.call_count == 1


class TestSourcePathPassedCorrectly:
    """Source path from ImportedFile.file_path is passed as Path object."""

    @pytest.mark.asyncio
    async def test_source_path_is_path_object(self, db_session: AsyncSession) -> None:
        job, _imp_series, _imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=1
        )
        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        call_args = mock_register.call_args_list[0]
        source_path_arg = call_args[0][1]
        assert isinstance(source_path_arg, Path)
        assert source_path_arg == Path(job.source_path) / "Batman 001.cbz"


class TestConfirmImportAppliesConflictResolutions:
    """confirm_import() applies conflict_resolutions before transitioning."""

    @pytest.mark.asyncio
    async def test_unresolved_conflicts_cannot_be_confirmed(self, db_session: AsyncSession) -> None:
        _job, imp_series, imp_files, _series, issues = await _setup_full_scenario(
            db_session,
            num_issues=2,
            job_status=ImportJobStatus.REVIEW,
            series_status=ImportSeriesStatus.MATCHED,
            file_statuses=[
                ImportedFileStatus.CONFLICT,
                ImportedFileStatus.CONFLICT,
            ],
        )
        imp_series.files_total = 2
        imp_series.files_conflict = 2
        imp_files[0].conflict_group_id = 1
        imp_files[0].is_preferred = True
        imp_files[1].conflict_group_id = 1
        imp_files[1].is_preferred = False
        imp_files[1].matched_issue_id = issues[0].id
        await db_session.flush()

        svc = _make_service()
        request = ConfirmImportRequest(series_ids=[imp_series.id])

        with pytest.raises(ValidationError, match="Resolve file conflicts"):
            await svc.confirm_import(db_session, imp_series.import_job_id, request)

        await db_session.refresh(imp_files[0])
        await db_session.refresh(imp_files[1])
        assert imp_files[0].status == ImportedFileStatus.CONFLICT
        assert imp_files[1].status == ImportedFileStatus.CONFLICT

    @pytest.mark.asyncio
    async def test_clean_files_in_mixed_group_can_be_confirmed_without_importing_conflict(
        self, db_session: AsyncSession
    ) -> None:
        job, imp_series, imp_files, _series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=2,
            job_status=ImportJobStatus.REVIEW,
            series_status=ImportSeriesStatus.MATCHED,
            file_statuses=[
                ImportedFileStatus.MATCHED,
                ImportedFileStatus.CONFLICT,
            ],
        )
        imp_series.files_total = 2
        imp_series.files_matched = 1
        imp_series.files_conflict = 1
        imp_files[1].conflict_group_id = 1
        imp_files[1].is_preferred = True
        await db_session.flush()

        svc = _make_service()
        await svc.confirm_import(
            db_session,
            job.id,
            ConfirmImportRequest(series_ids=[imp_series.id]),
        )

        await db_session.refresh(imp_files[0])
        await db_session.refresh(imp_files[1])
        assert imp_files[0].status == ImportedFileStatus.CONFIRMED
        assert imp_files[1].status == ImportedFileStatus.CONFLICT
        assert imp_files[1].include_in_import is False

    @pytest.mark.asyncio
    async def test_conflict_resolution_marks_preferred_confirmed(
        self, db_session: AsyncSession
    ) -> None:
        job, imp_series, imp_files, _series, issues = await _setup_full_scenario(
            db_session,
            num_issues=2,
            job_status=ImportJobStatus.REVIEW,
            series_status=ImportSeriesStatus.MATCHED,
            file_statuses=[
                ImportedFileStatus.CONFLICT,
                ImportedFileStatus.CONFLICT,
            ],
        )
        # Both files are in conflict group 1
        imp_files[0].conflict_group_id = 1
        imp_files[0].is_preferred = True
        imp_files[1].conflict_group_id = 1
        imp_files[1].is_preferred = False
        # Both match same issue
        imp_files[1].matched_issue_id = issues[0].id
        await db_session.flush()

        svc = _make_service()
        request = ConfirmImportRequest(
            series_ids=[imp_series.id],
            conflict_resolutions=[
                ConflictResolution(conflict_group_id=1, chosen_file_id=imp_files[0].id),
            ],
        )
        await svc.confirm_import(db_session, job.id, request)

        await db_session.refresh(imp_files[0])
        await db_session.refresh(imp_files[1])
        assert imp_files[0].status == ImportedFileStatus.CONFIRMED
        assert imp_files[1].status == ImportedFileStatus.SKIPPED


class TestConfirmImportAppliesFileOverrides:
    """confirm_import() applies file_overrides to update matched_issue_id."""

    @pytest.mark.asyncio
    async def test_file_override_updates_match(self, db_session: AsyncSession) -> None:
        job, imp_series, imp_files, _series, issues = await _setup_full_scenario(
            db_session,
            num_issues=2,
            job_status=ImportJobStatus.REVIEW,
            series_status=ImportSeriesStatus.MATCHED,
            file_statuses=[
                ImportedFileStatus.MATCHED,
                ImportedFileStatus.NO_MATCH,
            ],
        )
        imp_files[1].matched_issue_id = None
        await db_session.flush()

        svc = _make_service()
        request = ConfirmImportRequest(
            series_ids=[imp_series.id],
            file_overrides=[
                FileMatchOverride(
                    imported_file_id=imp_files[1].id,
                    issue_id=issues[1].id,
                ),
            ],
        )
        await svc.confirm_import(db_session, job.id, request)

        await db_session.refresh(imp_files[1])
        assert imp_files[1].matched_issue_id == issues[1].id
        assert imp_files[1].status == ImportedFileStatus.CONFIRMED


class TestConfirmImportMarksMatchedAsConfirmed:
    """confirm_import() marks non-conflict MATCHED files as CONFIRMED."""

    @pytest.mark.asyncio
    async def test_matched_files_become_confirmed(self, db_session: AsyncSession) -> None:
        job, imp_series, imp_files, _series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=2,
            job_status=ImportJobStatus.REVIEW,
            series_status=ImportSeriesStatus.MATCHED,
            file_statuses=[
                ImportedFileStatus.MATCHED,
                ImportedFileStatus.MATCHED,
            ],
        )

        svc = _make_service()
        request = ConfirmImportRequest(series_ids=[imp_series.id])
        await svc.confirm_import(db_session, job.id, request)

        for f in imp_files:
            await db_session.refresh(f)
        assert imp_files[0].status == ImportedFileStatus.CONFIRMED
        assert imp_files[1].status == ImportedFileStatus.CONFIRMED


class TestConfirmImportAddsMoveToLibrary:
    """ConfirmImportRequest includes move_to_library flag."""

    def test_schema_accepts_move_to_library(self) -> None:
        req = ConfirmImportRequest(
            series_ids=[1],
            move_to_library=False,
        )
        assert req.move_to_library is False

    def test_schema_default_move_to_library(self) -> None:
        req = ConfirmImportRequest(series_ids=[1])
        assert req.move_to_library is None

    @pytest.mark.asyncio
    async def test_confirm_rejects_move_to_library_false(self, db_session: AsyncSession) -> None:
        """confirm_import() rejects the deprecated move_to_library=false override."""
        job, imp_series, _imp_files, _series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
            series_status=ImportSeriesStatus.MATCHED,
            job_status=ImportJobStatus.REVIEW,
        )
        svc = _make_service()
        req = ConfirmImportRequest(
            series_ids=[imp_series.id],
            move_to_library=False,
        )
        with pytest.raises(ValidationError, match="always creates library artifacts"):
            await svc.confirm_import(db_session, job.id, req)

    @pytest.mark.asyncio
    async def test_confirm_stores_move_to_library_true(self, db_session: AsyncSession) -> None:
        """confirm_import() stores move_to_library=True (default) on the ImportJob."""
        job, imp_series, _imp_files, _series, _issues = await _setup_full_scenario(
            db_session,
            num_issues=1,
            series_status=ImportSeriesStatus.MATCHED,
            job_status=ImportJobStatus.REVIEW,
        )
        svc = _make_service()
        req = ConfirmImportRequest(series_ids=[imp_series.id])
        updated_job = await svc.confirm_import(db_session, job.id, req)
        assert updated_job.move_to_library is True

    @pytest.mark.asyncio
    async def test_legacy_move_boolean_does_not_override_typed_managed_mode(
        self, db_session: AsyncSession
    ) -> None:
        """Typed handling mode remains authoritative over a stale compatibility boolean."""
        job, _imp_series, _imp_files, series, _issues = await _setup_full_scenario(
            db_session, num_issues=1
        )
        job.move_to_library = False
        await db_session.flush()

        mock_register = _mock_register_library_file()
        mock_ss = AsyncMock()
        mock_ss.add_from_comicvine.return_value = series
        svc = _make_service(series_service=mock_ss)

        with patch(
            "pullbox.services.import_service.register_library_file",
            mock_register,
        ):
            await svc.run_import(db_session, job.id)

        call_kwargs = mock_register.call_args_list[0].kwargs
        assert call_kwargs.get("move_to_library") is True
        assert call_kwargs.get("storage_mode") == LibraryFileStorageMode.MANAGED
