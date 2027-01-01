"""Separate approval for managed file projections, using only disposable libraries."""

import hashlib
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile, LibraryRoot, Series
from pullbox.services import library_sync as sync
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.utilities.executors.file_metadata import FileMetadataExecutor
from pullbox.utilities.job_outcomes import result_url
from pullbox.utilities.models import JobType, UtilityJob, UtilityJobItem
from tests.integration.metadata_identity.test_archive_metadata_publication import seed_archive
from tests.integration.metadata_identity.test_metadata_conflicts import analyze, decide
from tests.integration.metadata_identity.test_saved_previews import queue

pytestmark = pytest.mark.asyncio


def manager(factory):
    jobs = queue(factory)
    jobs.register_executor(JobType.FILE_METADATA, FileMetadataExecutor)
    return jobs


async def library(factory, tmp_path, *, conflict=False):
    folder = tmp_path / "Sample"
    folder.mkdir()
    data = (
        "<ComicInfo><Number>50-X</Number>"
        + ("<Summary>File version</Summary>" if conflict else "")
        + "</ComicInfo>"
    )
    path, fid = await seed_archive(factory, folder, comicinfo=data)
    async with factory.begin() as db:
        file = await db.get(LibraryFile, fid)
        file.file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        issue = await db.get(Issue, file.issue_id)
        parent = await db.get(Series, issue.series_id)
        root = await db.get(LibraryRoot, file.library_root_id)
        root.path = str(tmp_path)
        parent.path = str(path.parent)
        parent.library_root_id = root.id
        issue.description = "Saved summary"
        return path, parent.id, issue.id


async def preview(factory, **kwargs):
    async with factory.begin() as db:
        job = await sync.enqueue(db, 41, "Operator", **kwargs)
        run = job.id
        assert result_url(job) == f"/utilities/synchronize-metadata?run={run}"
    await manager(factory).dispatch_next()
    async with factory() as db:
        view = await sync.open_page(db, 41, run)
        assert view.digest, view.job.state
        return run, view.confirmation(), {row["target"]: row for row in sync.receipts(view)}


async def submit(factory, run, token, selected, owner=41):
    async with factory.begin() as db:
        job = await sync.queue_writes(db, owner, "Operator", run, token, selected)
        return job.id


@pytest.mark.parametrize("dest", ["comic", "series", "both"])
async def test_explicit_selection_projects_without_accepting_metadata(
    identity_probe_db, tmp_path, dest
):
    factory = identity_probe_db[1]
    path, sid, iid = await library(factory, tmp_path)
    sidecar = path.parent / "series.json"
    before = path.read_bytes()
    run, token, rows = await preview(factory)
    assert set(rows) == {-sid, iid}
    assert all(r["ready"] for r in rows.values()), [(t, r["reason"]) for t, r in rows.items()]
    assert not sidecar.exists() and path.read_bytes() == before
    selected = ([str(iid)] if dest != "series" else []) + ([str(-sid)] if dest != "comic" else [])
    for invalid in ([], ["999"], selected + selected):
        with pytest.raises(ValueError):
            await submit(factory, run, token, invalid)
    with pytest.raises(ValueError):
        await submit(factory, run, token, selected, owner=42)
    write = await submit(factory, run, token, selected)
    with pytest.raises(ValueError):
        await submit(factory, run, token, selected)
    assert path.read_bytes() == before and not sidecar.exists()
    await manager(factory).dispatch_next()
    async with factory() as db:
        job = await db.get(UtilityJob, write)
        items = (
            await db.scalars(select(UtilityJobItem).where(UtilityJobItem.job_id == write))
        ).all()
        assert job.completed_items == len(selected), [
            (i.error_message, i.after_state) for i in items
        ]
        member = (await issue_editor_state(db, iid)).issues[0]
        assert member.baseline is None and member.values.description == "Saved summary"
        file = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
        assert file.file_hash == hashlib.sha256(path.read_bytes()).hexdigest()
        if dest != "series":
            assert file.page_count == 1
    if dest == "comic":
        assert not sidecar.exists()
    else:
        assert "Example" in sidecar.read_text()
    if dest == "series":
        assert path.read_bytes() == before
    else:
        with ZipFile(path) as comic:
            assert comic.read("page.jpg") == b"page bytes"
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                assert b"Saved summary" in comic.read(name)
    _, _, next_rows = await preview(factory)
    assert all(next_rows[int(t)]["current"] for t in selected), next_rows


