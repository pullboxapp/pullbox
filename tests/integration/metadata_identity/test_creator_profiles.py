"""Provider details may connect verified profiles, never rewrite library credits."""

import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import select

from pullbox.models import CreatorProfile, IssueCreator
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services.creator_registry import index_credits, locg_stories
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import seed
from tests.unit.test_locg_contents import detail, story


def test_linked_people_keep_their_own_artwork_in_cached_credits():
    from pullbox.providers.metadata.locg import IssueDetails

    def card(key, image):
        return story(key, "Story", "Hero").replace(
            '<div class="role">Writer',
            '<div class="avatar"><img src="https://s3.amazonaws.com/comicgeeks/people/avatars/'
            f'medium-{image}.jpg?x=1"></div><div class="role">Writer',
        )

    data = detail('<section id="stories">' + card(1, 1) + card(2, 1) + "</section>")
    cached = IssueDetails.model_validate_json(data.model_dump_json(exclude_none=True))
    first, second = locg_stories(cached.contents)
    assert first.resource_url == "https://leagueofcomicgeeks.com/people/1/name"
    assert first.image_url == "https://s3.amazonaws.com/comicgeeks/people/avatars/medium-1.jpg"
    assert second.image_url is None


def test_portraits_match_the_person_not_the_first_image_in_a_billing_group():
    body = story(1, "Story", "Hero").replace(
        '<section id="creators-1">',
        '<section id="creators-1">'
        '<div class="avatar"><img src="https://s3.amazonaws.com/comicgeeks/people/'
        'avatars/medium-1.jpg"></div>'
        '<div class="avatar"><img data-src="https://s3.amazonaws.com/comicgeeks/people/'
        'avatars/medium-2.jpg?t=1"></div>'
        '<div class="col-auto"><div class="role">Artist</div>'
        '<div class="name"><a href="/people/2/art">Artist 2</a></div></div>',
    )
    data = detail('<section id="stories">' + body + "</section>")
    assert {c.person_id: c.image_url for c in locg_stories(data.contents)} == {
        k: f"https://s3.amazonaws.com/comicgeeks/people/avatars/medium-{k}.jpg" for k in ("1", "2")
    }


def test_metron_creator_explicit_references_only():
    from pullbox.providers.metadata import metron_normalization as normalize

    row = dict(
        id=45,
        name="Writer",
        alias=["Alias"],
        desc="Bio",
        cv_id=71,
        gcd_id=72,
        image="https://static.metron.cloud/media/creator/45.jpg",
        resource_url="https://metron.cloud/creator/writer/",
    )
    person = normalize.creator(row)
    assert (person.external_id, person.cv_id, person.gcd_id) == ("45", "71", "72")
    assert (person.biography, person.aliases) == ("Bio", ["Alias"])
    assert person.image_url == row["image"]
    assert person.resource_url == row["resource_url"]
    assert not normalize.creator(dict(row, image="https://example.org/45.jpg")).image_url
    with pytest.raises(ValueError):
        normalize.creator(dict(row, cv_id=True))


