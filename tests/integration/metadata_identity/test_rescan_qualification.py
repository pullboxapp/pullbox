"""Qualify Rescan against real imports, native formats and interrupted jobs."""

import os
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.api.v1.series_rescan import series_rescan_report
from pullbox.models.issue import Issue, IssueStatus, IssueType
from pullbox.models.library import FileFormat, LibraryFile
from pullbox.models.series import SeriesType
from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
from pullbox.utilities.executors.series_rescan import SeriesRescanExecutor
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import JobState, JobType, UtilityJob
from tests.fixtures.rescan_queue import poll_during_registration
from tests.integration.metadata_identity.test_import_edition_qualification import (
    EDITION_CASES,
    _import,
    _pair,
)
from tests.integration.metadata_identity.test_rescan_identity import _comic
from tests.integration.metadata_identity.test_rescan_ownership import MANAGED, REFERENCED, _folder
from tests.integration.metadata_identity.test_rescan_sync import ID, _run, _toggle
from tests.integration.test_metron_folder_import import _archive, _service, _setup
from tests.integration.test_nonzip_native_import import native_archive
from tests.unit.test_pdf_metadata_writing import pdf_source


def _snapshot(path):
    stat = path.stat()
    return stat.st_ino, stat.st_mtime_ns, path.read_bytes()


async def _rescan_after_copy(factory, series_id, target):
    # Let the copy settle without changing the registered file's timestamp.
    with patch("pullbox.services.series_rescan.time") as clock:
        clock.time.return_value = target.stat().st_mtime + 60
        return await _run(factory, series_id)


@pytest.mark.parametrize(
    ("series_type", "kind", "label"),
    [
        *((series_type, kind, label) for series_type, kind, label, _ in EDITION_CASES),
        (SeriesType.HARDCOVER, IssueType.HC, "HC 01"),
        (SeriesType.TPB, IssueType.TPB, "TPB 01"),
    ],
)
async def test_rescan_preserves_import_and_rollback(
    identity_probe_db, tmp_path, series_type, kind, label
):
    _, factory, _ = identity_probe_db
    source = tmp_path / "source" / f"Harbor Lights (2024) {label}.cbz"
    original = _archive(source, number="1")
    service = _service()
    async with factory() as session:
        root, series, issue = await _setup(session, tmp_path, number="1")
        series.series_type, issue.issue_type = series_type, kind
        issue.status = IssueStatus.WANTED
        await session.commit()
        job_id, saved = await _import(session, service, root, source.parent, issue)
        target = Path(saved.file_path)
        before = _snapshot(target)
        session.add(_toggle())
        await session.commit()

    report = await _rescan_after_copy(factory, series.id, target)
    assert report["counts"] == {"unchanged": 1}, report["items"]
    assert not report.get("sync")
    assert _snapshot(target) == before
    async with factory() as session:
        record = (await session.scalars(select(LibraryFile))).one()
        assert (record.id, record.issue_id, record.storage_mode) == (saved.id, issue.id, MANAGED)
        assert record.file_path == str(target)
        assert record.naming_snapshot == saved.naming_snapshot
        assert (await session.get(Issue, issue.id)).status == IssueStatus.OWNED
        assert await service.rollback_import(session, job_id)
        await session.commit()
    async with factory() as session:
        assert (await session.get(Issue, issue.id)).status == IssueStatus.WANTED
        assert await session.scalar(select(LibraryFile.id)) is None
    assert not target.exists()
    assert source.read_bytes() == original


