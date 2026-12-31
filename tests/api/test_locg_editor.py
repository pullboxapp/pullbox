"""An LOCG comparison is a choice, not an automatic edit or a library refresh."""

import os
import sys
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from pullbox.models import Issue, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueProviderObservation,
    SeriesExternalIdentity,
)
from pullbox.providers.metadata.locg import (
    CatalogPage,
    IssueDetails,
    LocgDiscovery,
    LocgPausedError,
    Publication,
    SeriesHit,
)
from tests.api.test_metadata_sources_api import csrf

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
pytest_plugins = ["conftest_security"]


@pytest.fixture
async def linked(sec_db, sec_app, authenticated_client, monkeypatch):
    monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", True)
    async with sec_db.begin() as session:
        series = Series(title="Absolute Batman", sort_title="absolute batman")
        session.add(series)
        await session.flush()
        issue = Issue(
            series_id=series.id,
            issue_number=18,
            issue_number_text="18",
            status=IssueStatus.OWNED,
            title="Keep me",
        )
        session.add(issue)
        await session.flush()
        sid, iid = series.id, issue.id
        attrs = dict(
            identity_namespace="locg", verification_state="verified", evidence_kind="user_selection"
        )
        session.add(SeriesExternalIdentity(series_id=sid, external_id="178012", **attrs))
        session.add(IssueExternalIdentity(issue_id=iid, external_id="1511525", **attrs))
    reader = AsyncMock()
    reader.catalog.return_value = CatalogPage(
        series_id=178012,
        offset=0,
        total=2,
        items=(
            Publication(id=1511526, title="Absolute Batman #18", variant_of=1511525),
            Publication(id=1511525, title="Absolute Batman #18", slug="absolute-batman-18"),
        ),
    )
    reader.issue_details.return_value = IssueDetails(
        page_count=28, release_date="2026-03-11", price="$4.99"
    )
    sec_app.state.locg_discovery = LocgDiscovery(reader)
    return reader, f"/api/v1/issues/{iid}/metadata-editor"


async def fetch(client, editor, **body):
    response = await client.post(editor + "/sources", json=body, headers=csrf(client))
    assert response.status_code == 200, response.text
    return response.json()["sources"][0]


def assert_only_verified_page_added(original, current):
    assert original["provider_links"] == []
    assert current == {
        **original,
        "provider_links": [
            {
                "namespace": "locg",
                "external_id": "1511525",
                "url": "https://leagueofcomicgeeks.com/comic/1511525/absolute-batman-18",
                "primary": True,
            }
        ],
    }


async def test_locg_explicit_fetch_and_saved_origin(linked, authenticated_client, sec_db, sec_app):
    reader, editor = linked
    client = authenticated_client
    original = (await client.get(editor + "/library")).json()
    opened = (await client.get(editor + "/sources")).json()
    assert opened["can_fetch"]
    assert not opened["sources"][0]["values"]
    assert "Fetch provider values" in opened["sources"][0]["notice"]
    reader.catalog.assert_not_awaited()
    reader.issue_details.assert_not_awaited()
    row = await fetch(client, editor)
    assert row["source"] == "locg" and row["label"] == "LOCG"
    assert row["values"] == {"store_date": "2026-03-11", "page_count": "28"}
    assert "$4.99" in row["notice"]
    assert_only_verified_page_added(original, (await client.get(editor + "/library")).json())
    reader.catalog.assert_awaited_once_with(178012, 0)
    reader.issue_details.assert_awaited_once()
    assert reader.issue_details.await_args.args[1].id == 1511525
    sec_app.state.locg_discovery = LocgDiscovery(reader)
    reopened = (await client.get(editor + "/sources")).json()["sources"][0]
    assert reopened["values"] == row["values"] and reopened["checked_at"] == row["checked_at"]
    async with sec_db() as session:
        saved = (await session.scalars(select(IssueProviderObservation))).one()
        assert saved.source == "locg"
        assert "proof" not in str(saved.values_json) and "slug" not in str(saved.values_json)
    reader.issue_details.side_effect = LocgPausedError(450)
    assert (await fetch(client, editor))["values"] == row["values"]
    reader.catalog.assert_awaited_once()
    paused = await fetch(client, editor, locg_refresh=True)
    reader.catalog.assert_awaited_once()
    assert reader.issue_details.await_count == 2
    assert paused["status"] == "rate_limited" and paused["values"] == row["values"]
    assert "last successful" in paused["notice"]
    edit = dict(
        source="custom",
        value="28",
        protect=True,
        selection=dict(source="locg", proof=row["proofs"]["page_count"]),
    )

    async def save(change):
        return await client.patch(
            editor + "/library",
            json=dict(library_revision=original["revision"], edits={"page_count": change}),
            headers=csrf(client),
        )

    assert (await save(dict(edit, value="45"))).status_code == 409
    response = await save(edit)
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["source_labels"]["page_count"] == "LOCG"
    assert saved["values"]["page_count"] == "28"
    assert saved["values"]["store_date"] == original["values"]["store_date"]
    assert saved["values"]["title"] == "Keep me" and "page_count" in saved["protected_fields"]
    sec_app.state.locg_discovery = None
    assert not (await client.get(editor + "/sources")).json()["sources"]
    assert (await client.get(editor + "/library")).json()["source_labels"]["page_count"] == "LOCG"


