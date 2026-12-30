"""Sweep coordination contracts; real source/cadence coverage lives in metadata_identity."""

import asyncio
import contextlib
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import MetadataSeriesRetry, Series
from pullbox.schemas.metadata_sources import SourceOutcome, SourceStatus
from pullbox.services.metadata_scheduled_refresh import ScheduledSeriesRefresh
from pullbox.services.metadata_series_refresh import SeriesRefreshError
from pullbox.tasks import metadata_task
from pullbox.tasks.metadata_sweep_state import MetadataSweep, load_sweep, save_sweep
from tests.sqlite_schema import create_test_schema

_MOD = "pullbox.tasks.metadata_task"


@pytest.fixture
async def restore_db_factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'restore.db'}")
    async with engine.begin() as conn:
        await create_test_schema(conn)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _create_series(factory, *, comicvine_id):
    async with factory.begin() as session:
        series = Series(
            comicvine_id=comicvine_id, title="Example", sort_title="Example", monitored=True
        )
        session.add(series)
        await session.flush()
        return series.id


def _make_scheduler():
    return MagicMock()


def _make_metadata_svc(_unused):
    return AsyncMock()


@contextlib.contextmanager
def _sync_patches(factory, service, scheduler, *, search=False):
    async def refresh(session, series_id, *, registry, locg):
        await service.refresh_series(session, series_id)
        return ScheduledSeriesRefresh(int(search), search, None, Path("/unused-test-covers"))

    async def daily(session, series_id, *, refresh_days, registry, locg):
        await service.fetch_series(session, series_id)
        return ScheduledSeriesRefresh(int(search), search, None, Path("/unused-test-covers"))

    with (
        patch(f"{_MOD}.get_session_factory", return_value=factory),
        patch(
            f"{_MOD}.scheduled_series_eligibility",
            AsyncMock(return_value=Series.comicvine_id.isnot(None)),
        ),
        patch(f"{_MOD}.refresh_scheduled_series", side_effect=refresh),
        patch(f"{_MOD}.sync_scheduled_issue_catalog", side_effect=daily),
        patch(f"{_MOD}.get_scheduler", return_value=scheduler),
        patch("pullbox.tasks.metadata_sweep_state.get_scheduler", return_value=scheduler),
    ):
        yield


@pytest.mark.parametrize("task_id", ["sync_new_issues", "refresh_metadata"])
async def test_restore_holds_historical_batches_without_starting_provider_requests(
    restore_db_factory, tmp_path, monkeypatch, task_id
):
    from pullbox.services import restore_recovery_service as service

    for identifier in (91001, 91002, 91003):
        await _create_series(restore_db_factory, comicvine_id=identifier)
    async with restore_db_factory.begin() as session:
        await save_sweep(session, task_id, MetadataSweep(cursor=2, upper_bound=3, active=True))
    monkeypatch.setattr("pullbox.database.get_session_factory", lambda: restore_db_factory)
    svc = _make_metadata_svc([])
    service.mark_restore_recovery_pending("restore.zip", data_dir=tmp_path)
    with _sync_patches(restore_db_factory, svc, _make_scheduler()):
        await service.prepare_restore_recovery(restore_db_factory, data_dir=tmp_path)
        report = await service.run_restore_recovery_if_pending(data_dir=tmp_path)
        assert report["held"]["continuations"] == 1
        async with restore_db_factory() as db:
            state = await load_sweep(db, task_id)
            assert not state.active and state.cursor == 2
        assert not svc.mock_calls
        # A subsequent normal sweep starts from the beginning, not the old checkpoint.
        monkeypatch.setattr(metadata_task, "_METADATA_BATCH_SIZE", 2)
        await getattr(metadata_task, task_id)()
        await getattr(metadata_task, task_id)()
        calls = svc.fetch_series if task_id == "sync_new_issues" else svc.refresh_series
        assert calls.await_count == 3


