"""Release-bound catalog reviews. All LOCG responses are disposable fixtures."""

import json
import re
from datetime import UTC, timedelta
from html import unescape

import pytest
from sqlalchemy import select

from pullbox.models import Issue, Series, SeriesExternalIdentity
from pullbox.models.whats_new import WhatsNewReleaseCache
from pullbox.providers.metadata.locg import CatalogPage, Publication
from pullbox.services.whats_new_cache_service import WhatsNewCacheService
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_whats_new_find_add_api import actions_enabled, release_cache  # noqa: F401
from tests.ui.test_locg_add_series import managed, reader  # noqa: F401

pytest_plugins = ["conftest_security"]
PREVIEW = "/api/v1/whats-new/locg-preview"
ADD = "/api/v1/whats-new/locg-add"


@pytest.fixture
async def published(sec_db, release_cache, reader, managed):  # noqa: F811
    async with sec_db.begin() as session:
        row = await session.get(WhatsNewReleaseCache, release_cache)
        item = row.payload["issues"][0]
        parent = {
            "title": "Thor",
            "locg_series_id": 108391,
            "locg_url": "https://leagueofcomicgeeks.com/comics/series/108391/thor",
            "publication_state": "published",
            "publication_as_of": row.fetched_at.astimezone(UTC).date().isoformat(),
        }
        item = {
            **item,
            "series": parent,
            "locg_series_id": 108391,
            "locg_issue_id": 777,
            "locg_url": "https://leagueofcomicgeeks.com/comic/777/thor-1",
            "title": "Thor #1",
            "display_title": "Thor #1",
        }
        row.payload = {**row.payload, "issues": [item]}
        await WhatsNewCacheService().upsert_upcoming(session, payload={"weeks": []})
    reader.catalog.return_value = CatalogPage(
        series_id=108391,
        offset=0,
        total=3,
        items=(
            Publication(id=777, title="Thor #1"),
            Publication(id=778, title="Thor #2"),
            Publication(id=779, title="Thor #2 Cover B", variant_of=778),
        ),
    )
    return release_cache


async def offer(client):
    page = await client.get("/whats-new")
    assert page.status_code == 200
    target = re.search(r"""data-locg-release='([^']+)'""", page.text)
    return json.loads(unescape(target[1])) if target else None


async def post(client, url, body):
    return await client.post(url, json=body, headers=csrf(client))


async def test_locg_only_review_requires_explicit_confirmation(
    authenticated_client,
    published,
    reader,  # noqa: F811
    sec_db,
):
    client = authenticated_client
    selected = await offer(client)
    assert selected and selected["release_id"] == 777
    assert not reader.method_calls
    response = await post(client, PREVIEW, selected)
    assert response.status_code == 200, response.text
    preview = response.json()
    assert preview["issue_count"] == 2 and preview["title"] == "Thor"
    assert preview["year"] == 2007 and not preview["edition"]
    async with sec_db() as db:
        assert await db.scalar(select(Series)) is None
    calls = list(reader.method_calls)
    body = {"selection": selected, "token": preview["add"]["token"]}
    assert (await post(client, ADD, {**body, "token": "0" * 64})).status_code == 409
    added = await post(client, ADD, body)
    assert added.status_code == 201, added.text
    assert not await offer(client)
    assert (await post(client, ADD, body)).status_code == 409
    assert calls == reader.method_calls
    async with sec_db() as db:
        assert (await db.scalars(select(Series))).one().id == added.json()["id"]
        assert len((await db.scalars(select(Issue))).all()) == 2


