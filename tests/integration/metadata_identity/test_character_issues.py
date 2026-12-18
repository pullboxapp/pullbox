"""The reverse lookup uses only verified local credits, never a name match."""

from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, update

from pullbox.api.deps import get_db_dep, require_auth
from pullbox.api.v1 import covers
from pullbox.models import Issue, IssueContent, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services import character_profiles, character_registry
from pullbox.services.metadata_issue_contents import save_index
from tests.integration.metadata_identity.test_character_registry import (
    cast,  # noqa: F401
    story,
)
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)


@pytest.fixture
async def lookup(cast, monkeypatch):  # noqa: F811
    factory, _, iid, _, _ = cast
    async with factory() as db:
        rows = await character_registry.cast(db, iid, include_supplemental=True)
        ids = {(r.source, r.universe_id): r.id for r in rows}

    async def session():
        async with factory() as db:
            yield db

    app = FastAPI()
    app.include_router(covers.router, prefix="/api/v1")
    app.dependency_overrides[get_db_dep] = session
    app.dependency_overrides[require_auth] = lambda: object()
    fetch = AsyncMock(side_effect=AssertionError("Lookup must not request a profile"))
    monkeypatch.setattr(character_profiles, "load_metron", fetch)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test/api/v1/characters/"
    ) as client:
        yield client, factory, iid, ids
    fetch.assert_not_awaited()


async def test_roles_and_supplements_are_scoped_to_one_incarnation(lookup):
    client, _, iid, ids = lookup
    url = f"{ids['locg', '745']}/issues"
    response = await client.get(url)
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 1
    (row,) = data["items"]
    assert row["id"] == iid and row["appearance_count"] == 2
    assert row["roles"] == ["Cameo", "Main"] and row["supplemental_count"] == 0
    (cameo,) = (await client.get(url, params={"role": " cameo "})).json()["items"]
    assert cameo["roles"] == ["Cameo"] and cameo["appearance_count"] == 1
    assert (await client.get(url, params={"role": "Main%"})).json()["total"] == 0

    preview = f"{ids['locg', '1']}/issues"
    assert (await client.get(preview)).json()["total"] == 0
    (extra,) = (await client.get(preview, params={"include_supplemental": True})).json()["items"]
    assert extra["id"] == iid and extra["supplemental_count"] == extra["appearance_count"] == 1
    metron = f"{ids['metron_api', None]}/issues"
    (credit,) = (await client.get(metron)).json()["items"]
    assert credit["roles"] == [] and credit["appearance_count"] == 1
    assert (await client.get(metron, params={"role": "Main"})).json()["total"] == 0


async def test_repeated_story_credits_keep_roles_but_count_once(lookup):
    client, factory, iid, ids = lookup
    cid = ids["locg", "745"]

    def repeated(entry):
        (credit,) = entry.appearances
        return entry.model_copy(
            update={
                "appearances": (
                    credit,
                    credit.model_copy(update={"external_id": "94242"}),
                    credit.model_copy(update={"external_id": "94243", "role": "Supporting"}),
                )
            }
        )

    async with factory.begin() as db:
        await save_index(
            db,
            iid,
            "locg",
            "123",
            "402",
            (
                repeated(story(1, "745")),
                story(2, "745", role="Cameo"),
                story(3, "1", "preview"),
                repeated(story(4, "745", "preview")),
            ),
        )
    async with factory() as db:
        raw = await character_registry.cast(db, iid, include_supplemental=True)
        assert len([credit for credit in raw if credit.id == cid]) == 7

    url = f"{cid}/issues"
    (main,) = (await client.get(url)).json()["items"]
    assert main["appearance_count"] == 2
    assert main["roles"] == ["Cameo", "Main", "Supporting"]
    (filtered,) = (await client.get(url, params={"role": "Main"})).json()["items"]
    assert filtered["appearance_count"] == 1 and filtered["roles"] == ["Main"]
    (all_credits,) = (await client.get(url, params={"include_supplemental": True})).json()["items"]
    assert all_credits["appearance_count"] == 3
    assert all_credits["supplemental_count"] == 1