async def test_fetch_offers_a_binding_without_accepting_it(linked, authenticated_client):
    reader, editor = linked
    reader.issue_details.return_value = IssueDetails(edition_format="Hardcover")
    before = (await authenticated_client.get(editor + "/library")).json()
    row = await fetch(authenticated_client, editor)
    assert row["values"]["publication_binding"] == "hardcover"
    after = (await authenticated_client.get(editor + "/library")).json()
    assert_only_verified_page_added(before, after)


@pytest.mark.parametrize("market, expected", [("US", "4.99 USD"), ("CA", None), (None, None)])
async def test_locg_dollar_price_for_verified_us_printing(
    linked, authenticated_client, sec_db, market, expected
):
    reader, editor = linked
    async with sec_db.begin() as db:
        series = await db.scalar(select(Series).where(Series.title == "Absolute Batman"))
        series.country = market
    reader.issue_details.return_value = IssueDetails(price="$4.99", upc="75960621641300111")
    original = (await authenticated_client.get(editor + "/library")).json()
    saved = await authenticated_client.patch(
        editor + "/library",
        headers=csrf(authenticated_client),
        json={
            "library_revision": original["revision"],
            "edits": {"upc": {"source": "custom", "value": "75960621641300111", "protect": True}},
        },
    )
    assert saved.status_code == 200, saved.text
    row = await fetch(authenticated_client, editor)
    assert row["values"].get("prices") == expected
    assert bool(row.get("price_options")) is (expected is None)


async def test_locg_price_requires_signed_country_and_currency_choice(linked, authenticated_client):
    reader, editor = linked
    client = authenticated_client
    row = await fetch(client, editor)
    assert "prices" not in row["values"]
    assert row["price_options"]["display"] == "$4.99"
    options = {option["value"]: option["proof"] for option in row["price_options"]["choices"]}
    assert {"4.99 USD", "4.99 CAD"} <= options.keys()
    original = (await client.get(editor + "/library")).json()
    assert not original["values"].get("prices")

    async def save(value):
        return await client.patch(
            editor + "/library",
            headers=csrf(client),
            json={
                "library_revision": original["revision"],
                "edits": {
                    "prices": {
                        "source": "custom",
                        "value": value,
                        "protect": False,
                        "selection": {"source": "locg", "proof": options["4.99 CAD"]},
                    }
                },
            },
        )

    for tampered in ("4.99 USD", "5.99 CAD", "CA 4.99 USD"):
        assert (await save(tampered)).status_code == 409
    response = await save("4.99 CAD")
    assert response.status_code == 200, response.text
    assert response.json()["source_labels"]["prices"] == "LOCG"
    assert response.json()["values"]["prices"] == "4.99 CAD"
    reader.issue_details.assert_awaited_once()


