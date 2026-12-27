"""Qualify queued CSV and JSON exports against disposable library registrations."""

from __future__ import annotations

import csv
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.models import Issue, Series
from pullbox.models.creator import Creator, IssueCreator
from pullbox.models.issue import IssueStatus
from pullbox.models.library import (
    FileFormat,
    LibraryFile,
    LibraryFileStorageMode,
    LibraryRoot,
    MatchConfidence,
)
from pullbox.services.metadata_issue_labels import write_labels
from pullbox.utilities.executors import export_library
from pullbox.utilities.executors.export_library import ExportLibraryExecutor
from pullbox.utilities.executors.rollback_executor import RollbackExecutor
from pullbox.utilities.export_catalog import field_groups, record_counts
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem


def _queue(factory):
    queue = JobQueueManager(factory)
    queue.register_executor(JobType.EXPORT_LIBRARY, ExportLibraryExecutor)
    queue.register_executor(JobType.ROLLBACK, RollbackExecutor)
    return queue


async def _submit(factory, folder, fmt, scope="series", fields=None):
    config = {
        "format": fmt,
        "scope": scope,
        "fields": fields or ["series_title"],
        "export_folder": str(folder),
    }
    async with factory.begin() as db:
        return await _queue(factory).create_job(db, JobType.EXPORT_LIBRARY, "Export", config)


async def _output(factory, job, folder, count, fields):
    async with factory() as db:
        saved = await db.get(UtilityJob, job.id)
        assert saved.state == JobState.COMPLETED
        (item,) = await db.scalars(select(UtilityJobItem).where(UtilityJobItem.job_id == job.id))
        assert item.state == ItemState.COMPLETED
        receipt = json.loads(item.after_state)
    path = Path(receipt["path"])
    assert path.parent == folder
    assert receipt["record_count"] == count
    assert receipt["field_count"] == len(fields)
    assert receipt["signature"]["content_digest"] == hashlib.sha256(path.read_bytes()).hexdigest()
    return path


async def _seed(factory, folder):
    folder.mkdir()
    async with factory.begin() as db:
        root = LibraryRoot(name="Shelf", path=str(folder), enabled=True)
        series = Series(title="Test", sort_title="test", language="English")
        creator = Creator(name="Lee, Sam | Jr.")
        db.add_all([root, series, creator, Series(title="Empty", sort_title="empty")])
        await db.flush()
        issue = Issue(
            series_id=series.id,
            issue_number=1,
            issue_number_text="1A",
            title='Part 1, "Night" | Day',
            status=IssueStatus.OWNED,
            page_count_milli=32500,
        )
        db.add_all([issue, Issue(series_id=series.id, issue_number=2, status=IssueStatus.WANTED)])
        await db.flush()
        db.add(IssueCreator(issue_id=issue.id, creator_id=creator.id, role="writer, artist"))
        await write_labels(db, {(series.id, "genres"): ("Crime",)}, series=True)
        for name in ("primary", "extra", "detached"):
            path = folder / f"{name}.cbz"
            data = name.encode()
            path.write_bytes(data)
            db.add(
                LibraryFile(
                    library_root_id=root.id,
                    file_path=str(path),
                    file_name=path.name,
                    file_size=len(data),
                    file_modified_at=datetime.now(UTC),
                    file_format=FileFormat.CBZ,
                    match_confidence=MatchConfidence.HIGH,
                    file_hash=hashlib.sha256(data).hexdigest(),
                    page_count=len(data),
                    issue_id=issue.id if name == "primary" else None,
                    copy_issue_id=issue.id if name == "extra" else None,
                    storage_mode=LibraryFileStorageMode.MANAGED
                    if name == "primary"
                    else LibraryFileStorageMode.REFERENCED,
                )
            )


