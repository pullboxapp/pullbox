"""Tests for import scan setup helpers."""

from __future__ import annotations

import threading
import zipfile
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import func, select

from pullbox.core.collection_scanner import DiscoveredFile, DiscoveredSeries
from pullbox.core.exceptions import JobCancelledError
from pullbox.core.file_safety import FileSafetyError
from pullbox.models.config import SystemConfig
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.story_arc import StoryArcResolutionState, StoryArcSourceKind
from pullbox.models.story_arc_import import ImportedStoryArc, ImportedStoryArcEntry
from pullbox.services import import_scan_helpers
from pullbox.services.import_scan_helpers import (
    reset_scan_artifacts,
    validate_discovered_files_safety,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def _create_job_row(session: AsyncSession) -> ImportJob:
    job = ImportJob(
        source_path="/tmp/comics",
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.SCANNING,
        error_message="Previous failure",
        progress_snapshot={"progress": 50},
        scan_total_files=10,
        scan_total_dirs=3,
        series_found=2,
        series_duplicate=1,
        series_matched=1,
        series_no_match=1,
        series_new=1,
        total_files_found=5,
        total_files_matched=4,
        total_files_duplicate=1,
        total_files_already_owned=1,
        total_files_conflict=1,
        total_files_no_match=1,
        scan_started_at=datetime.now(UTC),
        scan_completed_at=datetime.now(UTC),
        match_started_at=datetime.now(UTC),
        match_completed_at=datetime.now(UTC),
    )
    session.add(job)
    await session.flush()
    return job


def _discovered_file(path: str) -> DiscoveredFile:
    return DiscoveredFile(
        file_path=path,
        file_name=Path(path).name,
        file_size=100,
        file_format="cbz",
        parsed_series="Batman",
        parsed_issue_number=1.0,
        parsed_year=2016,
        parsed_publisher=None,
        has_comicinfo=False,
        comicvine_issue_id=None,
        issue_number_raw="001",
    )


def _discovered_series(*paths: str) -> DiscoveredSeries:
    return DiscoveredSeries(
        raw_series_name="Batman",
        raw_year=2016,
        raw_publisher=None,
        file_count=len(paths),
        sample_paths=list(paths),
        source_folder="/tmp/comics/Batman",
        source_folder_relative="Batman",
        files=[_discovered_file(path) for path in paths],
    )


@pytest.mark.parametrize(
    "pages,code,overrideable",
    [
        (0, "archive_no_pages", False),
        (1, "single_page_comic", True),
        (2, None, False),
    ],
)
@pytest.mark.parametrize("source_type", list(ImportSourceType))
async def test_import_content_review_counts_members_not_declared_metadata(
    db_session: AsyncSession,
    tmp_path: Path,
    pages: int,
    code: str | None,
    overrideable: bool,
    source_type: ImportSourceType,
) -> None:
    path = tmp_path / "Batman 001.cbz"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("ComicInfo.xml", "<ComicInfo><PageCount>27</PageCount></ComicInfo>")
        archive.writestr("__MACOSX/._cover.jpg", b"sidecar")
        archive.writestr("empty.jpg", b"")
        for index in range(pages):
            archive.writestr(f"page{index}.jpg", b"page")
    discovered = _discovered_series(str(path))
    if source_type is ImportSourceType.MYLAR3:
        discovered.files[0].metadata_signals["comicvine_series_id"] = "mylar3"
        discovered.files[0].comicvine_series_id = 97508
    before = path.read_bytes()

    await validate_discovered_files_safety(db_session, [discovered])

    diagnostics = discovered.files[0].metadata_diagnostics
    assert diagnostics.get("content_inspection", {}).get("page_count") == pages
    if code:
        assert diagnostics.get("file_safety", {}).get("code") == code
        assert diagnostics["file_safety"]["overrideable"] is overrideable
    else:
        assert "file_safety" not in diagnostics
    assert path.read_bytes() == before


async def test_content_inspection_reuses_zip_inventory(db_session, tmp_path, monkeypatch):
    from pullbox.core.archive import ArchiveReader

    path = tmp_path / "Batman 001.cbz"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("1.jpg", b"page")
        archive.writestr("2.jpg", b"page")

    def no_second_inventory(*args, **kwargs):
        raise AssertionError("ZIP content inspection must reuse the safety inventory")

    monkeypatch.setattr(ArchiveReader, "list_members", no_second_inventory)
    discovered = _discovered_series(str(path))
    await validate_discovered_files_safety(db_session, [discovered])
    assert discovered.files[0].metadata_diagnostics["content_inspection"]["page_count"] == 2


@pytest.mark.parametrize("document", ["MetronInfo.xml", "ComicInfo.xml"])
async def test_metadata_decoder_failure_blocks_only_its_archive(
    db_session, tmp_path, monkeypatch, document
):
    bad, good = (tmp_path / f"Batman {n:03}.cbz" for n in (1, 2))
    member_name = f"metadata/{document}"
    for path in (bad, good):
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("1.jpg", b"page one")
            archive.writestr("2.jpg", b"page two")
            if path == bad:
                archive.writestr(member_name, b"<metadata/>")
            else:
                archive.writestr("ComicInfo.xml", b"<ComicInfo><Number>2</Number></ComicInfo>")
    originals = [path.read_bytes() for path in (bad, good)]
    read = zipfile.ZipExtFile.read

    def read_member(stream, size=-1):
        if stream.name == member_name:
            raise zlib.error("invalid compressed metadata")
        return read(stream, size)

    monkeypatch.setattr(zipfile.ZipExtFile, "read", read_member)
    discovered = _discovered_series(str(bad), str(good))
    await validate_discovered_files_safety(db_session, [discovered], worker_count=1)

    damaged, healthy = (file.metadata_diagnostics for file in discovered.files)
    assert damaged["file_safety"]["code"] == "archive_inspection_failed"
    assert damaged["file_safety"]["overrideable"] is False
    assert "file_safety" not in healthy
    assert healthy["metron_import"]["number"] == "2"
    assert [path.read_bytes() for path in (bad, good)] == originals


async def test_page_name_matching_stays_off_event_loop(db_session, tmp_path, monkeypatch):
    path = tmp_path / "Batman 001.cbz"
    with zipfile.ZipFile(path, "w") as archive:
        for page in range(1, 5):
            archive.writestr(f"Batman 001-{page:03d}.jpg", b"page")
    main_thread = threading.get_ident()
    original = import_scan_helpers.archive_entry_issue_hint_from_names

    def checked_hint(*args, **kwargs):
        assert threading.get_ident() != main_thread
        return original(*args, **kwargs)

    monkeypatch.setattr(import_scan_helpers, "archive_entry_issue_hint_from_names", checked_hint)
    discovered = _discovered_series(str(path))
    await validate_discovered_files_safety(db_session, [discovered])
    assert discovered.files[0].metadata_diagnostics["archive_entry_issue_hint"]["issue_number"] == 1


@pytest.mark.parametrize("extension", ["cbr", "cb7", "cbt"])
@pytest.mark.parametrize("pages", [0, 1, 2])
async def test_other_image_archives_have_the_same_content_policy(
    db_session, tmp_path, monkeypatch, extension, pages
):
    from pullbox.core.archive import ArchiveMember, ArchiveReader

    path = tmp_path / f"Batman 001.{extension}"
    path.write_bytes(b"archive-header")
    monkeypatch.setattr(
        ArchiveReader,
        "list_members",
        lambda self: [ArchiveMember(f"{index}.jpg", 100, 100, True) for index in range(pages)],
    )
    discovered = _discovered_series(str(path))
    await validate_discovered_files_safety(db_session, [discovered])
    diagnostics = discovered.files[0].metadata_diagnostics
    assert diagnostics["content_inspection"]["page_count"] == pages
    assert ("file_safety" in diagnostics) is (pages < 2)


async def test_reset_scan_artifacts_deletes_rows_and_clears_counters(
    db_session: AsyncSession,
) -> None:
    job = await _create_job_row(db_session)
    imported_series = ImportedSeries(
        import_job_id=job.id,
        raw_series_name="Batman",
        status=ImportSeriesStatus.MATCHED,
    )
    db_session.add(imported_series)
    await db_session.flush()
    db_session.add(
        imported_file := ImportedFile(
            import_job_id=job.id,
            import_series_id=imported_series.id,
            file_path="/tmp/comics/Batman/Batman 001.cbz",
            file_name="Batman 001.cbz",
            file_size=100,
            file_format="cbz",
            status=ImportedFileStatus.MATCHED,
        )
    )
    await db_session.flush()
    staged_arc = ImportedStoryArc(
        import_job_id=job.id,
        source_kind=StoryArcSourceKind.FOLDER,
        source_key="folder:batman",
        source_ordinal=1,
        name="Batman Event",
    )
    db_session.add(staged_arc)
    await db_session.flush()
    db_session.add(
        ImportedStoryArcEntry(
            imported_story_arc_id=staged_arc.id,
            import_file_id=imported_file.id,
            source_ordinal=1,
            resolution_state=StoryArcResolutionState.PENDING,
            source_kind=StoryArcSourceKind.FOLDER,
        )
    )
    await db_session.flush()

    await reset_scan_artifacts(db_session, job)

    assert await db_session.scalar(select(func.count(ImportedStoryArc.id))) == 0
    assert await db_session.scalar(select(func.count(ImportedStoryArcEntry.id))) == 0

    assert job.error_message is None
    assert job.progress_snapshot == {}
    assert job.scan_total_files == 0
    assert job.scan_total_dirs == 0
    assert job.series_found == 0
    assert job.series_duplicate == 0
    assert job.series_matched == 0
    assert job.series_no_match == 0
    assert job.series_new == 0
    assert job.total_files_found == 0
    assert job.total_files_matched == 0
    assert job.total_files_duplicate == 0
    assert job.total_files_already_owned == 0
    assert job.total_files_conflict == 0
    assert job.total_files_no_match == 0
    assert job.scan_started_at is None
    assert job.scan_completed_at is None
    assert job.match_started_at is None
    assert job.match_completed_at is None
    assert (await db_session.execute(select(ImportedSeries))).scalars().all() == []
    assert (await db_session.execute(select(ImportedFile))).scalars().all() == []


async def test_validate_discovered_files_safety_checks_each_unique_path_once(
    db_session: AsyncSession,
) -> None:
    checked_paths: list[Path] = []

    async def check_file_safety(_session: AsyncSession, path: Path) -> None:
        checked_paths.append(path)

    await validate_discovered_files_safety(
        db_session,
        [
            _discovered_series("/tmp/comics/Batman 001.cbz", "/tmp/comics/Batman 001.cbz"),
            _discovered_series("/tmp/comics/Batman 002.cbz"),
        ],
        check_file_safety=check_file_safety,
    )

    assert checked_paths == [
        Path("/tmp/comics/Batman 001.cbz"),
        Path("/tmp/comics/Batman 002.cbz"),
    ]


async def test_validate_discovered_files_safety_reuses_default_policy_for_batch(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_session.add_all(
        [
            SystemConfig(key="block_dangerous_files", value="false", value_type="bool"),
            SystemConfig(key="archive_size_limit_mb", value="123", value_type="int"),
        ]
    )
    await db_session.flush()
    safety_runs: list[tuple[Path, bool, int]] = []

    def fake_run_safety_checks(
        path: Path,
        *,
        block_dangerous: bool,
        max_archive_size: int,
    ) -> None:
        safety_runs.append((path, block_dangerous, max_archive_size))

    monkeypatch.setattr(import_scan_helpers, "run_safety_checks", fake_run_safety_checks)

    await validate_discovered_files_safety(
        db_session,
        [
            _discovered_series(
                "/tmp/comics/Batman 001.cbz",
                "/tmp/comics/Batman 002.cbz",
            )
        ],
    )

    assert sorted(safety_runs) == [
        (Path("/tmp/comics/Batman 001.cbz"), False, 123 * 1024 * 1024),
        (Path("/tmp/comics/Batman 002.cbz"), False, 123 * 1024 * 1024),
    ]


async def test_default_scan_safety_checks_do_not_run_on_event_loop(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event_loop_thread = threading.get_ident()
    checked_threads: list[int] = []

    def check_archive(*_args, **_kwargs):
        checked_threads.append(threading.get_ident())

    monkeypatch.setattr(import_scan_helpers, "run_safety_checks", check_archive)
    await validate_discovered_files_safety(
        db_session, [_discovered_series("/comics/One.cbz", "/comics/Two.cbz")]
    )

    assert len(checked_threads) == 2
    assert all(thread != event_loop_thread for thread in checked_threads)


async def test_default_inspection_is_parallel_with_serial_progress_and_no_shared_session(
    db_session, monkeypatch
):
    barrier = threading.Barrier(2)
    threads = set()
    progress = []
    main_thread = threading.get_ident()

    def check_archive(path, **kwargs):
        threads.add(threading.get_ident())
        barrier.wait(timeout=2)

    async def report(completed, total, path):
        assert threading.get_ident() == main_thread
        progress.append(completed)

    monkeypatch.setattr(import_scan_helpers, "run_safety_checks", check_archive)
    from pullbox.core.import_resources import ImportResources

    monkeypatch.setattr(
        import_scan_helpers, "detect_import_resources", lambda: ImportResources(8, 8 * 1024**3)
    )
    await validate_discovered_files_safety(
        db_session,
        [_discovered_series("/comics/One.cbz", "/comics/Two.cbz")],
        worker_count=2,
        progress_callback=report,
    )
    assert len(threads) == 2
    assert main_thread not in threads
    assert progress == [0, 1, 2]


async def test_scan_safety_reports_checked_files_and_can_stop_between_them(db_session):
    checked = []
    progress = []

    async def check_archive(_session, path):
        checked.append(path.name)

    async def report(completed, total, path):
        progress.append((completed, total, Path(path).name))
        if completed == 1:
            raise JobCancelledError("Cancelled during safety checks")

    import pytest

    with pytest.raises(JobCancelledError):
        await validate_discovered_files_safety(
            db_session,
            [_discovered_series("/comics/One.cbz", "/comics/Two.cbz")],
            check_file_safety=check_archive,
            progress_callback=report,
        )
    assert checked == ["One.cbz"]
    assert progress == [(0, 2, ""), (1, 2, "One.cbz")]


async def test_validate_discovered_files_safety_reuses_compact_archive_evidence(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "Batman 001.cbz"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("Batman 001 p001.jpg", b"page")
        archive.writestr(
            "metadata/ComicInfo.xml",
            (
                "<ComicInfo><Series>Batman</Series><Number>1</Number>"
                "<StoryArc>Batman: The Court of Owls</StoryArc>"
                "<StoryArcNumber>001.50-A</StoryArcNumber>"
                "<Notes>[cv_vol_id:42721]</Notes></ComicInfo>"
            ),
        )
    discovered = _discovered_series(str(archive_path))

    await validate_discovered_files_safety(db_session, [discovered])

    evidence = discovered.files[0].metadata_diagnostics["archive_member_evidence"].copy()
    reconciled = evidence.pop("metron_import")
    assert reconciled["primary_source"] is None
    assert reconciled["number"] == "1"
    assert reconciled["identities"] == [{"namespace": "comicvine", "kind": "series", "id": "42721"}]
    assert reconciled["problems"] == []
    assert evidence == {
        "member_index_scanned": True,
        "comicinfo_entry_count": 1,
        "comicinfo_entry": "metadata/ComicInfo.xml",
        "comicinfo": {
            "series": "Batman",
            "number": "1",
            "volume": None,
            "title": None,
            "year": None,
            "month": None,
            "day": None,
            "publisher": None,
            "notes": "[cv_vol_id:42721]",
            "summary": None,
            "writer": None,
            "penciller": None,
            "inker": None,
            "colorist": None,
            "letterer": None,
            "cover_artist": None,
            "editor": None,
            "page_count": None,
            "genre": None,
            "web": None,
            "story_arc": "Batman: The Court of Owls",
            "story_arc_number": "001.50-A",
            "series_group": None,
            "language": None,
        },
    }
    assert "entry_names" not in evidence


async def test_validate_discovered_files_safety_closes_metadata_poor_archive_probe(
    db_session: AsyncSession,
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "Batman 001.cbz"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("page001.jpg", b"page")
    discovered = _discovered_series(str(archive_path))
    discovered.files[0].metadata_diagnostics.update(
        {
            "archive_metadata_loaded": False,
            "archive_metadata_deferred": True,
        }
    )

    await validate_discovered_files_safety(db_session, [discovered])

    diagnostics = discovered.files[0].metadata_diagnostics
    assert diagnostics["archive_metadata_loaded"] is True
    assert diagnostics["archive_metadata_deferred"] is False
    assert diagnostics["archive_entry_issue_hint_checked"] is True
    assert diagnostics["has_comicinfo"] is False
    assert "archive_member_evidence" not in diagnostics


async def test_validate_discovered_files_safety_marks_blocked_files_without_raising(
    db_session: AsyncSession,
) -> None:
    """Oversized archives should become review rows instead of failing the whole scan."""
    discovered = _discovered_series(
        "/tmp/comics/Batman 001.cbz",
        "/tmp/comics/Batman Omnibus.cbz",
    )

    async def check_file_safety(_session: AsyncSession, path: Path) -> None:
        if path.name == "Batman Omnibus.cbz":
            raise FileSafetyError(
                "Archive decompressed size (4,248,234,210 bytes) exceeds limit "
                "(2,097,152,000 bytes)",
                details=[str(path)],
            )

    await validate_discovered_files_safety(
        db_session,
        [discovered],
        check_file_safety=check_file_safety,
    )

    normal_file, blocked_file = discovered.files
    assert "file_safety" not in normal_file.metadata_diagnostics
    assert blocked_file.metadata_diagnostics["file_safety"] == {
        "kind": "archive_decompressed_size",
        "category": "decompression_size_limit",
        "code": "archive_decompressed_size_limit",
        "reason": "The archive exceeds Pullbox's configured decompressed-size limit.",
        "sanitized_reason": "The archive exceeds Pullbox's configured decompressed-size limit.",
        "source": "file_safety",
        "retryable": False,
        "overrideable": True,
    }


async def test_validate_discovered_files_safety_sanitizes_non_overrideable_failure(
    db_session: AsyncSession,
) -> None:
    discovered = _discovered_series("/tmp/comics/Corrupt 001.cbz")

    async def check_file_safety(_session: AsyncSession, path: Path) -> None:
        raise FileSafetyError(
            f"Archive could not be inspected: {path}",
            details=[str(path), "/mnt/user/private/not-for-ui.cbz"],
        )

    await validate_discovered_files_safety(
        db_session,
        [discovered],
        check_file_safety=check_file_safety,
    )

    safety = discovered.files[0].metadata_diagnostics["file_safety"]
    assert safety["category"] == "archive_inspection_failed"
    assert safety["code"] == "archive_inspection_failed"
    assert safety["retryable"] is True
    assert safety["overrideable"] is False
    assert "/tmp/comics" not in str(safety)
    assert "/mnt/user/private" not in str(safety)
