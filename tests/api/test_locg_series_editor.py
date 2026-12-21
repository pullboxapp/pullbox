"""Only the exact, verified LOCG series may supply explicit editor choices."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.models import Series
from pullbox.models.metadata_identity import SeriesExternalIdentity, SeriesProviderObservation
from pullbox.providers.metadata.locg import LocgDiscovery, LocgPausedError, SeriesHit, SeriesPage
from pullbox.services.locg_cache import LocgStore
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_series_metadata_editor import approve, endpoint
from tests.api.test_series_metadata_editor import metadata_queue as metadata_queue
from tests.api.test_series_sidecar import sidecar_target as sidecar_target

pytest_plugins = ["conftest_security"]

HIT = SeriesHit(id=198526, title="Barbara Gordon: Breakout", publisher="DC", year=2026)
OTHER = SeriesHit(id=123, title="Test series", publisher="Wrong", year=2001)


@pytest.fixture
async def linked(sidecar_target, sec_db, sec_app, monkeypatch):
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", True)
    sid, folder, _ = sidecar_target
    monkeypatch.setattr(
        "pullbox.services.series_editor_sources.load_source_runtime", AsyncMock(return_value=[])
    )
    async with sec_db.begin() as db:
        link = SeriesExternalIdentity(
            series_id=sid,
            identity_namespace="locg",
            external_id=str(HIT.id),
            verification_state="verified",
            evidence_kind="user_selection",
        )
        db.add(link)
        await db.flush()
        pk = link.id
    reader = AsyncMock()
    reader.series.return_value = SeriesPage(items=(OTHER, HIT), total=2)
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=LocgStore(sec_db))
    return reader, sid, folder, pk


async def comparison(client, sid, *, fetch=False):
    url = endpoint(sid) + "/sources"
    result = (
        await client.post(url, json={}, headers=csrf(client)) if fetch else await client.get(url)
    )
    assert result.status_code == 200, result.text
    assert result.json()["can_fetch"]
    (row,) = result.json()["sources"]
    assert row["source"] == "locg" and row["label"] == "LOCG"
    return row


def edits(row):
    return {
        "edits": {
            key: {
                "action": "set",
                "value": int(value) if key == "year_start" else value,
                "protect_from_refresh": False,
                "selection": {"source": "locg", "proof": row["proofs"][key]},
            }
            for key, value in row["values"].items()
        }
    }


async def test_locg_series_choices_round_trip(
    linked, authenticated_client, sec_db, sec_app, metadata_queue
):
    reader, sid, folder, _ = linked
    client = authenticated_client
    assert not (await comparison(client, sid))["values"]
    assert not reader.mock_calls
    row = await comparison(client, sid, fetch=True)
    assert row["values"] == {"title": HIT.title, "year_start": "2026", "publisher": "DC"}
    assert row["checked_at"] and set(row["proofs"]) == set(row["values"])
    sec_app.state.locg_discovery = LocgDiscovery(reader, store=LocgStore(sec_db))
    for fetch in (False, True):
        cached = await comparison(client, sid, fetch=fetch)
        assert cached["values"] == row["values"] and cached["checked_at"] == row["checked_at"]
    assert not (folder / "series.json").exists()
    async with sec_db() as db:
        assert (await db.get(Series, sid)).title == "Test series"
    await approve(client, sid, edits(row))
    await metadata_queue.dispatch_next()
    saved = json.loads((folder / "series.json").read_bytes())
    assert (saved["name"], saved["publisher"], saved["year"]) == (HIT.title, "DC Comics", 2026)
    assert saved["total_issues"] == 3
    sources = {o["field"]: o.get("copied_from") for o in saved["pullbox"]["snapshot"]["origins"]}
    assert all(sources[k] == "locg" for k in row["values"])
    sec_app.state.locg_discovery = None
    assert not (await client.get(endpoint(sid) + "/sources")).json()["sources"]
    report = await client.post(endpoint(sid) + "/preview", json={}, headers=csrf(client))
    labels = {f["key"]: f["current_source_label"] for f in report.json()["editor_fields"]}
    assert all(labels["series." + k] == "LOCG" for k in row["values"])
    reader.series.assert_awaited_once_with("Test series")
    reader.catalog.assert_not_awaited()
    reader.publications.assert_not_awaited()
    reader.issue_details.assert_not_awaited()


async def test_locg_series_wrong_id_and_unverified_link(linked, authenticated_client, sec_db):
    reader, sid, _, pk = linked
    reader.series.return_value = SeriesPage(items=(OTHER,), total=1)
    row = await comparison(authenticated_client, sid, fetch=True)
    assert not row["values"] and not row.get("proofs") and row["notice"]
    async with sec_db.begin() as db:
        assert not await db.scalar(select(SeriesProviderObservation))
        (await db.get(SeriesExternalIdentity, pk)).verification_state = "stale"
    url = endpoint(sid) + "/sources"
    result = await authenticated_client.post(url, json={}, headers=csrf(authenticated_client))
    assert not result.json()["sources"] and not result.json()["can_fetch"]
    reader.series.assert_awaited_once()


async def test_locg_series_open_can_read_fresh_search_without_writing(
    linked, authenticated_client, sec_app, sec_db
):
    reader, sid, _, _ = linked
    discovery = sec_app.state.locg_discovery
    await discovery.search("Test series", series_only=True)
    reader.series.assert_awaited_once()
    store = discovery.store
    before = await store.diagnostics()
    for service in (discovery, LocgDiscovery(reader, store=store)):
        sec_app.state.locg_discovery = service
        row = await comparison(authenticated_client, sid)
        assert row["values"]["title"] == HIT.title
        assert row["values"]["publisher"] == "DC" and row["checked_at"]
    async with sec_db() as db:
        assert not await db.scalar(select(SeriesProviderObservation))
    assert (await store.diagnostics()).cache_hits == before.cache_hits
    await comparison(authenticated_client, sid, fetch=True)
    reader.series.assert_awaited_once()
    reader.catalog.assert_not_awaited()


async def test_locg_series_changed_link_or_edited_copy_is_not_attributed(
    linked, authenticated_client, sec_db
):
    reader, sid, folder, pk = linked
    client = authenticated_client
    row = await comparison(client, sid, fetch=True)
    url = endpoint(sid) + "/preview"
    forged = edits(row)
    forged["edits"]["title"]["value"] = "Not from LOCG"
    assert (await client.post(url, json=forged, headers=csrf(client))).status_code == 409
    async with sec_db.begin() as db:
        (await db.get(SeriesExternalIdentity, pk)).revision += 1
    assert not (await comparison(client, sid))["values"]
    assert (await client.post(url, json=edits(row), headers=csrf(client))).status_code == 409
    reader.series.return_value = SeriesPage(items=(OTHER,), total=1)
    assert not (await comparison(client, sid, fetch=True))["values"]
    assert reader.series.await_count == 2
    assert not (folder / "series.json").exists()


async def test_locg_series_transient_failure_keeps_last_success(
    linked, authenticated_client, sec_db
):
    reader, sid, _, pk = linked
    row = await comparison(authenticated_client, sid, fetch=True)
    async with sec_db.begin() as db:
        saved = await db.scalar(select(SeriesProviderObservation).filter_by(identity_id=pk))
        saved.checked_at = datetime.now(UTC) - timedelta(days=2)
    reader.series.side_effect = LocgPausedError(180)
    paused = await comparison(authenticated_client, sid, fetch=True)
    assert paused["status"] == "rate_limited" and paused["notice"]
    assert paused["values"] == row["values"] and paused["checked_at"] != row["checked_at"]
    assert reader.series.await_args.args == (HIT.title,)


async def test_locg_rechecks_series_link_before_storing_result(
    linked, authenticated_client, sec_db
):
    reader, sid, _, pk = linked

    async def relink(query):
        async with sec_db.begin() as db:
            (await db.get(SeriesExternalIdentity, pk)).revision += 1
        return SeriesPage(items=(HIT,), total=1)

    reader.series.side_effect = relink
    result = await authenticated_client.post(
        endpoint(sid) + "/sources", json={}, headers=csrf(authenticated_client)
    )
    assert result.status_code == 409 and "linked series changed" in result.text
    async with sec_db() as db:
        assert not await db.scalar(select(SeriesProviderObservation))