async def test_conflict_requires_exact_reconcile_decision_and_a_new_approval(
    identity_probe_db, tmp_path
):
    factory = identity_probe_db[1]
    path, _, iid = await library(factory, tmp_path, conflict=True)
    before = path.read_bytes()
    run, token, rows = await preview(factory)
    assert rows[iid]["review"] and not rows[iid]["ready"]
    with pytest.raises(ValueError):
        await submit(factory, run, token, [str(iid)])
    review, proof, _ = await analyze(factory)
    await decide(factory, review, proof, [f"{iid}:issue.description:library"])
    run, token, rows = await preview(factory, reconcile_run=review)
    assert set(rows) == {iid}
    assert rows[iid]["ready"], rows[iid]
    assert path.read_bytes() == before
    write = await submit(factory, run, token, [str(iid)])
    await manager(factory).dispatch_next()
    async with factory() as db:
        assert (await db.get(UtilityJob, write)).completed_items == 1
        member = (await issue_editor_state(db, iid)).issues[0]
        assert member.baseline_revision == 1
        assert next(o for o in member.baseline.origins if o.field == "description").user_override
    with ZipFile(path) as comic:
        assert b"Saved summary" in comic.read("ComicInfo.xml")
    assert not (path.parent / "series.json").exists()


@pytest.mark.parametrize("change", ["checksum", "metadata", "file", "sidecar", "ambiguous"])
async def test_worker_refuses_stale_approval(identity_probe_db, tmp_path, change):
    factory = identity_probe_db[1]
    path, sid, iid = await library(factory, tmp_path)
    run, token, _ = await preview(factory)
    target = -sid if change == "sidecar" else iid
    writer = await submit(factory, run, token, [str(target)])
    sidecar = path.parent / "series.json"
    async with factory.begin() as db:
        if change == "metadata":
            (await db.get(Issue, iid)).description = "Later edit"
        elif change == "ambiguous":
            file = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
            db.add(
                LibraryFile(
                    file_path=str(tmp_path / "different.cbz"),
                    file_name="different.cbz",
                    file_size=file.file_size,
                    file_format=file.file_format,
                    file_modified_at=file.file_modified_at,
                    issue_id=iid,
                    library_root_id=file.library_root_id,
                )
            )
        elif change == "checksum":
            file = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
            file.file_hash = "b" * 64
        elif change == "file":
            path.rename(path.with_suffix(".old"))
            path.write_bytes(b"replacement")
        else:
            sidecar.write_bytes(b'{"name":"external edit"}')
    expected = path.read_bytes()
    await manager(factory).dispatch_next()
    async with factory() as db:
        job = await db.get(UtilityJob, writer)
        assert job.completed_items == 0
        assert (job.skipped_items or 0) + (job.failed_items or 0) == 1
        assert (await db.get(Issue, iid)).description == (
            "Later edit" if change == "metadata" else "Saved summary"
        )
    assert path.read_bytes() == expected
    if change == "sidecar":
        assert sidecar.read_bytes() == b'{"name":"external edit"}'
    else:
        assert not sidecar.exists()


async def test_cancelled_queue_does_not_write(identity_probe_db, tmp_path):
    factory = identity_probe_db[1]
    path, sid, iid = await library(factory, tmp_path)
    before = path.read_bytes()
    run, token, rows = await preview(factory, destination="comics")
    assert set(rows) == {iid}
    with pytest.raises(ValueError):
        await submit(factory, run, token, [str(-sid)])
    writer = await submit(factory, run, token, [str(iid)])
    jobs = manager(factory)
    async with factory.begin() as db:
        await jobs.cancel_job(db, writer)
    await jobs.dispatch_next()
    assert path.read_bytes() == before
    assert not (path.parent / "series.json").exists()