async def test_same_title_and_number_keep_independent_bindings(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    service = _service()
    imports = {}
    async with factory() as session:
        root, editions, _ = await _pair(session, tmp_path, combined=False)
        for issue, source, binding in editions.values():
            _, saved = await _import(session, service, root, source.parent, issue)
            path = Path(saved.file_path)
            imports[issue.id] = (issue.series_id, saved.id, binding, path, _snapshot(path))
        session.add(_toggle())
        await session.commit()

    paths = {entry[3] for entry in imports.values()}
    assert len(paths) == 2 and len({path.parent for path in paths}) == 1
    for series_id, _, _, path, _ in imports.values():
        report = await _rescan_after_copy(factory, series_id, path)
        assert report["counts"] == {"unchanged": 1}, report["items"]
        assert not report["items"] and not report.get("sync")
    async with factory() as session:
        files = (await session.scalars(select(LibraryFile))).all()
        assert len(files) == 2 and {f.issue_id for f in files} == imports.keys()
        for file in files:
            _, original_id, binding, path, before = imports[file.issue_id]
            assert (file.id, file.file_path, file.storage_mode) == (original_id, str(path), MANAGED)
            assert file.naming_snapshot["publication"]["binding"] == binding
            assert _snapshot(path) == before


@pytest.mark.parametrize(
    "case", ["current_hash", "changed", "no_digest", "wrong_owner", "not_owned", "referenced"]
)
async def test_shared_folder_requires_proof_of_the_other_edition(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, editions, _ = await _pair(session, tmp_path, combined=False)
        hard, hard_source, _ = editions["HC"]
        soft, soft_source, _ = editions["TPB"]
        service = _service()
        _, own = await _import(session, service, root, hard_source.parent, hard)
        _, other = await _import(session, service, root, soft_source.parent, soft)
        path = Path(other.file_path)
        if case == "current_hash":
            other.file_hash = other.source_signature["content_digest"]
            other.source_signature = {}
        elif case == "changed":
            # A replacement can preserve the size, timestamp and embedded IDs.
            stat = path.stat()
            _archive(path, number="1", issue_id="102", series_id="22", pages=(b"XYZ", b"page two"))
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            assert path.stat().st_size == stat.st_size
        elif case == "no_digest":
            other.file_hash = None
            other.source_signature = {}
        elif case == "wrong_owner":
            other.naming_snapshot = own.naming_snapshot
        elif case == "not_owned":
            soft.status = IssueStatus.WANTED
        elif case == "referenced":
            other.storage_mode = REFERENCED
        session.add(_toggle())
        await session.commit()

    before = _snapshot(path)
    report = await _rescan_after_copy(factory, hard.series_id, path)
    if case == "current_hash":
        assert report["counts"] == {"unchanged": 1}, report["items"]
    else:
        assert report["counts"] == {"unchanged": 1, "review": 1}, report["items"]
        assert [item["path"] for item in report["items"]] == [str(path)]
    assert not report.get("sync")
    assert _snapshot(path) == before
    async with factory() as session:
        assert (await session.get(LibraryFile, other.id)).issue_id == soft.id


@pytest.mark.parametrize(
    ("fmt", "mode"),
    [
        (FileFormat.CBR, MANAGED),
        (FileFormat.CB7, MANAGED),
        (FileFormat.CBT, MANAGED),
        (FileFormat.PDF, REFERENCED),
        (FileFormat.EPUB, REFERENCED),
    ],
)
async def test_rescan_registers_native_formats_once_without_rewriting(
    identity_probe_db, tmp_path, monkeypatch, fmt, mode
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, series, issue, folder = await _folder(session, tmp_path)
        session.add(_toggle())
        await session.commit()
    path = folder / f"Harbor Lights 003 (2024).{fmt.value}"
    if fmt == FileFormat.PDF:
        pdf_source(path)
    elif fmt == FileFormat.EPUB:
        with ZipFile(path, "w") as book:
            book.writestr("mimetype", "application/epub+zip")
            book.writestr(
                "META-INF/container.xml",
                '<container><rootfiles><rootfile full-path="content.opf"/></rootfiles></container>',
            )
            book.writestr(
                "content.opf",
                '<package><manifest><item id="p" href="page.xhtml" '
                'media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="p"/></spine></package>',
            )
            book.writestr("page.xhtml", "<html><body>Chapter one</body></html>")
    else:
        if fmt == FileFormat.CBR:
            # Stored RAR entries require no external decompressor.
            monkeypatch.setattr("pullbox.core.rar_backend.configure_rarfile_backend", lambda: None)
            monkeypatch.setattr("pullbox.core.archive.configure_rarfile_backend", lambda: None)
        native_archive(path)
    os.utime(path, (1_720_000_000,) * 2)
    before = _snapshot(path)
    for outcome in ("added", "unchanged"):
        report = await _run(factory, series.id)
        assert report["counts"] == {outcome: 1}, report["items"]
        assert not report.get("sync")
        async with factory() as session:
            record = (await session.scalars(select(LibraryFile))).one()
            assert (record.issue_id, record.file_format, record.storage_mode) == (
                issue.id,
                fmt,
                mode,
            )
        assert _snapshot(path) == before


async def test_cancellation_poll_preserves_registration(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, series, issue, folder = await _folder(session, tmp_path)
        path = _comic(folder, "Harbor Lights 003.cbz", mi=ID)
        await session.commit()
    before = _snapshot(path)

    with poll_during_registration(factory) as queue_factory:
        report = await _run(queue_factory, series.id)
    assert report["counts"] == {"added": 1}, report["items"]
    async with factory() as session:
        assert (await session.get(Issue, issue.id)).status == IssueStatus.OWNED
        record = (await session.scalars(select(LibraryFile))).one()
        assert (record.issue_id, record.file_path) == (issue.id, str(path))
    assert _snapshot(path) == before


async def test_resumed_registration_hands_off_exactly_one_sync(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, series, issue, folder = await _folder(session, tmp_path)
        session.add(_toggle())
        path = _comic(folder, "Harbor Lights 003.cbz", mi=ID)
        await session.commit()
    before = _snapshot(path)

    class PauseAfterRegistration(SeriesRescanExecutor):
        async def apply_item_result(self, session, item, *args, **kwargs):
            result = await super().apply_item_result(session, item, *args, **kwargs)
            job = await session.get(UtilityJob, item.job_id)
            job.state = JobState.PAUSING
            return result

    paused = await _run(factory, series.id, scan=PauseAfterRegistration, expected=JobState.PAUSED)
    assert paused["counts"] == {"added": 1} and not paused.get("sync")
    assert _snapshot(path) == before
    job_id = paused["job"]["id"]
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.SERIES_RESCAN, SeriesRescanExecutor)
    manager.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    async with factory() as session:
        assert (await session.get(Issue, issue.id)).status == IssueStatus.OWNED
        assert (
            await session.scalar(
                select(UtilityJob.id).where(UtilityJob.job_type == JobType.FILE_METADATA)
            )
            is None
        )
        await manager.resume_job(session, job_id)
        await session.commit()
    await manager.dispatch_next()
    async with factory() as session:
        report = await series_rescan_report(series.id, session, None, job_id=job_id, page=1)
        assert report["job"]["state"] == JobState.COMPLETED
        sync = (
            await session.scalars(
                select(UtilityJob).where(UtilityJob.job_type == JobType.FILE_METADATA)
            )
        ).one()
        assert report["sync"]["id"] == sync.id
        assert sync.state == JobState.COMPLETED
        assert (await session.scalars(select(LibraryFile.issue_id))).one() == issue.id
    with ZipFile(path) as comic:
        assert b"Harbor Lights" in comic.read("ComicInfo.xml")
        assert b"Harbor Lights" in comic.read("MetronInfo.xml")
        assert comic.read("1.jpg") == b"cover" and comic.read("2.jpg") == b"interior"
