"""LOCG additions and their evidence commit or roll back as a unit."""

from datetime import date
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.providers.metadata.locg import CatalogPage, LocgDiscovery, Publication
from pullbox.services.locg_cache import LocgStore
from pullbox.services.metadata_discovery import MetadataSourceRegistry
from pullbox.services.metadata_series_refresh import (
    SeriesRefreshError,
    refresh_series_catalog_from_sources,
)
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state


@pytest.mark.parametrize("taken", [False, True])
async def test_refresh_from_cached_pages_during_hold(identity_probe_db, taken):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        series = Series(
            title="Monthly", sort_title="monthly", year_start=2025, monitored=True, issue_count=1
        )
        db.add(series)
        await db.flush()
        sid = series.id
        issue = Issue(series_id=sid, issue_number=1, issue_number_text="1")
        db.add(issue)
        await db.flush()
        attrs = dict(
            identity_namespace="locg",
            verification_state="verified",
            evidence_kind="user_selection",
        )
        db.add(SeriesExternalIdentity(series_id=sid, external_id="43", **attrs))
        db.add(IssueExternalIdentity(issue_id=issue.id, external_id="71", **attrs))
        if taken:
            other = Series(title="Other", sort_title="other")
            db.add(other)
            await db.flush()
            owner = Issue(series_id=other.id, issue_number=3, issue_number_text="3")
            db.add(owner)
            await db.flush()
            db.add(IssueExternalIdentity(issue_id=owner.id, external_id="73", **attrs))
    store = LocgStore(factory)
    await store.save_page(
        CatalogPage(
            series_id=43,
            offset=0,
            total=3,
            items=tuple(
                Publication(
                    id=70 + i,
                    title=f"Monthly #{i}",
                    store_date=date(2025, i, 1),
                    slug=f"monthly-{i}",
                )
                for i in (1, 2, 3)
            ),
        ),
        "generation",
    )
    started = await store.reserve("Catalog")
    await store.finish(started, 403, hold=True)
    reader = AsyncMock()
    reader.series.side_effect = AssertionError("Do not look up the profile during a hold")
    discovery = LocgDiscovery(reader, store=LocgStore(factory))
    async with factory() as db:
        run = refresh_series_catalog_from_sources(
            db, sid, registry=MetadataSourceRegistry([], gcd_api_enabled=False), locg=discovery
        )
        if taken:
            with pytest.raises(SeriesRefreshError):
                await run
        else:
            result = await run
            assert len(result.created_issue_ids) == 2
            assert any("cached LOCG catalog" in message for message in result.notices)
        await db.commit()
    async with factory() as db:
        state = await read_series_refresh_state(db, sid)
        assert state.series.values.issue_count == (1 if taken else 3)
        if taken:
            assert len(state.issues) == 1 and state.issues[0].values.store_date is None
            assert state.series.baseline is None
        else:
            assert {item.identities[0].external_id for item in state.issues} == {"71", "72", "73"}
            added = await db.scalars(select(Issue).where(Issue.id.in_(result.created_issue_ids)))
            assert all(i.status == IssueStatus.WANTED for i in added)
            assert all(item.baseline and item.values.store_date for item in state.issues)
    assert not reader.mock_calls
    diagnostics = await store.diagnostics()
    assert diagnostics.hold and diagnostics.used == 1
