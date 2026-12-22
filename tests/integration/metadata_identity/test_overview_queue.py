"""LOCG Overview discovery never applies metadata and can survive interruption."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.models import Issue, LocgEditionParent, Series, User
from pullbox.models.metadata_identity import SeriesExternalIdentity, SeriesProviderObservation
from pullbox.models.series import SeriesType
from pullbox.providers.metadata.locg import (
    CatalogIssue,
    CatalogSelection,
    Publication,
    SeriesHit,
    SeriesOverview,
)
from pullbox.services import locg_overviews as overview
from pullbox.services.locg_series_add import record_edition_identity
from pullbox.utilities.models import UtilityJob


async def seed(factory, number, slug="title", *, edition=False):
    async with factory.begin() as db:
        book = Series(
            title="Example",
            sort_title="example",
            series_type=SeriesType.OMNIBUS if edition else SeriesType.STANDARD,
        )
        db.add(book)
        await db.flush()
        if edition:
            user = User(username=f"user{number}", password_hash="unused")
            issue = Issue(series_id=book.id, issue_number=1, issue_number_text="1")
            db.add_all([user, issue])
            await db.flush()
            selection = CatalogSelection(
                SeriesHit(id=70, title="Monthly", slug=slug),
                (CatalogIssue(number, 50, "50-X"),),
                "a" * 64,
                Publication(id=number, title="Example Omnibus HC", slug="example-omnibus-hc"),
            )
            await record_edition_identity(db, issue, selection, user.id)
        else:
            db.add(
                SeriesExternalIdentity(
                    series_id=book.id,
                    identity_namespace="locg",
                    external_id=str(number),
                    evidence_kind="user_selection",
                    verification_state="verified",
                    resource_url=f"https://leagueofcomicgeeks.com/comics/series/{number}/{slug}"
                    if slug
                    else None,
                )
            )
        return book.id


@pytest.fixture
def reader(monkeypatch):
    monkeypatch.setattr(overview, "locg_enabled", lambda: True)

    async def read(title, external_id, *, remote, revalidate, slug):
        assert remote and not revalidate and slug == "title"
        return datetime.now(UTC), SeriesHit(
            id=int(external_id),
            title="Parent",
            overview=SeriesOverview(genres="Crime", year_end=2025),
        )

    return SimpleNamespace(store=None, editor_series=AsyncMock(side_effect=read))


async def start(factory, worker):
    async with factory() as db:
        preview = await overview.plan(db)
    return await worker.enqueue(preview.token, "operator")


async def test_grouped_edition_cache_and_restart(identity_probe_db, reader):
    _, factory, _ = identity_probe_db
    for number in (71, 72):
        await seed(factory, number, edition=True)
    await seed(factory, 73)
    await seed(factory, 74, None)
    worker = overview.OverviewQueue(factory, reader)
    async with factory() as db:
        preview = await overview.plan(db)
        assert len(preview.pending) == 2 and len(preview.unresolved) == 1
    with pytest.raises(ValueError):
        await worker.enqueue("stale", "operator")
    key = await worker.enqueue(preview.token, "operator")
    await worker.tick()
    await worker.control(key, "pause")
    worker = overview.OverviewQueue(factory, reader)
    assert await worker.tick() is None
    assert reader.editor_series.await_count == 1
    await worker.control(key, "resume")
    await worker.tick()
    assert reader.editor_series.await_count == 2
    async with factory() as db:
        job = await db.get(UtilityJob, key)
        assert job.state == "COMPLETED" and job.completed_items == 2
        assert (
            list(await db.scalars(select(LocgEditionParent.overview))) == [{"genres": "Crime"}] * 2
        )
        assert set(await db.scalars(select(Series.title))) == {"Example"}
        assert not (await overview.plan(db)).pending
    await seed(factory, 75, edition=True)
    reader.store = SimpleNamespace(
        diagnostics=AsyncMock(side_effect=AssertionError("unnecessary request"))
    )
    await start(factory, worker)
    await worker.tick()
    assert reader.editor_series.await_count == 2
    async with factory() as db:
        assert not (await overview.plan(db)).pending


async def test_wait_hold_and_stale_link(identity_probe_db, reader):
    _, factory, _ = identity_probe_db
    await seed(factory, 70)
    limits = SimpleNamespace(hold=None, next_available=datetime.now(UTC) + timedelta(minutes=10))
    reader.store = SimpleNamespace(
        diagnostics=AsyncMock(return_value=limits), now=lambda: datetime.now(UTC)
    )
    worker = overview.OverviewQueue(factory, reader)
    key = await start(factory, worker)
    assert await worker.tick() > 500
    limits.hold = "manual"
    await worker.tick()
    async with factory() as db:
        assert (await db.get(UtilityJob, key)).state == "PAUSED"
    reader.editor_series.assert_not_awaited()
    limits.hold = limits.next_available = None
    await worker.control(key, "resume")

    async def unlink(*args, **kwargs):
        async with factory.begin() as db:
            link = await db.scalar(select(SeriesExternalIdentity))
            link.revision += 1
        return datetime.now(UTC), SeriesHit(
            id=70, title="Parent", overview=SeriesOverview(genres="Crime")
        )

    reader.editor_series.side_effect = unlink
    await worker.tick()
    async with factory() as db:
        assert not await db.scalar(select(SeriesProviderObservation))
        assert (await db.get(UtilityJob, key)).skipped_items == 1
    key = await start(factory, worker)
    await worker.control(key, "cancel")
    assert await worker.tick() is None
    reader.editor_series.assert_awaited_once()


async def test_racing_limit_and_wrong_parent_never_replace_cache(identity_probe_db, reader):
    _, factory, _ = identity_probe_db
    await seed(factory, 70)
    worker = overview.OverviewQueue(factory, reader)
    key = await start(factory, worker)
    with pytest.raises(ValueError, match="already active"):
        await start(factory, worker)
    reader.editor_series.side_effect = [
        overview.LocgPausedError(90, hourly=True),
        (
            datetime.now(UTC),
            SeriesHit(id=71, title="Wrong parent", overview=SeriesOverview(genres="Crime")),
        ),
    ]
    assert await worker.tick() == 90
    async with factory() as db:
        job = await db.get(UtilityJob, key)
        assert job.state == "RUNNING" and not job.completed_items
        assert job.sync_fields["resume_at"]
    worker = overview.OverviewQueue(factory, reader)
    assert 0 < await worker.tick() <= 90
    reader.editor_series.assert_awaited_once()
    async with factory.begin() as db:
        job = await db.get(UtilityJob, key)
        checkpoint = overview.Checkpoint.model_validate_json(job.config)
        checkpoint.resume_at = datetime.now(UTC) - timedelta(seconds=1)
        job.config = checkpoint.model_dump_json()
    await worker.tick()
    async with factory() as db:
        assert not await db.scalar(select(SeriesProviderObservation))
        assert (await db.get(UtilityJob, key)).skipped_items == 1


async def test_old_comparison_is_retained_but_not_copied(identity_probe_db, reader):
    _, factory, _ = identity_probe_db
    await seed(factory, 70)
    worker = overview.OverviewQueue(factory, reader)
    await start(factory, worker)
    await worker.tick()
    async with factory.begin() as db:
        saved = await db.scalar(select(SeriesProviderObservation))
        saved.checked_at = datetime.now(UTC) - timedelta(days=2)
    await seed(factory, 71, edition=True)
    async with factory() as db:
        preview = await overview.plan(db)
        assert preview.retained == 1 and preview.requests == 1
        assert len(preview.pending[0].targets) == 1
        assert preview.pending[0].targets[0].event is not None


async def test_unexpected_error_pauses_instead_of_repeating_requests(identity_probe_db, reader):
    _, factory, _ = identity_probe_db
    await seed(factory, 70)
    worker = overview.OverviewQueue(factory, reader)
    key = await start(factory, worker)
    reader.editor_series.side_effect = TypeError("unexpected parser state")
    assert await worker.tick() is None
    assert await worker.tick() is None
    reader.editor_series.assert_awaited_once()
    async with factory() as db:
        job = await db.get(UtilityJob, key)
        assert job.state == "PAUSED"
        assert "unexpected parser state" not in job.config
