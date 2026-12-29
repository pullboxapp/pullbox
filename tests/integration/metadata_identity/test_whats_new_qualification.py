"""Offline release refresh, Watch promotion and acquisition across database reconnects."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.core import metadata_proxy
from pullbox.core.events import EventBus
from pullbox.core.metadata_identity import IdentityNamespace, MetadataEntityKind, MetadataSource
from pullbox.models import Issue, LibraryRoot, Series, SeriesInterest, SeriesInterestState
from pullbox.models.config import SystemConfig
from pullbox.models.download import DownloadHistory
from pullbox.models.operation_progress import OperationProgress
from pullbox.providers.metadata.locg import CatalogPage, Publication, SeriesHit, SeriesPage
from pullbox.schemas.metadata_sources import LocgPriority
from pullbox.schemas.whats_new import WhatsNewIssueSelection
from pullbox.services import whats_new_watch_add
from pullbox.services.locg_cache import LocgStore
from pullbox.services.metadata_baselines import load_metadata_baseline
from pullbox.services.whats_new_actions import WhatsNewSelectionError
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from pullbox.services.whats_new_grab import cache_fingerprint, validate_issue_selection
from pullbox.services.whats_new_refresh_queue import (
    refresh_whats_new_cache_if_needed,
    run_whats_new_refresh,
)
from tests.integration.metadata_identity.test_locg_issue_enrichment import (
    DAY,
    configured_sources,  # noqa: F401
    issue_release,
    refresh_command,  # noqa: F401
    setup,
)
from tests.integration.metadata_identity.test_watch_release_refresh import (
    ReleaseClient,
    saved_watch,
    watch_refresh_enabled,  # noqa: F401
)
from tests.integration.metadata_identity.test_whats_new_issue_state import add_file, claim
from tests.ui.test_whats_new_ui_routes import _issue_summary

pytestmark = pytest.mark.usefixtures("watch_refresh_enabled")


async def published_catalog(factory, *, mixed=False):
    store = LocgStore(factory)
    await store.save_search(
        "Absolute Flash",
        SeriesPage(items=(SeriesHit(id=180901, title="Absolute Flash", year=2026),), total=1),
    )
    await store.save_page(
        CatalogPage(
            series_id=180901,
            offset=0,
            total=3,
            more=True,
            items=(
                Publication(id=1514020, title="Absolute Flash #1"),
                Publication(id=1514021, title="Absolute Flash #1 Cover B", variant_of=1514020),
            ),
        ),
        "first",
    )
    await store.save_page(
        CatalogPage(
            series_id=180901,
            offset=2,
            total=3,
            items=(Publication(id=1514022, title="Absolute Flash #2"),),
        ),
        "second" if mixed else "first",
    )
    primary = _issue_summary()
    primary["series"].update(
        publication_state="published", publication_as_of=datetime.now(UTC).date().isoformat()
    )
    variant = dict(
        primary,
        locg_issue_id=1514021,
        locg_url=primary["locg_url"] + "?variant=1514021",
        title="Absolute Flash #1 Cover B",
    )
    return ReleaseClient([variant, primary])


@pytest.mark.parametrize("interrupted", [False, True])
async def test_committed_feed_replays_only_one_promotion_and_grab_rechecks_ownership(
    identity_probe_db, tmp_path, monkeypatch, interrupted
):
    engine, factory, _ = identity_probe_db
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", True)
    emitted = AsyncMock()
    monkeypatch.setattr(EventBus, "emit", emitted)
    watch_id, _ = await saved_watch(factory, tmp_path)
    client = await published_catalog(factory)
    activity = select(OperationProgress).where(
        OperationProgress.operation_key == "whats-new:refresh"
    )
    if interrupted:
        with monkeypatch.context() as patch:
            patch.setattr(
                whats_new_watch_add,
                "finish_watch_adds",
                AsyncMock(side_effect=RuntimeError("stop")),
            )
            with pytest.raises(RuntimeError, match="stop"):
                await run_whats_new_refresh(session_factory=factory, client=client)
        async with factory() as session:
            failed = await session.scalar(activity)
            assert failed.state == "failed" and failed.detail_url == "/pull-list"
            assert (
                await session.get(SeriesInterest, watch_id)
            ).state == SeriesInterestState.WATCHING
            assert not await session.scalar(select(Series))
        await engine.dispose()
        startup = await refresh_whats_new_cache_if_needed(session_factory=factory, client=client)
        assert startup.reason == "pending_watch"
    else:
        await run_whats_new_refresh(session_factory=factory, client=client)

    await engine.dispose()
    await run_whats_new_refresh(session_factory=factory, client=client)
    async with factory.begin() as session:
        status = await session.scalar(activity)
        assert status.state == "completed" and not status.attention_required
        assert status.detail_snapshot["watch_checks"] == 0
        series = (await session.scalars(select(Series))).one()
        watch = await session.get(SeriesInterest, watch_id)
        assert watch.state == SeriesInterestState.PROMOTED and watch.resolved_series_id == series.id
        issues = (await session.scalars(select(Issue).order_by(Issue.issue_number))).all()
        assert [i.issue_number_text for i in issues] == ["1", "2"]
        assert all(i.series_id == series.id for i in issues)
        feed = await WhatsNewCacheService().get_latest_current_week(session)
        selection = WhatsNewIssueSelection(
            cache_id=feed.id,
            release_id=1514020,
            issue_id=issues[0].id,
            fingerprint=cache_fingerprint(feed.payload),
        )
        assert (await validate_issue_selection(session, selection)).issue_id == issues[0].id
        await add_file(
            session, await session.get(LibraryRoot, watch.target_library_root_id), issues[0]
        )
    await engine.dispose()
    async with factory() as session:
        with pytest.raises(WhatsNewSelectionError, match="owned"):
            await validate_issue_selection(session, selection)
        assert not await session.scalar(select(DownloadHistory))
    emitted.assert_awaited_once()


async def test_mixed_catalog_requires_review_even_after_the_cache_is_repaired(
    identity_probe_db, tmp_path, monkeypatch
):
    engine, factory, _ = identity_probe_db
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", True)
    emitted = AsyncMock()
    monkeypatch.setattr(EventBus, "emit", emitted)
    watch_id, _ = await saved_watch(factory, tmp_path)
    for mixed in (True, False):
        client = await published_catalog(factory, mixed=mixed)
        await run_whats_new_refresh(session_factory=factory, client=client)
        await engine.dispose()
        async with factory() as session:
            watch = await session.get(SeriesInterest, watch_id)
            assert watch.state == SeriesInterestState.NEEDS_CONFIRMATION
            assert not await session.scalar(select(Series))
            assert not await session.scalar(select(Issue))
    emitted.assert_not_awaited()
    assert not any((tmp_path / "root").iterdir())


@pytest.mark.parametrize("release_first", [True, False])
async def test_primary_date_priority_and_provenance_survive_repeated_refresh(
    identity_probe_db,
    monkeypatch,
    refresh_command,  # noqa: F811
    release_first,
):
    engine, factory, _ = identity_probe_db
    monkeypatch.setattr(metadata_proxy, "_locg_enabled", True)
    release = issue_release(locg_url="https://leagueofcomicgeeks.com/comic/1001/title-1")
    series_id, issue_id, data, _ = await setup(factory, rows=[release])
    provider_date = DAY + timedelta(weeks=4)
    data.issues[0].store_date = provider_date
    async with factory.begin() as session:
        issue = await session.get(Issue, issue_id)
        await claim(session, issue, IdentityNamespace.LOCG, 1001)
        priority = LocgPriority(priority=0 if release_first else 100, domain_priorities={})
        session.add(
            SystemConfig(
                key="metadata_locg_priority", value_type="json", value=priority.model_dump_json()
            )
        )
    for _ in range(2):
        async with factory() as session:
            await refresh_command(session, series_id, issue_id, data)
            await session.commit()
        await engine.dispose()
        async with factory() as session:
            saved = await load_metadata_baseline(session, MetadataEntityKind.ISSUE, issue_id)
            issue = await session.get(Issue, issue_id)
            assert (
                issue.store_date
                == saved.snapshot.values.store_date
                == (DAY if release_first else provider_date)
            )
            assert issue.release_date is None and issue.manual_skip
            source = next(o for o in saved.snapshot.origins if o.field == "store_date")
            if release_first:
                assert source.passive_release.match_kind == "locg_primary"
                assert source.passive_release.release_ids == ("1001",)
            else:
                assert source.source == MetadataSource.METRON_API
                assert source.passive_release is None
