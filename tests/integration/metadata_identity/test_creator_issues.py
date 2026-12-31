"""Backfill verified local credits and navigate them without provider reads."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, select, update

from pullbox.api.deps import get_db_dep, require_auth
from pullbox.api.v1 import covers
from pullbox.models import (
    ContentCredit,
    Creator,
    CreatorCredit,
    CreatorProfile,
    Issue,
    IssueContent,
    IssueCreator,
    Series,
)
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.models.metadata_identity import SeriesExternalIdentity as Parent
from pullbox.services import creator_profiles
from tests.integration.metadata_identity.test_creator_profiles import setup
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)
from tests.integration.metadata_identity.test_series_refresh import seed


@pytest.fixture
async def lookup(identity_probe_db, monkeypatch):
    _, factory, _ = identity_probe_db
    app = FastAPI()
    app.include_router(covers.router, prefix="/api/v1")

    async def session():
        async with factory() as db:
            yield db

    app.dependency_overrides[get_db_dep] = session
    app.dependency_overrides[require_auth] = lambda: object()
    fetch = AsyncMock(side_effect=AssertionError("Must use saved identities only"))
    monkeypatch.setattr(creator_profiles, "_fetch", fetch)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test/api/v1/creators/"
    ) as client:
        yield factory, client
    fetch.assert_not_awaited()


def attrs(ns):
    return dict(
        identity_namespace=ns, verification_state="verified", evidence_kind="user_selection"
    )


async def evidence(factory):
    sid, iid, _ = await seed(factory)
    async with factory.begin() as db:
        (await db.get(Series, sid)).comicvine_id = 42
        (await db.get(Issue, iid)).comicvine_id = 100
        for ns in ("comicvine", "locg", "gcd"):
            db.add(Parent(series_id=sid, external_id="42", **attrs(ns)))
            db.add(Link(issue_id=iid, external_id="100", **attrs(ns)))
        for key in (None, 71):
            p = Creator(name="Writer", comicvine_id=key)
            db.add(p)
            await db.flush()
            db.add(
                IssueCreator(
                    issue_id=iid, creator_id=p.id, role="writer, cover" if key else "artist"
                )
            )
        for num, (source, kind) in enumerate(
            [("locg", "story"), ("locg", "preview"), ("gcd_local", "story"), ("locg", "story")], 1
        ):
            entry = IssueContent(
                issue_id=iid,
                source=source,
                external_id=str(num),
                issue_external_id="100",
                series_external_id="42" if num != 4 else "999",
                sequence_number=num,
                content_type="comic story" if kind == "story" else "story excerpt",
                content_kind=kind,
                title_inferred=False,
                page_count_uncertain=False,
            )
            db.add(entry)
            await db.flush()
            if source == "locg":
                db.add(
                    ContentCredit(
                        content_id=entry.id,
                        position=0,
                        role="Writer" if num == 1 else "Editor",
                        linked_person_id="71",
                        literal_text="Writer",
                        credit_scope="story",
                    )
                )
                db.add(
                    ContentCredit(
                        content_id=entry.id, position=1, role="Artist", literal_text="Writer"
                    )
                )
            else:
                for pos in (0, 1):
                    db.add(
                        ContentCredit(
                            content_id=entry.id,
                            position=pos,
                            role="script",
                            external_id=str(10 + pos),
                            creator_external_id=str(71 + pos),
                            name_external_id="316",
                            role_external_id="9",
                            creator_name="Writer",
                            credited_as="Byline",
                            uncertain=bool(pos),
                        )
                    )
    return sid, iid


async def test_creator_coverage_across_providers(lookup, monkeypatch):
    from pullbox.schemas.creator import billing
    from pullbox.services import character_discovery
    from pullbox.services.creator_registry import index_credits

    factory, _ = lookup
    sid, iid = await evidence(factory)
    monkeypatch.setattr(
        character_discovery, "_sources", AsyncMock(return_value={"gcd_local": (1, 1)})
    )

    # A single story credit cannot resolve both same-name library entries.
    async with factory.begin() as db:

        async def targets():
            plan = await character_discovery.preview(
                db, sid, 1, page=None, creators=True, missing_coverage=True
            )
            assert not plan.online
            return [(t["id"], t["source"], t["mode"]) for t in plan.targets]

        expected = [(iid, "gcd_local", "saved")]
        assert await targets() == expected
        entries = ()
        for scope in ("preview", "supplement", "story"):
            entries += billing("71", "Writer", "Writer", scope=scope)
            await index_credits(db, iid, "locg", "100", "42", entries)
            assert await targets() == expected
        await db.execute(
            delete(IssueCreator).where(
                IssueCreator.issue_id == iid,
                IssueCreator.creator_id.in_(select(Creator.id).where(Creator.comicvine_id == 71)),
            )
        )
        await db.execute(
            update(IssueCreator).where(IssueCreator.issue_id == iid).values(role="writer")
        )
        assert await targets() == []
        await db.execute(
            update(Link)
            .where(Link.issue_id == iid, Link.identity_namespace == "locg")
            .values(verification_state="stale")
        )
        assert await targets() == expected


async def test_index_uses_explicit_people_and_bound_parents_only(lookup, monkeypatch):
    from pullbox.services import creator_index
    from pullbox.services.creator_index import index_saved

    monkeypatch.setattr(creator_index, "_BATCH", 1)
    factory, client = lookup
    sid, iid = await evidence(factory)
    assert not (await index_saved(factory, series_id=sid + 1, apply=True)).credits
    preview = await index_saved(factory)
    assert preview.issues == 1 and preview.credits == 5
    async with factory() as db:
        assert not await db.scalar(select(CreatorProfile.id))
    assert await index_saved(factory, series_id=sid, apply=True) == preview
    assert not (await index_saved(factory, apply=True)).credits
    async with factory() as db:
        ids = {(p.namespace, p.external_id): p.id for p in await db.scalars(select(CreatorProfile))}
        assert set(ids) == {("comicvine", "71"), ("gcd", "71"), ("locg", "71")}
        assert sorted(await db.scalars(select(IssueCreator.role))) == ["artist", "writer, cover"]
        assert (
            await db.execute(
                select(CreatorCredit.name_id, CreatorCredit.credited_as, CreatorCredit.role).where(
                    CreatorCredit.source == "gcd_local"
                )
            )
        ).one() == ("316", "Byline", "writer")
    cv = ids["comicvine", "71"]
    (row,) = (await client.get(f"{cv}/issues")).json()["items"]
    assert row["id"] == iid and row["roles"] == ["cover", "writer"]
    assert row["creator_ids"] == [cv]
    path = f"{ids['locg', '71']}/issues"
    (primary,) = (await client.get(path)).json()["items"]
    assert primary["roles"] == ["writer"]
    (all_credits,) = (await client.get(path, params={"include_supplemental": True})).json()["items"]
    assert all_credits["roles"] == ["editor", "writer"]
    assert (await client.get(path, params={"role": "editor"})).json()["total"] == 0
    async with factory.begin() as db:
        await db.execute(
            update(Parent)
            .where(Parent.identity_namespace == "locg")
            .values(verification_state="stale")
        )
    assert (await client.get(path)).status_code == 404


async def test_later_observations_replace_the_legacy_fallback_in_lookup(lookup):
    from pullbox.schemas.creator import billing
    from pullbox.services.creator_index import index_saved
    from pullbox.services.creator_registry import index_credits

    factory, client = lookup
    _, iid = await evidence(factory)
    await index_saved(factory, apply=True)
    async with factory.begin() as db:
        key = await db.scalar(
            select(CreatorProfile.id).where(CreatorProfile.namespace == "comicvine")
        )
        await db.execute(
            update(IssueCreator).where(IssueCreator.issue_id == iid).values(role="colorist")
        )
    path = f"{key}/issues"
    assert (await client.get(path)).status_code == 404
    async with factory.begin() as db:
        await db.execute(
            update(IssueCreator).where(IssueCreator.issue_id == iid).values(role="writer, cover")
        )
        await index_credits(
            db, iid, "comicvine_api", "100", "42", billing("71", "Writer", "Artist")
        )
    (row,) = (await client.get(path)).json()["items"]
    assert row["roles"] == ["artist"]
    assert [c["source"] for c in row["credits"]] == ["comicvine_api"]
    assert not (await index_saved(factory)).credits


async def test_story_credited_to_a_different_parent_is_not_a_match(lookup):
    from pullbox.services.creator_index import index_saved

    factory, client = lookup
    await evidence(factory)
    await index_saved(factory, apply=True)
    async with factory.begin() as db:
        key = await db.scalar(select(CreatorProfile.id).where(CreatorProfile.namespace == "gcd"))
        await db.execute(
            update(IssueContent)
            .where(IssueContent.source == "gcd_local")
            .values(series_external_id="404")
        )
    assert (await client.get(f"{key}/issues")).status_code == 404


async def test_legacy_mismatch_and_unverified_id_stay_out(lookup):
    from pullbox.services.creator_index import index_saved

    factory, _ = lookup
    _, iid = await evidence(factory)
    async with factory.begin() as db:
        (await db.get(Issue, iid)).comicvine_id = 111
        await db.execute(
            update(Link).where(Link.identity_namespace == "locg").values(verification_state="stale")
        )
        await db.execute(
            update(IssueContent)
            .where(IssueContent.source == "gcd_local")
            .values(issue_external_id="101")
        )
    assert (await index_saved(factory, apply=True)).credits == 0
    async with factory() as db:
        assert not await db.scalar(select(CreatorProfile.id))


async def test_lookup_pages_issues_not_people_or_roles(lookup):
    from pullbox.schemas.creator import billing
    from pullbox.services.creator_registry import index_credits

    factory, client = lookup
    ids = await setup(factory)
    mid, cv = ids["metron", "45"], ids["comicvine", "71"]
    async with factory.begin() as db:
        person = await db.get(CreatorProfile, mid)
        person.checked_at = datetime.now(UTC)
        person.metron_cv_id = "71"
        series = Series(title="Annual", sort_title="A", year_start=2025)
        db.add(series)
        await db.flush()
        db.add(Parent(series_id=series.id, external_id="99", **attrs("comicvine")))
        for ext, number in (("102", "13B"), ("103", "13A")):
            issue = Issue(series_id=series.id, issue_number=13, issue_number_text=number)
            db.add(issue)
            await db.flush()
            db.add(Link(issue_id=issue.id, external_id=ext, **attrs("comicvine")))
            await db.flush()
            await index_credits(
                db, issue.id, "comicvine_api", ext, "99", billing("71", "Alias", "Artist, Cover")
            )
    for key in (mid, cv):
        path = f"{key}/issues"
        first = (await client.get(path, params={"limit": 2})).json()
        assert first["total"] == 3 and first["has_more"]
        assert [x["issue_number_text"] for x in first["items"]] == ["13A", "13B"]
        assert all(x["series_title"] == "Annual" for x in first["items"])
        last = (await client.get(path, params={"limit": 2, "offset": 2})).json()
        assert not last["has_more"]
        (row,) = last["items"]
        assert row["roles"] == ["writer"] and row["creator_ids"] == sorted([mid, cv])
        assert (await client.get(path, params={"role": " Writer "})).json()["total"] == 1
        assert (await client.get(path, params={"role": "artist"})).json()["total"] == 2
    assert (await client.get(f"{mid}/issues?include_linked=false")).json()["total"] == 1
    assert (await client.get(f"{mid}/issues?limit=0")).status_code == 422
    assert (await client.get("999999/issues")).status_code == 404
    async with factory.begin() as db:
        await db.execute(delete(Link).where(Link.identity_namespace == "comicvine"))
    assert (await client.get(f"{cv}/issues")).status_code == 404
    assert (await client.get(f"{mid}/issues")).json()["total"] == 1


async def test_creator_profile_separates_cover_and_interior(lookup):
    from pullbox.services import creator_issues

    factory, _ = lookup
    ids = await setup(factory)
    pid = ids["metron", "45"]
    async with factory.begin() as db:
        await db.execute(
            update(CreatorCredit)
            .where(CreatorCredit.profile_id == pid)
            .values(scope="cover", role="artist")
        )
        people = await creator_profiles.group(db, pid)
        page, roles = await creator_issues.profile_page(
            db, people, limit=50, offset=0, role="cover: artist"
        )
        assert roles == ["cover: artist"]
        assert page.total == 1 and page.items[0].roles == roles
        interior, _ = await creator_issues.profile_page(
            db, people, limit=50, offset=0, role="artist"
        )
        assert not interior.total
