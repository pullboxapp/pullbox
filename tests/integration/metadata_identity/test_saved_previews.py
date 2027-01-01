"""Saved analysis is reviewable without accessing providers or reconstructing a plan."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.models import Issue, Series
from pullbox.models.library import FileFormat, LibraryFile, LibraryRoot
from pullbox.models.publication import PublicationClassification
from pullbox.services import enrichment_jobs
from pullbox.services import publication_previews as saved
from pullbox.services import publication_reconciliation as review
from pullbox.utilities.executors.metadata_enrichment import EnrichmentExecutor
from pullbox.utilities.job_outcomes import result_url
from pullbox.utilities.job_queue import JobQueueManager
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from tests.integration.metadata_identity.test_publication_reconciliation import seed

pytestmark = pytest.mark.asyncio


def queue(factory):
    manager = JobQueueManager(factory)
    manager.register_executor(JobType.METADATA_ENRICHMENT, EnrichmentExecutor)
    return manager


async def start(factory, extra=0):
    async with factory.begin() as db:
        series, _, _ = await seed(db)
        db.add_all(Series(title=f"Extra {n:03}", sort_title=f"Extra {n:03}") for n in range(extra))
        job = await saved.enqueue(db, 41, "Operator", "")
        assert job.state == JobState.QUEUED
        assert (
            result_url(job)
            == f"/utilities/reconcile-metadata?publication_run={job.id}#publication-preview"
        )
        return job.id, series.id


async def test_persisted_pages_are_bounded_owned_and_never_reanalyzed(
    identity_probe_db, monkeypatch
):
    factory = identity_probe_db[1]
    job_id, sid = await start(factory, 21)
    grouped = AsyncMock(wraps=review._groups)
    monkeypatch.setattr(review, "_groups", grouped)
    await queue(factory).dispatch_next()
    assert [len(call.args[1]) for call in grouped.await_args_list] == [20, 2]
    monkeypatch.setattr(
        review, "_groups", AsyncMock(side_effect=AssertionError("repeated analysis"))
    )
    async with factory() as db:
        assert await enrichment_jobs.owned_job(db, job_id, 41) is None
        assert not (await enrichment_jobs.run_history(db, 41, "all", 1))["rows"]
        assert (await saved.latest(db, 41)).id == job_id
        assert await saved.latest(db, 42) is None
        with pytest.raises(ValueError):
            await saved.open_page(db, 42, job_id)
        first = await saved.open_page(db, 41, job_id)
        assert first.plan.total == 22 and len(first.plan.groups) == 20
        assert first.plan.groups[0].series.id == sid
        last = await saved.open_page(db, 41, job_id, page=2)
        assert len(last.plan.groups) == 2
        reverse = await saved.open_page(db, 41, job_id, order="desc")
        assert reverse.plan.groups[0] == last.plan.groups[-1]
        ready = await saved.open_page(db, 41, job_id, result="ready")
        assert ready.plan.total == 1 and ready.token


async def test_selection_is_bound_to_saved_evidence_and_checked_again_before_apply(
    identity_probe_db,
):
    factory = identity_probe_db[1]
    job_id, sid = await start(factory, 1)
    await queue(factory).dispatch_next()
    async with factory() as db:
        view = await saved.open_page(db, 41, job_id)
        code = f"series:{sid}:publication_type"
        assert code in view.plan.ready_codes
    for selected in ([], [code, code], ["series:999:binding"]):
        with pytest.raises(ValueError):
            async with factory.begin() as db:
                await saved.apply(db, 41, job_id, view.token, selected)
    async with factory.begin() as db:
        series = await db.get(Series, sid)
        series.title = "A different title"
    with pytest.raises(ValueError):
        async with factory.begin() as db:
            await saved.apply(db, 41, job_id, view.token, [code])
    async with factory.begin() as db:
        assert not await db.scalar(select(PublicationClassification))
        (await db.get(Series, sid)).title = "A Collection"
    async with factory.begin() as db:
        assert await saved.apply(db, 41, job_id, view.token, [code]) == 1
    async with factory() as db:
        current = await saved.open_page(db, 41, job_id)
        assert not current.token and sid in current.applied
        assert await db.scalar(select(PublicationClassification))
        with pytest.raises(ValueError):
            await saved.apply(db, 41, job_id, view.token, [code])


async def test_interruption_resumes_only_unfinished_targets_and_never_applies_partial_results(
    identity_probe_db, monkeypatch
):
    factory = identity_probe_db[1]
    job_id, _ = await start(factory, 24)
    manager = queue(factory)
    reached = asyncio.Event()
    release = asyncio.Event()
    original = review._groups

    async def held(*args, **kwargs):
        reached.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(review, "_groups", held)
    task = asyncio.create_task(manager.dispatch_next())
    try:
        await asyncio.wait_for(reached.wait(), 3)
        async with factory.begin() as db:
            await manager.pause_job(db, job_id)
    finally:
        release.set()
        await task
    async with factory.begin() as db:
        job = await db.get(UtilityJob, job_id)
        assert job.state == JobState.PAUSED
        assert not (await saved.open_page(db, 41, job_id)).token
        items = list(
            await db.scalars(
                select(UtilityJobItem)
                .where(UtilityJobItem.job_id == job_id)
                .order_by(UtilityJobItem.item_index)
            )
        )
        assert items[0].state == ItemState.COMPLETED and items[-1].state == ItemState.PENDING
        first = items[0].completed_at
        job.state = JobState.RUNNING
        items[-1].state = ItemState.IN_PROGRESS
    restarted = queue(factory)
    async with factory.begin() as db:
        assert await restarted.recover_interrupted_jobs(db) == 1
    async with factory.begin() as db:
        await restarted.resume_job(db, job_id)
    await restarted.dispatch_next()
    async with factory() as db:
        assert (await db.get(UtilityJobItem, items[0].id)).completed_at == first
        assert (await saved.open_page(db, 41, job_id)).token


async def test_deleted_checkpoint_blocks_even_a_filtered_selection(identity_probe_db):
    factory = identity_probe_db[1]
    job_id, sid = await start(factory, 1)
    await queue(factory).dispatch_next()
    async with factory.begin() as db:
        view = await saved.open_page(db, 41, job_id, result="ready")
        missing = await db.scalar(
            select(UtilityJobItem).where(
                UtilityJobItem.job_id == job_id, UtilityJobItem.item_index == 1
            )
        )
        await db.delete(missing)
    with pytest.raises(ValueError):
        async with factory.begin() as db:
            await saved.apply(
                db, 41, job_id, view.token, [f"series:{sid}:publication_type"], result="ready"
            )


async def test_cancelled_analysis_is_never_a_saved_approval(identity_probe_db):
    factory = identity_probe_db[1]
    job_id, _ = await start(factory)
    manager = queue(factory)
    async with factory.begin() as db:
        await manager.cancel_job(db, job_id)
    await manager.dispatch_next()
    async with factory() as db:
        view = await saved.open_page(db, 41, job_id)
        assert view.snapshot.job.state == JobState.CANCELLED
        assert not view.token and not view.plan.groups


async def test_applied_series_keeps_independent_review_evidence(identity_probe_db, monkeypatch):
    factory = identity_probe_db[1]
    job_id, sid = await start(factory)
    original = review._groups

    async def with_conflict(*args, **kwargs):
        (group,) = await original(*args, **kwargs)
        (issue,) = group.issues
        return [replace(group, issues=(replace(issue, reason="Check this edition"),))]

    monkeypatch.setattr(review, "_groups", with_conflict)
    await queue(factory).dispatch_next()
    async with factory.begin() as db:
        view = await saved.open_page(db, 41, job_id, result="review")
        await saved.apply(
            db, 41, job_id, view.token, [f"series:{sid}:publication_type"], result="review"
        )
    async with factory() as db:
        updated = await saved.open_page(db, 41, job_id, result="review")
        assert updated.plan.total == 1
        assert updated.plan.groups == view.plan.groups
        assert not updated.token


async def test_registered_file_replacement_invalidates_saved_selection(identity_probe_db, tmp_path):
    factory = identity_probe_db[1]
    job_id, sid = await start(factory)
    async with factory.begin() as db:
        root = LibraryRoot(name="Library", path=str(tmp_path))
        issue = await db.scalar(select(Issue).where(Issue.series_id == sid))
        book = LibraryFile(
            library_root=root,
            issue_id=issue.id,
            file_path=str(tmp_path / "book.cbz"),
            file_name="book.cbz",
            file_format=FileFormat.CBZ,
            file_hash="a" * 64,
            file_size=320,
            file_modified_at=datetime.now(UTC),
        )
        db.add(book)
    await queue(factory).dispatch_next()
    async with factory.begin() as db:
        view = await saved.open_page(db, 41, job_id)
        (await db.get(LibraryFile, book.id)).file_hash = "b" * 64
    with pytest.raises(ValueError):
        async with factory.begin() as db:
            await saved.apply(db, 41, job_id, view.token, [f"series:{sid}:publication_type"])
    async with factory() as db:
        assert not await db.scalar(select(PublicationClassification))
        assert not (await saved.open_page(db, 41, job_id)).applied
