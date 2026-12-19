"""Issue cards navigate saved, unambiguous creator credits only."""

from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update

from pullbox.models import Creator, CreatorCredit, IssueCreator
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.services import creator_profiles
from tests.ui.test_creator_matches import credits

pytest_plugins = ["conftest_security"]


async def save_credit(db, name="Kurt Busiek", role="Writer", cv=None):
    person = Creator(name=name, comicvine_id=cv)
    db.add(person)
    await db.flush()
    db.add(IssueCreator(issue_id=1, creator_id=person.id, role=role))


async def test_saved_creator_card_and_profile(authenticated_client, sec_db, monkeypatch):
    fetch = AsyncMock(side_effect=AssertionError("local only"))
    monkeypatch.setattr(creator_profiles, "_fetch", fetch)
    async with sec_db.begin() as db:
        _, people = await credits(db, providers=("metron", "locg", "comicvine", "gcd"))
        mid = people["metron"].id
        people["metron"].aliases = ["K. Busiek"]
        people["metron"].biography = "Writer <script>unsafe</script>"
        people["metron"].resource_url = "https://metron.cloud/creator/kurt-busiek/"
        people["locg"].resource_url = "https://leagueofcomicgeeks.com.evil.test/people/72/"
        await save_credit(db, "K. Busiek", "Writer, Cover")
        await save_credit(db, "Kurt Busiek", "Writer")
        await save_credit(db, "My Credit", "Inker")
    path = f"/htmx/creators/{mid}/issues"
    for url in ("/issues/1", "/htmx/issues/1/metadata"):
        response = await authenticated_client.get(url)
        assert response.status_code == 200
        assert response.text.count(f'hx-get="{path}"') == 1
        assert "K. Busiek" in response.text and "Kurt Busiek" in response.text
        assert "cover, writer" in response.text.lower()
        assert "My Credit" in response.text
        assert "/portrait" not in response.text
    response = await authenticated_client.get(path)
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    assert "2 library issues" in response.text
    assert response.text.count('href="/issues/1"') == 1
    assert "K. Busiek" in response.text and "Writer &lt;script&gt;" in response.text
    assert 'href="https://metron.cloud/creator/kurt-busiek/"' in response.text
    assert "evil.test" not in response.text
    assert all(name in response.text for name in ("Metron", "Comic Vine", "LOCG", "GCD"))
    fetch.assert_not_awaited()
    async with sec_db.begin() as db:
        assert len((await db.scalars(select(IssueCreator))).all()) == 3
        await db.execute(update(Link).values(verification_state="stale"))
    assert (await authenticated_client.get(path)).status_code == 404
    assert (await authenticated_client.get(path + "?page=0")).status_code == 422


async def test_multiple_candidates_review_instead_of_guess(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        sid, _ = await credits(db, 1, names=("Jason Aaron",) * 2)
        await save_credit(db, "Jason Aaron")
    page = (await authenticated_client.get("/issues/1")).text
    assert "Jason Aaron" in page
    assert 'hx-get="/htmx/creators/' not in page
    assert f'href="/utilities/enrich-metadata/creator-matches?series_id={sid}"' in page


async def test_same_name_does_not_absorb_another_saved_creator(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        _, people = await credits(db, count=1, providers=("comicvine",))
        pid = people["comicvine"].id
        await save_credit(db, cv=71)
        await save_credit(db, role="writer, editor")
    page = (await authenticated_client.get("/htmx/issues/1/metadata")).text
    assert page.count(f'hx-get="/htmx/creators/{pid}/issues"') == 1
    assert page.count('class="issue-domain-creator-card"') == 2
    assert "editor, writer" in page


@pytest.mark.parametrize(
    "scope,role,cv",
    [
        ("preview", "writer", None),
        ("story", "artist", None),
        ("story", "writer", 111),
        ("cover", "writer", None),
    ],
)
async def test_no_navigation_on_name_alone(authenticated_client, sec_db, scope, role, cv):
    async with sec_db.begin() as db:
        await credits(db, 1, providers=("locg",), scope=scope)
        await save_credit(db, role=role, cv=cv)
    page = (await authenticated_client.get("/htmx/issues/1/metadata")).text
    assert "Kurt Busiek" in page
    assert 'hx-get="/htmx/creators/' not in page
    assert "Review matches" not in page


async def test_explicit_id_and_distinct_cover_role(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        _, people = await credits(db, providers=("comicvine", "locg"), roles=("artist",) * 2)
        pid = people["comicvine"].id
        await db.execute(
            update(CreatorCredit).where(CreatorCredit.identity_id == 2).values(scope="cover")
        )
        await save_credit(db, "Saved artist", "Artist", 71)
    path = f"/htmx/creators/{pid}/issues"
    page = (await authenticated_client.get("/issues/1")).text
    assert f'hx-get="{path}"' in page and "Saved artist" in page
    response = await authenticated_client.get(path)
    assert "Cover: Artist" in response.text and "2 library issues" in response.text
    interior = (await authenticated_client.get(path + "?role=artist")).text
    assert 'href="/issues/1"' in interior and 'href="/issues/2"' not in interior
    cover = (await authenticated_client.get(path + "?role=cover%3A%20artist")).text
    assert 'href="/issues/1"' not in cover and 'href="/issues/2"' in cover
