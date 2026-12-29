"""LOCG Overview discovery never applies metadata and can survive interruption."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import structlog
from sqlalchemy import select

from pullbox.models import Issue, LocgEditionParent, Series, User
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    SeriesExternalIdentity,
    SeriesProviderObservation,
)
from pullbox.models.series import SeriesType
from pullbox.providers.metadata.locg import (
    CatalogIssue,
    CatalogSelection,
    IssueDetails,
    LocgDiscovery,
    Publication,
    SeriesHit,
    SeriesOverview,
    SeriesPage,
)
from pullbox.services import locg_overviews as overview
from pullbox.services.locg_cache import LocgStore
from pullbox.services.locg_refresh import prepare_issue
from pullbox.services.locg_series_add import record_edition_identity
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
from pullbox.utilities.models import UtilityJob, UtilityJobLog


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


async def missing_parent(factory):
    sid = await seed(factory, 70, None)
    async with factory.begin() as db:
        issue = Issue(series_id=sid, issue_number=1, issue_number_text="1")
        db.add(issue)
        await db.flush()
        db.add(
            IssueExternalIdentity(
                issue_id=issue.id,
                identity_namespace="locg",
                external_id="71",
                evidence_kind="user_selection",
                verification_state="verified",
                resource_url="https://leagueofcomicgeeks.com/comic/71/example-1",
            )
        )
    return sid


def recovery_worker(factory):
    source = AsyncMock()
    source.issue_details.return_value = IssueDetails(parent_slug="monthly")
    source.series_details.return_value = SeriesHit(
        id=70, title="Parent", slug="monthly", overview=SeriesOverview(genres="Crime")
    )
    return source, overview.OverviewQueue(factory, LocgDiscovery(source, store=LocgStore(factory)))


@pytest.mark.parametrize("existing", [None, "original"])
async def test_issue_refresh_fills_missing_address_without_overwriting(
    identity_probe_db, reader, existing
):
    _, factory, _ = identity_probe_db
    sid = await missing_parent(factory)
    source, worker = recovery_worker(factory)
    root = "https://leagueofcomicgeeks.com/comics/series/70/"
    async with factory.begin() as db:
        link = await db.scalar(select(SeriesExternalIdentity))
        if existing:
            link.resource_url = root + existing
            await db.flush()
        state = await read_series_refresh_state(db, sid)
        editor = await prepare_issue(db, worker.reader, state)
        editor.fresh = datetime.now(UTC), IssueDetails(parent_slug="monthly")
        await editor.remember(db)
    async with factory() as db:
        assert await db.scalar(select(SeriesExternalIdentity.resource_url)) == root + (
            existing or "monthly"
        )
        assert not await db.scalar(select(SeriesProviderObservation))
    source.series_details.assert_not_awaited()


@pytest.mark.parametrize("bound", [True, False])
async def test_recovery_only_trusts_issue_cache_for_current_binding(
    identity_probe_db, reader, bound
):
    _, factory, _ = identity_probe_db
    sid = await missing_parent(factory)
    source, worker = recovery_worker(factory)
    async with factory() as db:
        state = await read_series_refresh_state(db, sid)
        editor = await prepare_issue(db, worker.reader, state)
    await LocgStore(factory).save_detail(
        70,
        editor.linked,
        IssueDetails(parent_slug="monthly" if bound else "untrusted"),
        datetime.now(UTC),
        editor.binding if bound else None,
    )
    async with factory() as db:
        preview = (await overview.plan(db)).addresses_only()
        assert preview.requests == (1 if bound else 2)
    await worker.enqueue(preview.token, "operator", addresses_only=True)
    await worker.tick()
    if not bound:
        await worker.tick()
    assert source.issue_details.await_count == int(not bound)
    source.series_details.assert_awaited_once_with(70, "monthly")


async def test_recovery_prefers_later_cached_issue_to_first_uncached_issue(
    identity_probe_db, reader
):
    _, factory, _ = identity_probe_db
    sid = await missing_parent(factory)
    source, worker = recovery_worker(factory)
    async with factory.begin() as db:
        second = Issue(series_id=sid, issue_number=2, issue_number_text="2")
        db.add(second)
        await db.flush()
        db.add(
            IssueExternalIdentity(
                issue_id=second.id,
                identity_namespace="locg",
                external_id="72",
                evidence_kind="user_selection",
                verification_state="verified",
                resource_url="https://leagueofcomicgeeks.com/comic/72/example-2",
            )
        )
        await db.flush()
        state = await read_series_refresh_state(db, sid, issue_ids=(second.id,))
        editor = await prepare_issue(db, worker.reader, state)
    await LocgStore(factory).save_detail(
        70, editor.linked, IssueDetails(parent_slug="monthly"), datetime.now(UTC), editor.binding
    )
    async with factory() as db:
        preview = (await overview.plan(db)).addresses_only()
        assert preview.requests == 1
        assert preview.pending[0].witness.external_id == "72"
    await worker.enqueue(preview.token, "operator", addresses_only=True)
    await worker.tick()
    source.issue_details.assert_not_awaited()
    source.series_details.assert_awaited_once_with(70, "monthly")


@pytest.mark.parametrize("edition", [True, False])
async def test_recover_one_parent_and_resume_without_another_issue_lookup(
    identity_probe_db, reader, edition
):
    _, factory, _ = identity_probe_db
    if edition:
        await seed(factory, 71, None, edition=True)
    else:
        await missing_parent(factory)
    source, worker = recovery_worker(factory)
    async with factory() as db:
        preview = await overview.plan(db)
        assert preview.requests == 2 and not preview.unresolved
    key = await worker.enqueue(preview.token, "operator")
    await worker.tick()
    source.issue_details.assert_awaited_once()
    if not edition:
        assert source.issue_details.await_args.args[1].title == "Example #1"
    source.series_details.assert_not_awaited()
    source.catalog.assert_not_awaited()
    async with factory() as db:
        assert not await db.scalar(select(LocgEditionParent.slug))
        assert not await db.scalar(select(SeriesExternalIdentity.resource_url))
    await worker.control(key, "pause")
    resumed = overview.OverviewQueue(factory, worker.reader)
    await resumed.control(key, "resume")
    await resumed.tick()
    source.series_details.assert_awaited_once_with(70, "monthly")
    source.issue_details.assert_awaited_once()
    async with factory() as db:
        assert (await db.get(UtilityJob, key)).completed_items == 1
        if edition:
            assert await db.scalar(select(LocgEditionParent.slug)) == "monthly"
            assert not await db.scalar(select(SeriesExternalIdentity))
        else:
            assert (
                await db.scalar(select(SeriesExternalIdentity.resource_url))
                == "https://leagueofcomicgeeks.com/comics/series/70/monthly"
            )
        assert (await overview.plan(db)).retained == 1


@pytest.mark.parametrize("failure", ["ambiguous", "mismatch", "changed"])
async def test_recovery_fails_closed(identity_probe_db, reader, failure):
    _, factory, _ = identity_probe_db
    await missing_parent(factory)
    source, worker = recovery_worker(factory)
    if failure == "ambiguous":
        source.issue_details.return_value = IssueDetails()
    if failure == "mismatch":
        source.series_details.return_value = SeriesHit(
            id=70, slug="unrelated", title="Other", overview=SeriesOverview(genres="Crime")
        )
    key = await start(factory, worker)
    await worker.tick()
    if failure == "changed":
        async with factory.begin() as db:
            link = await db.scalar(select(IssueExternalIdentity))
            link.revision += 1
    await worker.tick()
    assert source.series_details.await_count == int(failure == "mismatch")
    async with factory() as db:
        assert (await db.get(UtilityJob, key)).skipped_items == 1
        assert not await db.scalar(select(SeriesProviderObservation))
        assert not await db.scalar(select(SeriesExternalIdentity.resource_url))


async def test_recover_cached_route_only_after_canonical_check(identity_probe_db, reader):
    _, factory, _ = identity_probe_db
    sid = await seed(factory, 70, None)
    await seed(factory, 72)
    source, worker = recovery_worker(factory)
    await LocgStore(factory).save_search(
        "Monthly", SeriesPage(items=(SeriesHit(id=70, title="Monthly", slug="monthly"),), total=1)
    )
    async with factory() as db:
        preview = (await overview.plan(db)).addresses_only()
        assert len(preview.pending) == preview.requests == 1
        assert not await db.scalar(
            select(SeriesExternalIdentity.resource_url).where(
                SeriesExternalIdentity.series_id == sid
            )
        )
    await worker.enqueue(preview.token, "operator", addresses_only=True)
    await worker.tick()
    source.issue_details.assert_not_awaited()
    source.series_details.assert_awaited_once_with(70, "monthly")
    async with factory() as db:
        assert (
            await db.scalar(
                select(SeriesExternalIdentity.resource_url).where(
                    SeriesExternalIdentity.series_id == sid
                )
            )
            == "https://leagueofcomicgeeks.com/comics/series/70/monthly"
        )
        assert len((await overview.plan(db)).pending) == 1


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
    with structlog.contextvars.bound_contextvars(request_id="overview-request"):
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
        rows = await db.scalars(
            select(UtilityJobLog.extra).filter_by(job_id=key).order_by(UtilityJobLog.id)
        )
        fields = [json.loads(raw or "{}") for raw in rows]
        assert {r.get("correlation_id") for r in fields} == {"overview-request"}
        assert fields[-1]["outcome"] == "completed"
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


async def test_overview_worker_leaves_reserved_capacity_for_interactive_use(
    identity_probe_db, reader
):
    from pullbox.services.locg_budget import Budget

    _, factory, _ = identity_probe_db
    await missing_parent(factory)
    source, worker = recovery_worker(factory)
    limits = Budget(attempts=[datetime.now(UTC)] * 100)
    worker.reader.store.diagnostics = AsyncMock(return_value=limits)
    await start(factory, worker)
    assert 3500 < await worker.tick() <= 3600
    assert limits.search_available is None
    source.issue_details.assert_not_awaited()
    source.series_details.assert_not_awaited()


async def test_recheck_temporary_reservation_without_sending_early(identity_probe_db, reader):
    _, factory, _ = identity_probe_db
    await missing_parent(factory)
    source, worker = recovery_worker(factory)
    expires = datetime.now(UTC) + timedelta(seconds=90)
    limits = SimpleNamespace(hold=None, active_until=expires, next_available=expires)
    worker.reader.store.diagnostics = AsyncMock(return_value=limits)
    await start(factory, worker)
    assert await worker.tick() == overview.MIN_INTERVAL
    async with factory.begin() as db:
        job = await overview.latest(db, active=True)
        checkpoint = overview.Checkpoint.model_validate_json(job.config)
        checkpoint.resume_at = datetime.now(UTC) - timedelta(seconds=1)
        job.config = checkpoint.model_dump_json()
    limits.active_until = None
    limits.next_available = datetime.now(UTC) + timedelta(seconds=10)
    assert 0 < await worker.tick() <= 10
    source.issue_details.assert_not_awaited()
    source.series_details.assert_not_awaited()


async def test_wait_hold_and_stale_link(identity_probe_db, reader):
    _, factory, _ = identity_probe_db
    await seed(factory, 70)
    limits = SimpleNamespace(
        hold=None, active_until=None, next_available=datetime.now(UTC) + timedelta(minutes=10)
    )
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