async def test_pagination_is_by_distinct_library_issue_across_series(lookup):
    client, factory, iid, ids = lookup
    attrs = dict(
        identity_namespace="locg", verification_state="verified", evidence_kind="user_selection"
    )
    async with factory.begin() as db:
        series = Series(title="The Annual", sort_title="Annual", year_start=2025)
        db.add(series)
        await db.flush()
        db.add(SeriesExternalIdentity(series_id=series.id, external_id="403", **attrs))
        for external, number in (("124", "13B"), ("125", "13A")):
            issue = Issue(series_id=series.id, issue_number=13, issue_number_text=number)
            db.add(issue)
            await db.flush()
            db.add(IssueExternalIdentity(issue_id=issue.id, external_id=external, **attrs))
            await db.flush()
            await save_index(
                db,
                issue.id,
                "locg",
                external,
                "403",
                (story(1, "745"), story(2, "745"), story(3, "745", "preview")),
            )
    url = f"{ids['locg', '745']}/issues"
    response = await client.get(url, params={"limit": 2})
    assert response.status_code == 200
    first = response.json()
    assert first["total"] == 3 and first["has_more"]
    assert [x["issue_number_text"] for x in first["items"]] == ["13A", "13B"]
    for row in first["items"]:
        assert row["series_title"] == "The Annual" and row["series_year"] == 2025
        assert row["roles"] == ["Main"] and row["appearance_count"] == 2
    second = (await client.get(url, params={"limit": 2, "offset": 2})).json()
    assert second["total"] == 3 and not second["has_more"]
    assert [x["id"] for x in second["items"]] == [iid]
    empty = (await client.get(url, params={"offset": 3})).json()
    assert empty["items"] == [] and empty["total"] == 3 and not empty["has_more"]
    page = (await client.get(url, params={"include_supplemental": True})).json()
    assert page["total"] == 3 and page["items"][0]["appearance_count"] == 3
    assert page["items"][0]["supplemental_count"] == 1
    assert (await client.get(f"{ids['metron_api', None]}/issues")).json()["total"] == 1
    async with factory.begin() as db:
        await db.execute(
            update(SeriesExternalIdentity)
            .where(SeriesExternalIdentity.series_id == series.id)
            .values(verification_state="stale")
        )
    assert (await client.get(url)).json()["total"] == 1


async def test_lookup_rejects_invalid_filters_and_unlinked_ids(lookup):
    client, factory, _, ids = lookup
    url = f"{ids['locg', '745']}/issues"
    for params in ({"limit": 0}, {"limit": 501}, {"offset": -1}, {"role": "   "}):
        assert (await client.get(url, params=params)).status_code == 422
    for invalid in (0, 2**31):
        assert (await client.get(f"{invalid}/issues")).status_code == 422
    assert (await client.get(url, params={"role": "a\x00b"})).status_code == 422
    assert (await client.get("9999999/issues")).status_code == 404
    async with factory.begin() as db:
        await db.execute(
            delete(IssueExternalIdentity).where(IssueExternalIdentity.identity_namespace == "locg")
        )
    assert (await client.get(url)).status_code == 404


async def test_unclassified_story_is_not_an_issue_level_credit(lookup):
    client, factory, iid, ids = lookup
    async with factory.begin() as db:
        await db.execute(
            update(IssueContent).where(IssueContent.issue_id == iid).values(content_kind=None)
        )
    url = f"{ids['locg', '745']}/issues"
    assert (await client.get(url)).json()["total"] == 0
    (row,) = (await client.get(url, params={"include_supplemental": True})).json()["items"]
    assert row["supplemental_count"] == row["appearance_count"] == 2


async def test_changed_story_binding_is_not_an_appearance_in_either_direction(lookup):
    client, factory, iid, ids = lookup
    async with factory.begin() as db:
        await db.execute(
            update(IssueContent).where(IssueContent.issue_id == iid).values(issue_external_id="456")
        )
    async with factory() as db:
        rows = await character_registry.cast(db, iid, include_supplemental=True)
        assert [r.id for r in rows] == [ids["metron_api", None]]
    assert (await client.get(f"{ids['locg', '745']}/issues")).status_code == 404
    assert (
        await client.get(f"{ids['locg', '1']}/issues?include_supplemental=true")
    ).status_code == 404