async def test_queued_exports_match_estimates_and_preserve_row_boundaries(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    shelf = tmp_path / "library"
    await _seed(factory, shelf)
    folder = tmp_path.resolve() / "exports"
    async with factory() as db:
        counts = await record_counts(db)
    assert counts == {"series": 2, "issues": 2, "owned": 1, "files": 3}
    result = {}
    for scope, count in counts.items():
        fields = []
        for group in field_groups():
            for field in group["fields"]:
                if scope in field["scopes"]:
                    fields.append(field["key"])
                    if field["provenance"]:
                        fields.append(field["key"] + "_source")
        csv_job = await _submit(factory, folder, "csv", scope, fields)
        json_job = await _submit(factory, folder, "json", scope, fields)
        await _queue(factory).dispatch_next()
        flat = await _output(factory, csv_job, folder, count, fields)
        structured = await _output(factory, json_job, folder, count, fields)
        rows = json.loads(structured.read_text(encoding="utf-8"))
        assert len(rows) == count
        with flat.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            assert reader.fieldnames == fields
            for cells, row in zip(reader, rows, strict=True):
                assert list(row) == fields == list(cells)
                for key, value in row.items():
                    if isinstance(value, (list, dict)):
                        assert json.loads(cells[key]) == value
                    else:
                        assert cells[key] == ("" if value is None else str(value))
        result[scope] = rows

    assert [r["series_title"] for r in result["series"]] == ["Test", "Empty"]
    owned, wanted = result["issues"]
    assert result["owned"] == [owned]
    assert owned["issue_number_text"] == "1A" and owned["series_language"] == "en"
    assert owned["issue_title"] == 'Part 1, "Night" | Day'
    assert owned["creators"] == [{"name": "Lee, Sam | Jr.", "roles": ["artist", "writer"]}]
    assert owned["genres"] == ["Crime"] and owned["genres_source"] == "Series"
    assert owned["catalog_page_count"] == "32.5" and owned["file_page_count"] == 7
    assert wanted["digital_cover"] is None and wanted["creators"] == []
    primary, extra, detached = result["files"]
    assert primary == {**owned, "file_link_status": "primary"}
    assert extra["file_link_status"] == "additional_copy" and extra["file_page_count"] == 5
    assert extra["creators"] == owned["creators"] and extra["file_hash"] != owned["file_hash"]
    assert detached["file_link_status"] == "detached" and detached["series_title"] is None
    assert detached["creators"] == [] and detached["digital_cover"] is None
    assert len(list(folder.iterdir())) == 8
    assert {p.name: p.read_bytes() for p in shelf.iterdir()} == {
        f"{name}.cbz": name.encode() for name in ("primary", "extra", "detached")
    }


@pytest.mark.parametrize("fmt", ["csv", "json"])
async def test_cancel_and_failed_write_leave_no_partial_export_or_blocked_queue(
    identity_probe_db, tmp_path, monkeypatch, fmt
):
    _, factory, _ = identity_probe_db
    folder = tmp_path.resolve() / "exports"
    queue = _queue(factory)
    cancelled = await _submit(factory, folder, fmt)
    async with factory.begin() as db:
        await queue.cancel_job(db, cancelled.id)
    failed = await _submit(factory, folder, fmt)
    other = "csv" if fmt == "json" else "json"
    following = await _submit(factory, folder, other)

    def partial_write(records, fields, output_path, **options):
        output_path.write_bytes(b"incomplete")
        raise OSError("No space remaining for export")

    monkeypatch.setattr(export_library, f"export_records_{fmt}", partial_write)
    await queue.dispatch_next()
    async with factory() as db:
        assert (await db.get(UtilityJob, cancelled.id)).state == JobState.CANCELLED
        assert (await db.get(UtilityJob, failed.id)).state == JobState.FAILED
        item = await db.scalar(select(UtilityJobItem).where(UtilityJobItem.job_id == failed.id))
        assert "No space remaining" in item.error_message
    path = await _output(factory, following, folder, 0, ["series_title"])
    assert list(folder.iterdir()) == [path]
    if other == "json":
        assert json.loads(path.read_text(encoding="utf-8")) == []
    else:
        assert path.read_text(encoding="utf-8-sig").splitlines() == ["series_title"]


@pytest.mark.parametrize("fmt", ["csv", "json"])
async def test_rollback_only_removes_the_unchanged_export(identity_probe_db, tmp_path, fmt):
    _, factory, _ = identity_probe_db
    folder = tmp_path.resolve() / "exports"
    queue = _queue(factory)
    jobs = {
        case: await _submit(factory, folder, fmt)
        for case in ("unchanged", "missing", "edited", "replaced", "linked")
    }
    await queue.dispatch_next()
    files = {
        case: await _output(factory, job, folder, 0, ["series_title"]) for case, job in jobs.items()
    }
    assert len(set(files.values())) == len(jobs)
    files["missing"].unlink()
    files["edited"].write_text("User changes")
    # Use the original bytes but a different file identity.
    replacement = tmp_path / "replacement"
    replacement.write_bytes(files["replaced"].read_bytes())
    replacement.replace(files["replaced"])
    alias = tmp_path / "other-copy"
    alias.hardlink_to(files["linked"])
    preserved = {files[key]: files[key].read_bytes() for key in ("edited", "replaced", "linked")}
    async with factory.begin() as db:
        undos = {case: await queue.queue_rollback_job(db, job.id) for case, job in jobs.items()}
    await queue.dispatch_next()
    async with factory() as db:
        for case, job in jobs.items():
            blocked = files[case] in preserved
            parent = await db.get(UtilityJob, job.id)
            undo = await db.get(UtilityJob, undos[case].id)
            assert parent.state == (JobState.COMPLETED if blocked else JobState.ROLLED_BACK)
            assert undo.state == (JobState.FAILED if blocked else JobState.COMPLETED)
    assert {p: p.read_bytes() for p in folder.iterdir()} == preserved
    assert alias.samefile(files["linked"])


class _PowerLoss(BaseException):
    """Skip normal dispatch finalization at a publication boundary."""


@pytest.mark.parametrize("failure", ["checkpoint", "collision"])
async def test_failed_publication_drops_only_its_own_stage(
    identity_probe_db, tmp_path, monkeypatch, failure
):
    from pullbox.utilities import export_output

    _, factory, _ = identity_probe_db
    folder = tmp_path.resolve() / "exports"
    job = await _submit(factory, folder, "csv")
    expected = {}
    if failure == "checkpoint":

        async def fail(*args):
            raise OSError("Cannot save checkpoint")

        monkeypatch.setattr(ExportLibraryExecutor, "_checkpoint", fail)
    else:
        publish = export_output.publish_file_without_overwrite

        def collide(source, target):
            if target.parent == folder:
                expected[target] = b"Another file"
                target.write_bytes(expected[target])
            publish(source, target)

        monkeypatch.setattr(export_output, "publish_file_without_overwrite", collide)

    await _queue(factory).dispatch_next()
    async with factory() as db:
        assert (await db.get(UtilityJob, job.id)).state == JobState.FAILED
    assert set(folder.iterdir()) == set(expected)
    for path, contents in expected.items():
        assert path.read_bytes() == contents


@pytest.mark.parametrize("fmt", ["csv", "json"])
@pytest.mark.parametrize("when", ["before_publish", "after_publish", "before_commit"])
async def test_restart_reuses_original_snapshot_before_receipt_commit(
    identity_probe_db, tmp_path, monkeypatch, fmt, when
):
    from pullbox.utilities import export_output

    _, factory, _ = identity_probe_db
    folder = tmp_path.resolve() / "exports"
    async with factory.begin() as db:
        db.add(Series(title="Original", sort_title="original"))
    job = await _submit(factory, folder, fmt)
    publish = export_output.publish_file_without_overwrite

    def interrupt_publish(source, target):
        if when == "after_publish":
            publish(source, target)
        raise _PowerLoss

    async def interrupt_commit(*args, **kwargs):
        raise _PowerLoss

    with monkeypatch.context() as patch:
        if when == "before_commit":
            patch.setattr(ExportLibraryExecutor, "apply_item_result", interrupt_commit)
        else:
            patch.setattr(export_output, "publish_file_without_overwrite", interrupt_publish)
        with pytest.raises(_PowerLoss):
            await _queue(factory).dispatch_next()
    existing = list(folder.glob(f"*.{fmt}"))
    assert len(existing) == int(when != "before_publish")
    queue = _queue(factory)
    async with factory.begin() as db:
        db.add(Series(title="Later", sort_title="later"))
        assert await queue.recover_interrupted_jobs(db) == 1
        await queue.resume_job(db, job.id)
    await queue.dispatch_next()
    path = await _output(factory, job, folder, 1, ["series_title"])
    assert list(folder.iterdir()) == [path]
    assert not existing or existing == [path]
    assert "Original" in path.read_text() and "Later" not in path.read_text()
    async with factory.begin() as db:
        await queue.queue_rollback_job(db, job.id)
    await queue.dispatch_next()
    assert not list(folder.iterdir())


@pytest.mark.parametrize("change", ["edited", "replaced", "linked", "missing"])
async def test_resume_never_adopts_or_recreates_a_changed_output(
    identity_probe_db, tmp_path, monkeypatch, change
):
    _, factory, _ = identity_probe_db
    folder = tmp_path.resolve() / "exports"
    job = await _submit(factory, folder, "json")

    async def interrupt(*args, **kwargs):
        raise _PowerLoss

    with monkeypatch.context() as patch:
        patch.setattr(ExportLibraryExecutor, "apply_item_result", interrupt)
        with pytest.raises(_PowerLoss):
            await _queue(factory).dispatch_next()
    (path,) = folder.iterdir()
    other = tmp_path / "other"
    if change == "edited":
        path.write_text("User changes")
    elif change == "replaced":
        other.write_bytes(path.read_bytes())
        other.replace(path)
    elif change == "linked":
        other.hardlink_to(path)
    else:
        path.unlink()
    expected = {p: p.read_bytes() for p in folder.iterdir()}
    queue = _queue(factory)
    async with factory.begin() as db:
        assert await queue.recover_interrupted_jobs(db) == 1
        await queue.resume_job(db, job.id)
    await queue.dispatch_next()
    assert {p: p.read_bytes() for p in folder.iterdir()} == expected
    async with factory() as db:
        assert (await db.get(UtilityJob, job.id)).state == JobState.FAILED
        item = await db.scalar(select(UtilityJobItem).where(UtilityJobItem.job_id == job.id))
        assert "review" in item.error_message.lower()


@pytest.mark.parametrize("fmt", ["csv", "json"])
async def test_restart_after_receipt_does_not_publish_again(
    identity_probe_db, tmp_path, monkeypatch, fmt
):
    _, factory, _ = identity_probe_db
    folder = tmp_path.resolve() / "exports"
    job = await _submit(factory, folder, fmt)

    async def interrupt(*args, **kwargs):
        raise _PowerLoss

    with monkeypatch.context() as patch:
        patch.setattr(ExportLibraryExecutor, "after_item_commit", interrupt)
        with pytest.raises(_PowerLoss):
            await _queue(factory).dispatch_next()
    (path,) = folder.iterdir()
    queue = _queue(factory)
    async with factory.begin() as db:
        assert await queue.recover_interrupted_jobs(db) == 1
        assert (await db.get(UtilityJob, job.id)).state == JobState.PAUSED
        await queue.resume_job(db, job.id)
    await queue.dispatch_next()
    assert await _output(factory, job, folder, 0, ["series_title"]) == path
    assert list(folder.iterdir()) == [path]
    async with factory.begin() as db:
        await queue.queue_rollback_job(db, job.id)
    await queue.dispatch_next()
    assert not list(folder.iterdir())