async def test_unregistered_checksum_and_reference_ownership_are_not_writable(
    identity_probe_db, tmp_path
):
    from pullbox.models.library import LibraryFileStorageMode

    factory = identity_probe_db[1]
    path, _, iid = await library(factory, tmp_path)
    async with factory.begin() as db:
        file = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
        file.file_hash = None
    _, _, rows = await preview(factory)
    assert rows[iid]["review"] and "checksum" in rows[iid]["reason"]
    async with factory.begin() as db:
        file = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
        file.storage_mode = next(
            m for m in LibraryFileStorageMode if m != LibraryFileStorageMode.MANAGED
        )
    async with factory() as db:
        executor = sync.SyncExecutor()
        executor._destination = "both"
        assert not list(await executor.targets(db, "Example"))
    assert not (path.parent / "series.json").exists()


async def test_concurrent_submissions_consume_each_receipt_once(identity_probe_db, tmp_path):
    import asyncio

    factory = identity_probe_db[1]
    _, sid, _ = await library(factory, tmp_path)
    run, token, _ = await preview(factory)
    responses = await asyncio.gather(
        *(submit(factory, run, token, [str(-sid)]) for _ in range(2)), return_exceptions=True
    )
    assert sum(isinstance(response, ValueError) for response in responses) == 1, responses
    async with factory() as db:
        job = (
            await db.scalars(select(UtilityJob).where(UtilityJob.job_type == JobType.FILE_METADATA))
        ).one()
        assert job.id in responses
        assert result_url(job) == f"/utilities/synchronize-metadata?run={run}&result=applied"


async def test_recovery_after_replacement_never_accepts_metadata(
    identity_probe_db, tmp_path, monkeypatch
):
    from pullbox.services import issue_file_metadata as files

    factory = identity_probe_db[1]
    path, _, iid = await library(factory, tmp_path)
    run, token, _ = await preview(factory)
    writer = await submit(factory, run, token, [str(iid)])
    original = files.finalize_archive_publication
    attempts = []

    async def interrupted(session, receipt, inspection):
        attempts.append(receipt.plan.projection_only)
        if len(attempts) == 1:
            raise OSError("interrupted before accounting")
        return await original(session, receipt, inspection)

    monkeypatch.setattr(files, "finalize_archive_publication", interrupted)
    await manager(factory).dispatch_next()
    assert attempts == [True, True]
    async with factory() as db:
        assert (await db.get(UtilityJob, writer)).completed_items == 1
        member = (await issue_editor_state(db, iid)).issues[0]
        assert member.baseline is None and member.values.description == "Saved summary"
        file = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
        assert file.file_hash == hashlib.sha256(path.read_bytes()).hexdigest()


async def test_refresh_handoff_excludes_skipped_parent_and_unrelated_issues(
    identity_probe_db, tmp_path
):
    import json

    from pullbox.utilities.models import ItemState, JobState

    factory = identity_probe_db[1]
    path, sid, iid = await library(factory, tmp_path)
    original = path.read_bytes()
    async with factory.begin() as db:
        targets = [iid] + [iid + i for i in range(1, 10)] + [0]
        source = await manager(factory).create_job(
            db,
            JobType.METADATA_ENRICHMENT,
            "Refresh",
            {
                "mode": "apply",
                "owner": 41,
                "series_id": sid,
                "targets": [{"id": i} for i in targets],
            },
            "Operator",
        )
        source.state = JobState.COMPLETED
        source.total_items = 11
        source.completed_items = 10
        source.skipped_items = 1
        for index, target in enumerate(targets):
            db.add(
                UtilityJobItem(
                    id=f"receipt{index}",
                    job_id=source.id,
                    item_index=index,
                    operation="apply",
                    state=ItemState.COMPLETED if target else ItemState.SKIPPED,
                    after_state=json.dumps({"target": target}),
                )
            )
        key = source.id
    run, token, rows = await preview(factory, refresh_run=key)
    assert set(rows) == set(targets[:-1]) and rows[iid]["ready"]
    assert all(row["review"] for pk, row in rows.items() if pk != iid)
    with pytest.raises(ValueError):
        await submit(factory, run, token, [str(-sid)])
    assert path.read_bytes() == original