async def test_locg_appearance_sources_bind_the_exact_lists(linked, authenticated_client, sec_app):
    reader, editor = linked
    client = authenticated_client
    original = (await client.get(editor + "/library")).json()
    worlds = [{"name": "Earth", "designation": "001"}, {"name": "Elsewhere", "designation": None}]
    reader.issue_details.return_value = IssueDetails(
        characters=("Batman", "Robin"),
        universes=worlds,
    )
    row = await fetch(client, editor)
    assert row["values"] == {
        "characters": "Batman\nRobin",
        "universes": "Earth (designation: 001)\nElsewhere",
    }
    assert row["structured"] == {"universes": worlds}
    assert row["field_labels"]["universes"] == "LOCG (character cards)"
    sec_app.state.locg_discovery = LocgDiscovery(reader)
    cached = (await client.get(editor + "/sources")).json()["sources"][0]
    assert cached["structured"] == row["structured"]
    assert cached["field_labels"] == row["field_labels"]
    assert cached["values"] == row["values"]
    assert_only_verified_page_added(original, (await client.get(editor + "/library")).json())

    async def save(names, universes):
        edits = {
            key: dict(
                source="custom",
                value=value,
                protect=False,
                selection=dict(source="locg", proof=cached["proofs"][key]),
            )
            for key, value in (("characters", names), ("universes", universes))
        }
        return await client.patch(
            editor + "/library",
            headers=csrf(client),
            json=dict(library_revision=original["revision"], edits=edits),
        )

    # A name containing the displayed qualifier is not the same structured value.
    spoof = [{"name": "Earth (designation: 001)", "designation": None}, worlds[1]]
    assert (await save(row["values"]["characters"], spoof)).status_code == 409
    assert (await save("Robin\nBatman", worlds)).status_code == 409
    result = await save(row["values"]["characters"], worlds)
    assert result.status_code == 200, result.text
    saved = (await client.get(editor + "/library")).json()
    assert saved["structured"]["universes"] == worlds
    assert saved["values"]["characters"] == "Batman\nRobin"
    assert all(saved["source_labels"][key] == "LOCG" for key in row["values"])
    reader.issue_details.assert_awaited_once()


@pytest.mark.parametrize("model", [IssueExternalIdentity, SeriesExternalIdentity])
async def test_changed_link_invalidates_choice_and_observation(
    linked, authenticated_client, sec_db, model
):
    reader, editor = linked
    client = authenticated_client
    row = await fetch(client, editor)
    async with sec_db.begin() as session:
        (await session.scalars(select(model))).one().revision += 1
    assert not (await client.get(editor + "/sources")).json()["sources"][0]["values"]
    reader.issue_details.assert_awaited_once()
    original = (await client.get(editor + "/library")).json()
    response = await client.patch(
        editor + "/library",
        headers=csrf(client),
        json={
            "library_revision": original["revision"],
            "edits": {
                "page_count": {
                    "source": "custom",
                    "protect": False,
                    "value": "28",
                    "selection": {"source": "locg", "proof": row["proofs"]["page_count"]},
                }
            },
        },
    )
    assert response.status_code == 409


@pytest.mark.parametrize(
    "change", [{"id": 111}, {"title": "Absolute Batman #18A"}, {"variant_of": 111}]
)
async def test_wrong_catalog_entry_cannot_supply_choices(linked, authenticated_client, change):
    reader, editor = linked
    row = reader.catalog.return_value.items[1].model_copy(update=change)
    reader.catalog.return_value = CatalogPage(series_id=178012, offset=0, total=1, items=(row,))
    result = await fetch(authenticated_client, editor)
    assert not result["values"] and result["notice"]
    reader.issue_details.assert_not_awaited()