@pytest.mark.parametrize("task_id", ["sync_new_issues", "refresh_metadata"])
async def test_no_eligible_source_stops_an_active_continuation(restore_db_factory, task_id):
    async with restore_db_factory.begin() as session:
        await save_sweep(
            session, task_id, MetadataSweep(cursor=1, upper_bound=3, retry_at=100, active=True)
        )
    scheduler = _make_scheduler()
    service = _make_metadata_svc([])
    with _sync_patches(restore_db_factory, service, scheduler):
        result = await getattr(metadata_task, task_id)()
    assert result.status == "completed"
    async with restore_db_factory() as session:
        state = await load_sweep(session, task_id)
        assert not state.active and state.retry_at == 0
    scheduler.clear_task_continuation.assert_called_once_with(task_id)
    service.fetch_series.assert_not_awaited()
    service.refresh_series.assert_not_awaited()


@pytest.mark.parametrize("task_id", ["sync_new_issues", "refresh_metadata"])
async def test_interrupted_sweep_restarts_at_first_uncommitted_series(restore_db_factory, task_id):
    factory = restore_db_factory
    ids = [await _create_series(factory, comicvine_id=i) for i in (91001, 91002, 91003)]
    service = _make_metadata_svc([])
    operation = service.fetch_series if task_id == "sync_new_issues" else service.refresh_series
    blocked = asyncio.Event()

    async def fetch(session, series_id):
        if series_id == ids[1]:
            blocked.set()
            await asyncio.Event().wait()

    operation.side_effect = fetch
    with _sync_patches(factory, service, _make_scheduler()):
        task = asyncio.create_task(getattr(metadata_task, task_id)())
        try:
            await asyncio.wait_for(blocked.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            operation.side_effect = None
            await getattr(metadata_task, task_id)()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert [call.args[1] for call in operation.await_args_list] == [ids[0], ids[1], ids[1], ids[2]]


@pytest.mark.parametrize("task_id", ["sync_new_issues", "refresh_metadata"])
async def test_bounded_sweep_keeps_initial_upper_bound_and_commits_searches(
    restore_db_factory, monkeypatch, task_id
):
    factory = restore_db_factory
    ids = [await _create_series(factory, comicvine_id=i) for i in (91001, 91002, 91003)]
    service = _make_metadata_svc([])
    operation = service.fetch_series if task_id == "sync_new_issues" else service.refresh_series
    scheduler = _make_scheduler()
    monkeypatch.setattr(metadata_task, "_METADATA_BATCH_SIZE", 2)
    with _sync_patches(factory, service, scheduler, search=True):
        assert (await getattr(metadata_task, task_id)()).status == "waiting"
        assert operation.await_count == 2
        async with factory() as session:
            state = await load_sweep(session, task_id)
            assert state.cursor == ids[1] and state.upper_bound == ids[-1]
        later = await _create_series(factory, comicvine_id=91004)
        assert (await getattr(metadata_task, task_id)()).status == "completed"
        assert [call.args[1] for call in operation.await_args_list] == ids
        assert later not in ids
    assert [call.kwargs["args"][0] for call in scheduler._scheduler.add_job.call_args_list] == ids


@pytest.mark.parametrize("task_id", ["sync_new_issues", "refresh_metadata"])
async def test_unavailable_local_catalog_needs_review_not_a_retry_loop(restore_db_factory, task_id):
    from pullbox.services.scheduled_task_details import add_task_details

    factory = restore_db_factory
    sid = await _create_series(factory, comicvine_id=123)
    svc = _make_metadata_svc([])
    operation = svc.fetch_series if task_id == "sync_new_issues" else svc.refresh_series
    operation.side_effect = SeriesRefreshError(
        "Catalog unavailable",
        outcomes=(SourceOutcome(source=MetadataSource.GCD_LOCAL, status=SourceStatus.UNAVAILABLE),),
    )
    with _sync_patches(factory, svc, _make_scheduler()):
        result = await getattr(metadata_task, task_id)()
    assert result.status == "review"
    async with factory() as db:
        assert await db.scalar(select(MetadataSeriesRetry)) is None
        task = {"task_id": task_id}
        await add_task_details(db, [task])
        assert task["exceptions"] == [
            {
                "title": "Example",
                "url": f"/series/{sid}",
                "reason": "Check the GCD Local catalog in Metadata settings.",
            }
        ]


@pytest.mark.parametrize("task_id", ["sync_new_issues", "refresh_metadata"])
async def test_provider_retry_retains_cursor_and_survives_restart(restore_db_factory, task_id):
    factory = restore_db_factory
    series_id = await _create_series(factory, comicvine_id=91001)
    service = _make_metadata_svc([])
    operation = service.fetch_series if task_id == "sync_new_issues" else service.refresh_series
    operation.side_effect = SeriesRefreshError(
        "Source unavailable",
        outcomes=(
            SourceOutcome(
                source=MetadataSource.METRON_API,
                status=SourceStatus.RATE_LIMITED,
                retry_after_seconds=720,
            ),
        ),
    )
    scheduler = _make_scheduler()
    with _sync_patches(factory, service, scheduler):
        assert (await getattr(metadata_task, task_id)()).status == "waiting"
        assert (await getattr(metadata_task, task_id)()).status == "waiting"
    operation.assert_awaited_once()
    async with factory() as session:
        state = await load_sweep(session, task_id)
        assert state.cursor == series_id and state.active and state.retry_at > 0
        retry = await session.scalar(select(MetadataSeriesRetry))
        assert retry.source == MetadataSource.METRON_API.value
        assert retry.retry_at.timestamp() == state.retry_at
    scheduler._scheduler.add_job.assert_not_called()


@pytest.mark.parametrize("task_id", ["sync_new_issues", "refresh_metadata"])
async def test_structural_failure_rolls_back_one_series_and_continues(restore_db_factory, task_id):
    factory = restore_db_factory
    ids = [await _create_series(factory, comicvine_id=i) for i in (91001, 91002)]
    service = _make_metadata_svc([])
    operation = service.fetch_series if task_id == "sync_new_issues" else service.refresh_series

    async def fetch(session, series_id):
        series = await session.get(Series, series_id)
        series.description = "New metadata"
        if series_id == ids[0]:
            await session.flush()
            raise SeriesRefreshError("Identity needs review")

    operation.side_effect = fetch
    scheduler = _make_scheduler()
    with _sync_patches(factory, service, scheduler, search=True):
        assert (await getattr(metadata_task, task_id)()).status == "partial"
    async with factory() as session:
        assert (await session.get(Series, ids[0])).description is None
        assert (await session.get(Series, ids[1])).description == "New metadata"
    scheduler._scheduler.add_job.assert_called_once()
    assert scheduler._scheduler.add_job.call_args.kwargs["args"] == [ids[1]]


async def test_sweep_preserves_first_batch_failure_and_elapsed_time(
    restore_db_factory, monkeypatch
):
    factory = restore_db_factory
    first, _ = [await _create_series(factory, comicvine_id=i) for i in (1, 2)]
    svc = _make_metadata_svc([])
    svc.refresh_series.side_effect = [RuntimeError("private input"), None]
    monkeypatch.setattr(metadata_task, "_METADATA_BATCH_SIZE", 1)
    with _sync_patches(factory, svc, _make_scheduler()):
        assert (await metadata_task.refresh_metadata()).status == "waiting"
        async with factory.begin() as db:
            state = await load_sweep(db, "refresh_metadata")
            state.started_at -= 75
            await save_sweep(db, "refresh_metadata", state)
        result = await metadata_task.refresh_metadata()
    assert result.status == "partial"
    assert result.duration_seconds >= 75
    async with factory() as db:
        state = await load_sweep(db, "refresh_metadata")
        assert state.checked == 2 and state.failed == 1 and state.batches == 2
        assert state.exceptions[0].series_id == first
        assert "private input" not in repr(state)