def test_gcd_person_not_name_authority():
    from pullbox.providers.metadata.gcd_creator_registry import read_creator_profile

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
        CREATE TABLE gcd_creator (id INTEGER PRIMARY KEY, gcd_official_name TEXT,
                                  bio TEXT, deleted INTEGER);
        CREATE TABLE gcd_creator_name_detail (id INTEGER PRIMARY KEY, name TEXT,
                                              creator_id INTEGER, deleted INTEGER);
        INSERT INTO gcd_creator VALUES (15847,'Writer','Profile',0),(4,'Removed','Other',1);
        INSERT INTO gcd_creator_name_detail VALUES
          (18098,'Writer',15847,0),(2,'Alias',15847,0),(3,'Removed',15847,1),(15847,'Another',4,0);
        """)
        person = read_creator_profile(db, 15847)
        assert (person.external_id, person.name, person.biography, person.aliases) == (
            "15847",
            "Writer",
            "Profile",
            ["Alias"],
        )
        assert read_creator_profile(db, 18098) is None
        assert read_creator_profile(db, 4) is None


async def setup(factory):
    from pullbox.schemas.creator import billing

    sid, iid, bundle = await seed(factory)
    async with factory.begin() as db:
        for provider, person in (
            ("comicvine", "71"),
            ("gcd", "72"),
            ("locg", "71"),
            ("metron", "45"),
        ):
            attrs = dict(
                identity_namespace=provider,
                verification_state="verified",
                evidence_kind="user_selection",
            )
            key = "100"
            parent = "42"
            if provider != "metron":
                db.add(SeriesExternalIdentity(series_id=sid, external_id=parent, **attrs))
                db.add(IssueExternalIdentity(issue_id=iid, external_id=key, **attrs))
                await db.flush()
            else:
                key = bundle.issues[0].external_id
                parent = bundle.series.external_id
            source = dict(
                comicvine="comicvine_api", gcd="gcd_local", locg="locg", metron="metron_api"
            )[provider]
            credits = billing(person, "Same Name", "Writer")
            if provider == "metron":
                credits += billing("46", "Same Name", "Writer")
            await index_credits(db, iid, source, key, parent, credits)
        return {
            (p.namespace, p.external_id): p.id for p in await db.scalars(select(CreatorProfile))
        }


async def test_profile_matches_unique_verified_claims_in_both_directions(
    identity_probe_db, monkeypatch
):
    from pullbox.providers.metadata import metron_normalization as normalize
    from pullbox.services import creator_profiles as profiles

    _, factory, _ = identity_probe_db
    ids = await setup(factory)
    mid, cv, gcd, locg = (
        ids[k] for k in (("metron", "45"), ("comicvine", "71"), ("gcd", "72"), ("locg", "71"))
    )
    calls = []

    async def fetch(db, namespace, key):
        calls.append((namespace, key))
        await db.rollback()
        return normalize.creator(
            dict(
                id=int(key),
                name="Metron Writer",
                cv_id=71,
                gcd_id=72 if key == "45" else None,
                alias=["Nom"],
                desc="Bio",
            )
        )

    monkeypatch.setattr(profiles, "_fetch", fetch)
    async with factory() as db:
        assert {p.id for p in await profiles.group(db, mid)} == {mid}
        for _ in range(2):
            p = await profiles.details(db, mid)
            assert (p.name, p.aliases, p.biography) == ("Metron Writer", ["Nom"], "Bio")
            assert p.checked_at
        assert calls == [("metron", "45")]
        for ref in (mid, cv, gcd):
            assert {p.id for p in await profiles.group(db, ref)} == {mid, cv, gcd}
        assert {p.id for p in await profiles.group(db, locg)} == {locg}
        await profiles.details(db, ids["metron", "46"])
        assert {p.id for p in await profiles.group(db, cv)} == {cv}
        assert {p.id for p in await profiles.group(db, mid)} == {mid, gcd}
        assert not await db.scalar(select(IssueCreator.creator_id))
        link = await db.scalar(
            select(IssueExternalIdentity).where(IssueExternalIdentity.identity_namespace == "gcd")
        )
        await db.delete(link)
        await db.flush()
        assert not await profiles.group(db, gcd)
        assert {p.id for p in await profiles.group(db, mid)} == {mid}


async def test_endpoint_presents_explicit_links_and_keeps_source_credits(
    identity_probe_db, monkeypatch
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from pullbox.api.deps import get_db_dep, require_auth
    from pullbox.api.v1 import covers
    from pullbox.schemas.creator import CreatorDetails
    from pullbox.services import creator_profiles

    _, factory, _ = identity_probe_db
    ids = await setup(factory)
    mid = ids["metron", "45"]
    cv = ids["comicvine", "71"]
    app = FastAPI()
    app.include_router(covers.router, prefix="/api/v1")

    async def session():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_db_dep] = session
    app.dependency_overrides[require_auth] = lambda: object()
    calls = []

    async def fetch(db, namespace, key):
        calls.append((namespace, key))
        await db.rollback()
        return CreatorDetails(
            external_id="45", name="Writer", biography="Bio", aliases=["Alias"], cv_id="71"
        )

    monkeypatch.setattr(creator_profiles, "_fetch", fetch)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test/api/v1/creators/"
    ) as client:
        assert (await client.get("99999")).status_code == 404
        assert (await client.get(str(cv))).json()["identity_links"] == []
        assert not calls
        primary = (await client.get(str(mid))).json()
        reverse = (await client.get(str(cv))).json()
        assert (
            primary["identity_links"]
            == reverse["identity_links"]
            == [
                {
                    "field": "cv_id",
                    "metron_id": mid,
                    "target_id": cv,
                    "namespace": "comicvine",
                    "external_id": "71",
                }
            ]
        )
        assert reverse["presentation"]["biography"] == "Bio"
        assert reverse["presentation"]["aliases"] == ["Alias"]
        assert reverse["name"] == "Same Name"
        assert calls == [("metron", "45")]


async def test_profile_rechecks_identity_after_io(identity_probe_db, monkeypatch):
    from pullbox.providers.metadata import metron_normalization as normalize
    from pullbox.services import creator_profiles as profiles

    _, factory, _ = identity_probe_db
    ids = await setup(factory)

    async def fetch(db, namespace, key):
        await db.rollback()
        async with factory.begin() as other:
            link = await other.scalar(
                select(IssueExternalIdentity).where(
                    IssueExternalIdentity.identity_namespace == "metron"
                )
            )
            await other.delete(link)
        return normalize.creator(dict(id=int(key), name="Unlinked", cv_id=71))

    monkeypatch.setattr(profiles, "_fetch", fetch)
    async with factory() as db:
        assert not await profiles.details(db, ids["metron", "45"])
        assert not (await db.get(CreatorProfile, ids["metron", "45"])).checked_at