@pytest.mark.parametrize(
    "case", ["wrong_parent", "number", "variant", "disabled", "changed", "stale", "crosswalk"]
)
async def test_locg_only_catalog_never_substitutes_an_identity(
    authenticated_client,
    published,
    reader,  # noqa: F811
    sec_db,
    monkeypatch,
    case,
):
    client = authenticated_client
    selected = await offer(client)
    assert selected
    if case == "wrong_parent":
        hit = reader.series.return_value.items[0].model_copy(update={"id": 999})
        reader.series.return_value = reader.series.return_value.model_copy(update={"items": (hit,)})
    elif case in {"number", "variant"}:
        reader.catalog.return_value = CatalogPage(
            series_id=108391,
            offset=0,
            total=2,
            items=(
                Publication(id=777, title="Thor #3", variant_of=778 if case == "variant" else None),
                Publication(id=778, title="Thor #1"),
            ),
        )
    elif case == "disabled":
        monkeypatch.setattr("pullbox.core.metadata_proxy._locg_enabled", False)
    elif case == "changed":
        preview = (await post(client, PREVIEW, selected)).json()
        async with sec_db.begin() as db:
            row = await db.get(WhatsNewReleaseCache, published)
            row.payload = {**row.payload, "issues": []}
        assert (
            await post(client, ADD, {"selection": selected, "token": preview["add"]["token"]})
        ).status_code == 409
    elif case == "stale":
        async with sec_db.begin() as db:
            row = await db.get(WhatsNewReleaseCache, published)
            row.fetched_at -= timedelta(hours=7)
    else:
        async with sec_db.begin() as db:
            await WhatsNewCacheService().upsert_upcoming(
                db,
                payload={
                    "weeks": [
                        {
                            "issues": [
                                {
                                    "series": {"locg_series_id": 108391, "gcd_series_id": 876},
                                    "locg_issue_id": 778,
                                }
                            ]
                        }
                    ]
                },
            )
    assert (await post(client, PREVIEW, selected)).status_code in {404, 409, 422}
    if case not in {"number", "variant", "wrong_parent"}:
        assert not await offer(client)
    if case in {"disabled", "stale", "crosswalk"}:
        assert not reader.method_calls
    async with sec_db() as db:
        assert not await db.scalar(select(Series))


async def test_new_watch_during_review_prevents_add(authenticated_client, published, sec_db):
    from pullbox.models import SeriesInterest

    client = authenticated_client
    selected = await offer(client)
    preview = (await post(client, PREVIEW, selected)).json()
    async with sec_db.begin() as db:
        db.add(SeriesInterest(source_series_id="108391", title_snapshot="Thor"))
    result = await post(client, ADD, {"selection": selected, "token": preview["add"]["token"]})
    assert result.status_code == 409
    async with sec_db() as db:
        assert not await db.scalar(select(Series))


async def test_separate_book_does_not_change_its_paused_parent(
    authenticated_client,
    published,
    sec_db,
    reader,  # noqa: F811
):
    async with sec_db.begin() as db:
        parent = Series(title="Thor", sort_title="Thor", monitored=False)
        db.add(parent)
        await db.flush()
        db.add(
            SeriesExternalIdentity(
                series_id=parent.id,
                identity_namespace="locg",
                external_id="108391",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        parent_id = parent.id
        row = await db.get(WhatsNewReleaseCache, published)
        book = {
            **row.payload["issues"][0],
            "title": "Thor by Straczynski & Gillen Omnibus HC",
            "issue_number": None,
            "locg_issue_id": 9827427,
            "locg_url": "https://leagueofcomicgeeks.com/comic/9827427/thor-hc",
        }
        row.payload = {**row.payload, "issues": [book]}
    selected = await offer(authenticated_client)
    assert selected and selected["release_id"] == 9827427
    preview = (await post(authenticated_client, PREVIEW, selected)).json()
    assert preview["edition"] and preview["issue_count"] == 1
    response = await post(
        authenticated_client, ADD, {"selection": selected, "token": preview["add"]["token"]}
    )
    assert response.status_code == 201, response.text
    assert response.json()["id"] != parent_id
    reader.catalog.assert_not_awaited()
    async with sec_db() as db:
        assert not (await db.get(Series, parent_id)).monitored
        assert (await db.scalars(select(SeriesExternalIdentity))).one().series_id == parent_id
        assert (await db.scalars(select(Issue))).one().series_id == response.json()["id"]
    assert not await offer(authenticated_client)
