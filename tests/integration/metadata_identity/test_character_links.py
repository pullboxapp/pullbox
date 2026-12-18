"""Only explicit IDs supplied by verified character profiles join local issue lists."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from unittest.mock import ANY, AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update

from pullbox.api.deps import get_db_dep, require_auth
from pullbox.api.v1 import covers
from pullbox.core.metadata_identity import IdentityNamespace, MetadataSource
from pullbox.models import Issue, LibraryCharacter
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.providers.metadata.gcd_local_contents import read_contents
from pullbox.providers.metadata.metron_normalization import character
from pullbox.services import character_profiles, character_registry
from pullbox.services.metadata_issue_collection import save_issue_catalog
from pullbox.services.metadata_issue_contents import save_index
from tests.integration.metadata_identity.test_character_providers import linked_catalog
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import seed


def names(key, name):
    return dict(list_choices={"characters": (name,)}, resource_ids={"characters": (key,)})


@pytest.fixture
async def linked(identity_probe_db, tmp_path, monkeypatch):
    _, factory, _ = identity_probe_db
    sid, iid, bundle = await seed(factory, count=2)
    attrs = dict(verification_state="verified", evidence_kind="user_selection")
    with closing(sqlite3.connect(linked_catalog(tmp_path / "catalog.db"))) as db:
        db.row_factory = sqlite3.Row
        contents = read_contents(db, 9000)
    async with factory.begin() as db:
        other = await db.scalar(select(Issue.id).where(Issue.id != iid))
        for ns, parent, external in (("comicvine", "84", "83"), ("gcd", "2999", "9000")):
            db.add(
                SeriesExternalIdentity(
                    series_id=sid, external_id=parent, identity_namespace=ns, **attrs
                )
            )
            db.add(
                IssueExternalIdentity(
                    issue_id=iid, external_id=external, identity_namespace=ns, **attrs
                )
            )
        db.add(
            IssueExternalIdentity(
                issue_id=other, external_id="85", identity_namespace="comicvine", **attrs
            )
        )
        await db.flush()
        # The Metron and GCD IDs happen to be the same. That is not a crosswalk.
        metron = bundle.issues[0].model_copy(update=names("60", "Lee"))
        cv = metron.model_copy(
            update=dict(
                **names("67", "Other spelling"),
                source=MetadataSource.COMICVINE_API,
                identity_namespace=IdentityNamespace.COMICVINE,
                external_id="83",
                series_external_id="84",
            )
        )
        await save_issue_catalog(db, iid, [metron, cv])
        await save_issue_catalog(db, other, [cv.model_copy(update={"external_id": "85"})])
        await save_index(db, iid, "gcd_local", "9000", "2999", contents)
        cast = await character_registry.cast(db, iid)
        ids = {r.source: r.id for r in cast}
    load = AsyncMock(return_value=character({"id": 60, "name": "Lee", "cv_id": 67, "gcd_id": 60}))
    monkeypatch.setattr(character_profiles, "load_metron", load)

    async def session():
        async with factory() as db:
            yield db

    app = FastAPI()
    app.include_router(covers.router, prefix="/api/v1")
    app.dependency_overrides[get_db_dep] = session
    app.dependency_overrides[require_auth] = lambda: object()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test/api/v1/characters/"
    ) as client:
        yield client, factory, ids, load, iid, bundle.issues[0], contents[1]


async def test_explicit_links_both_directions_preserve_credits_and_local_defaults(linked):
    client, _, ids, load, iid, _, _ = linked
    metron, gcd, cv = ids["metron_api"], ids["gcd_local"], ids["comicvine_api"]
    assert (await client.get(f"{gcd}")).json()["identity_links"] == []
    assert (await client.get(f"{metron}/issues?include_linked=true")).json()["total"] == 1
    load.assert_not_awaited()
    links = (await client.get(str(metron))).json()["identity_links"]
    assert [(link["field"], link["target"]["id"]) for link in links] == [
        ("cv_id", cv),
        ("gcd_id", gcd),
    ]
    assert all(link["metron"]["id"] == metron for link in links)
    assert links[1]["target"]["universe_id"] == "70"
    assert (await client.get(f"{metron}/issues")).json()["total"] == 1
    for key in (metron, cv, gcd):
        details = (await client.get(str(key))).json()
        assert details["identity_links"] == links and details["id"] == key
        result = (await client.get(f"{key}/issues?include_linked=true&limit=1")).json()
        assert result["total"] == 2 and result["has_more"]
        (first,) = result["items"]
        assert first["id"] == iid and first["character_ids"] == sorted(ids.values())
        assert first["appearance_count"] == 1 and first["roles"] == ["featured"]
        page = (await client.get(f"{key}/issues?include_linked=true&offset=1")).json()
        assert page["items"][0]["character_ids"] == [cv]
    (filtered,) = (await client.get(f"{cv}/issues?include_linked=true&role=featured")).json()[
        "items"
    ]
    assert filtered["character_ids"] == [gcd] and filtered["appearance_count"] == 1
    assert details["relationships"]["characters"][0]["kind"] == "alias of"
    load.assert_awaited_once_with(ANY, "60")


async def test_issue_cast_groups_confirmed_profiles_and_keeps_every_credit(linked):
    client, factory, ids, load, iid, _, _ = linked
    metron, gcd, cv = ids["metron_api"], ids["gcd_local"], ids["comicvine_api"]
    path = f"http://test/api/v1/issues/{iid}/characters"
    load.return_value = character(
        {
            "id": 60,
            "name": "Lee",
            "cv_id": 67,
            "gcd_id": 60,
            "alias": ["Alias"],
            "desc": "From Metron",
            "image": "https://static.metron.cloud/media/character/2025/01/02/person.jpg",
        }
    )
    before = (await client.get(path)).json()
    assert len(before) == 3
    assert {p["id"] for p in before} == set(ids.values())
    load.assert_not_awaited()
    await client.get(str(metron))
    (member,) = (await client.get(path)).json()
    assert member["id"] == cv and member["name"] == "Other spelling"
    assert member["roles"] == ["featured"]
    assert member["alternate_name"] is None  # Neither an alias nor a credited name is an alternate.
    assert {p["id"] for p in member["identities"]} == set(ids.values())
    assert member["credits"] == (await client.get(f"{path}?grouped=false")).json()
    assert len(member["credits"]) == 4
    first, second = (x for x in member["credits"] if x["id"] == gcd)
    assert first["content_id"] is not None and first["content_id"] == second["content_id"]
    assert first["name"] == "Alias" and first["name_external_id"] == "6"
    assert first["teams"][0]["name"] == "Watch" and first["is_flashback"]
    assert second["is_death"] and second["is_origin"]
    assert member["portrait_url"] == f"/api/v1/characters/{metron}/portrait"
    assert member["description"] == "From Metron"
    assert member["field_sources"] == {
        "name": "comicvine_api",
        "description": "metron_api",
        "portrait_url": "metron_api",
    }
    async with factory() as db:
        other = await db.scalar(select(Issue.id).where(Issue.id != iid))
    (solo,) = (await client.get(f"http://test/api/v1/issues/{other}/characters")).json()
    assert [c["id"] for c in solo["credits"]] == [cv]
    assert solo["roles"] == [] and solo["description"] == "From Metron"
    assert solo["portrait_url"] == member["portrait_url"]
    load.assert_awaited_once()


async def test_cast_and_profile_share_field_priority_without_changing_identity(linked):
    client, factory, ids, load, iid, _, _ = linked
    metron, gcd, cv = ids["metron_api"], ids["gcd_local"], ids["comicvine_api"]
    await client.get(str(metron))
    async with factory.begin() as db:
        await db.execute(
            update(MetadataSourceConfig)
            .where(MetadataSourceConfig.source == "gcd_local")
            .values(domain_priorities={"core": 0})
        )
        await db.execute(
            update(LibraryCharacter)
            .where(LibraryCharacter.id == cv)
            .values(alternate_name="Other", description="From Comic Vine")
        )
        await db.execute(
            update(LibraryCharacter).where(LibraryCharacter.id == gcd).values(description="  ")
        )
    path = f"http://test/api/v1/issues/{iid}/characters"
    (member,) = (await client.get(path)).json()
    assert member["id"] == gcd and member["name"] == "Lee" and member["universe_id"] == "70"
    assert member["alternate_name"] == "Other" and member["description"] == "From Comic Vine"
    assert member["field_sources"] == {
        "name": "gcd_local",
        "alternate_name": "comicvine_api",
        "description": "comicvine_api",
    }
    for key in (metron, cv, gcd):
        details = (await client.get(str(key))).json()
        assert details["id"] == key
        assert details["presentation"] == {k: member[k] for k in details["presentation"]}
        assert details["presentation"]["field_sources"] == member["field_sources"]
    async with factory.begin() as db:
        await db.execute(
            update(MetadataSourceConfig)
            .where(MetadataSourceConfig.source == "gcd_local")
            .values(domain_priorities={}, priority=0)
        )
    assert (await client.get(path)).json() == [member]
    async with factory.begin() as db:
        await db.execute(
            update(MetadataSourceConfig)
            .where(MetadataSourceConfig.source == "gcd_local")
            .values(enabled=False)
        )
    (changed,) = (await client.get(path)).json()
    assert changed["name"] == "Other spelling" and changed["credits"] == member["credits"]
    load.assert_awaited_once()


async def test_only_checked_current_ids_survive_link_changes(linked):
    client, factory, ids, load, _, _, _ = linked
    metron, cv, gcd = ids["metron_api"], ids["comicvine_api"], ids["gcd_local"]
    # An unchecked profile or loosely related attribution text isn't evidence.
    async with factory.begin() as db:
        await db.execute(
            update(LibraryCharacter)
            .where(LibraryCharacter.id == metron)
            .values(relationships={"cv_id": "67"})
        )
    assert (await client.get(str(cv))).json()["identity_links"] == []
    assert (await client.get(f"{metron}/issues?include_linked=true")).json()["total"] == 1
    load.assert_not_awaited()
    assert len((await client.get(str(metron))).json()["identity_links"]) == 2
    async with factory.begin() as db:
        await db.execute(
            update(IssueExternalIdentity)
            .where(IssueExternalIdentity.identity_namespace == "gcd")
            .values(verification_state="stale")
        )
    (remaining,) = (await client.get(str(metron))).json()["identity_links"]
    assert remaining["target"]["id"] == cv
    assert (await client.get(f"{gcd}/issues?include_linked=true")).status_code == 404
    async with factory.begin() as db:
        await db.execute(
            update(LibraryCharacter)
            .where(LibraryCharacter.id == metron)
            .values(relationships={"cv_id": "67x", "attribution": [{"cv_id": "67"}]})
        )
    for key in (metron, cv):
        assert (await client.get(str(key))).json()["identity_links"] == []
    assert (await client.get(f"{metron}/issues?include_linked=true")).json()["total"] == 1
    load.assert_awaited_once()


async def test_conflicting_claims_do_not_cross_link_and_unlink_removes_evidence(linked):
    client, factory, ids, load, iid, profile, _ = linked
    metron, cv, gcd = ids["metron_api"], ids["comicvine_api"], ids["gcd_local"]
    await client.get(str(metron))
    async with factory.begin() as db:
        current = profile.model_copy(
            update={
                "list_choices": {"characters": ("Lee", "Second")},
                "resource_ids": {"characters": ("60", "91")},
            }
        )
        await save_issue_catalog(db, iid, [current])
        await db.execute(
            update(LibraryCharacter)
            .where(LibraryCharacter.external_id == "91")
            .values(relationships={"cv_id": "67"}, checked_at=datetime.now(UTC))
        )
    assert (await client.get(str(cv))).json()["identity_links"] == []
    (remaining,) = (await client.get(str(metron))).json()["identity_links"]
    assert remaining["target"]["id"] == gcd
    entries = (await client.get(f"http://test/api/v1/issues/{iid}/characters")).json()
    assert len(entries) == 3
    assert [row["id"] for row in entries if len(row["credits"]) > 1] == [metron]
    assert (await client.get(f"{metron}/issues?include_linked=true")).json()["total"] == 1
    async with factory.begin() as db:
        await db.execute(
            delete(SeriesExternalIdentity).where(
                SeriesExternalIdentity.identity_namespace == "metron"
            )
        )
    assert (await client.get(str(gcd))).json()["identity_links"] == []
    assert (await client.get(f"{metron}/issues?include_linked=true")).status_code == 404
    load.assert_awaited_once()


async def test_no_alias_name_or_ambiguous_universe_matches(linked):
    client, factory, ids, load, iid, _, entry = linked
    metron, gcd = ids["metron_api"], ids["gcd_local"]
    load.return_value = character({"id": 60, "name": "Lee", "gcd_id": 6})
    assert (await client.get(str(metron))).json()["identity_links"] == []
    async with factory.begin() as db:
        await db.execute(
            update(LibraryCharacter)
            .where(LibraryCharacter.id == metron)
            .values(relationships={"gcd_id": "60"})
        )
        other = await db.scalar(select(Issue.id).where(Issue.id != iid))
        db.add(
            IssueExternalIdentity(
                issue_id=other,
                identity_namespace="gcd",
                external_id="9001",
                verification_state="verified",
                evidence_kind="user_selection",
            )
        )
        await db.flush()
        item = next(a for a in entry.appearances if a.kind == "characters")
        item = item.model_copy(update={"universe_external_id": "71"})
        await save_index(
            db,
            other,
            "gcd_local",
            "9001",
            "2999",
            (entry.model_copy(update={"appearances": (item,)}),),
        )
    for key in (metron, gcd):
        assert (await client.get(str(key))).json()["identity_links"] == []
        assert (await client.get(f"{key}/issues?include_linked=true")).json()["total"] == 1
    entries = (await client.get(f"http://test/api/v1/issues/{iid}/characters")).json()
    assert len(entries) == 3 and all(len(row["identities"]) == 1 for row in entries)