async def test_only_locg_advances_to_the_exact_issue(linked, authenticated_client, monkeypatch):
    reader, editor = linked
    reader.catalog.side_effect = [
        CatalogPage(
            series_id=178012,
            offset=0,
            total=2,
            more=True,
            items=(Publication(id=22, title="Absolute Batman #17"),),
        ),
        CatalogPage(
            series_id=178012, offset=1, total=2, items=(reader.catalog.return_value.items[1],)
        ),
    ]
    row = await fetch(authenticated_client, editor)
    assert not row["values"] and "1 catalog entry" in row["notice"]
    cursor = row["locg_cursor"]
    reader.catalog.assert_awaited_once()
    reader.issue_details.assert_not_awaited()

    async def advance(token):
        return await authenticated_client.post(
            editor + "/sources", json={"locg_cursor": token}, headers=csrf(authenticated_client)
        )

    assert (await advance("0" * 64)).status_code == 409
    reader.catalog.assert_awaited_once()
    with monkeypatch.context() as mp:
        mp.setattr(
            "pullbox.services.issue_editor_sources.load_source_runtime",
            AsyncMock(side_effect=AssertionError("Other providers must not run again")),
        )
        response = await advance(cursor)
        assert response.status_code == 200
        results = response.json()["sources"]
        assert len(results) == 1 and results[0]["values"]["page_count"] == "28"
        assert not results[0].get("locg_cursor")
        assert (await advance(cursor)).status_code == 409
    assert (await fetch(authenticated_client, editor))["values"]["page_count"] == "28"
    assert reader.catalog.await_count == 2
    reader.issue_details.assert_awaited_once()


async def test_reuse_link_preview_for_editor_without_new_requests(
    linked, authenticated_client, sec_app, sec_db
):
    reader, editor = linked
    parent = SeriesHit(id=178012, title="Absolute Batman")
    service = sec_app.state.locg_discovery
    await service.linked_catalog(parent, 1)
    await service.linked_details(parent, "18", "1511525")
    row = (await authenticated_client.get(editor + "/sources")).json()["sources"][0]
    assert row["values"]["page_count"] == "28" and row["proofs"]["page_count"]
    async with sec_db() as db:
        assert await db.scalar(select(IssueProviderObservation)) is None
    assert (await fetch(authenticated_client, editor))["checked_at"] == row["checked_at"]
    reader.catalog.assert_awaited_once()
    reader.issue_details.assert_awaited_once()


@pytest.mark.parametrize("model", [IssueExternalIdentity, SeriesExternalIdentity])
async def test_missing_verified_link_does_not_query_locg(
    linked, authenticated_client, sec_db, model
):
    reader, editor = linked
    async with sec_db.begin() as db:
        await db.delete((await db.scalars(select(model))).one())
    response = await authenticated_client.post(
        editor + "/sources", json={}, headers=csrf(authenticated_client)
    )
    assert response.json() == {"can_fetch": False, "sources": []}
    reader.catalog.assert_not_awaited()
    reader.issue_details.assert_not_awaited()


async def test_link_changes_during_fetch_do_not_persist_a_comparison(
    linked, authenticated_client, sec_db
):
    reader, editor = linked

    async def change_link(*args):
        async with sec_db.begin() as db:
            (await db.scalars(select(SeriesExternalIdentity))).one().revision += 1
        return IssueDetails(page_count=28)

    reader.issue_details.side_effect = change_link
    response = await authenticated_client.post(
        editor + "/sources", json={}, headers=csrf(authenticated_client)
    )
    assert response.status_code == 409
    async with sec_db() as db:
        assert await db.scalar(select(IssueProviderObservation)) is None
        assert await db.scalar(select(IssueExternalIdentity.resource_url)) is None
    reopened = (await authenticated_client.get(editor + "/sources")).json()["sources"][0]
    assert not reopened["values"]


@pytest.mark.parametrize("change", ["parent", "issue", "restart", "disabled"])
async def test_catalog_continuation_stops_on_changed_context(
    linked, authenticated_client, sec_db, sec_app, change
):
    reader, editor = linked
    reader.catalog.return_value = CatalogPage(
        series_id=178012,
        offset=0,
        more=True,
        lazy=True,
        items=(Publication(id=13, title="Absolute Batman #17"),),
    )
    row = await fetch(authenticated_client, editor)
    if change in ("parent", "issue"):
        model = SeriesExternalIdentity if change == "parent" else IssueExternalIdentity
        async with sec_db.begin() as db:
            (await db.scalars(select(model))).one().revision += 1
    else:
        sec_app.state.locg_discovery = LocgDiscovery(reader) if change == "restart" else None
    result = await authenticated_client.post(
        editor + "/sources",
        json={"locg_cursor": row["locg_cursor"]},
        headers=csrf(authenticated_client),
    )
    assert result.status_code == 409
    reader.catalog.assert_awaited_once()
    reader.issue_details.assert_not_awaited()
