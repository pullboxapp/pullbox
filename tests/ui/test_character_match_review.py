"""The operator can act only on the pair reviewed, with no provider requests."""

import re

import pytest
from sqlalchemy import select

from pullbox.models import CharacterOccurrence, ContentAppearance, LibraryCharacter
from tests.integration.metadata_identity.test_character_matches import add_metron, roster
from tests.ui.test_enrichment_jobs import headers, post
from tests.ui.test_utilities_enrichment import URL

pytest_plugins = ["conftest_security"]
PATH = URL + "/character-matches"


async def review(client, path):
    response = await client.get(path)
    assert response.status_code == 200
    proof = re.search(r'name="review_token" value="([^"]+)"', response.text)
    assert proof
    return proof[1], response.text


@pytest.mark.parametrize("action", ["confirm", "reject"])
async def test_review_and_undo_from_library(authenticated_client, sec_db, action):
    async with sec_db.begin() as db:
        sid, *_ = await roster(db, count=1)
    client = authenticated_client
    path = PATH + f"?series_id={sid}"
    token, body = await review(client, path)
    assert "Knockout" in body and "Sarah" in body and "Invincible Universe" in body
    assert "LOCG #17476" in body and "Comic Vine #1394" in body and "1 shared issue" in body
    destination = await post(client, PATH, review_token=token, action=action)
    assert "No suggested matches" in (await client.get(destination)).text
    data = dict(review_token=token, action=action)
    assert (await client.post(PATH, headers=headers(client), data=data)).status_code == 409
    undo, _ = await review(client, PATH + f"?scope=library&view={action}ed")
    await post(client, PATH, review_token=undo, action="undo")
    new, _ = await review(client, path)
    assert new != token


async def test_automatic_match_can_be_undone_and_confirmed_by_hand(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        sid, *_ = await roster(db)
    client = authenticated_client
    path = PATH + f"?series_id={sid}"
    token, body = await review(client, path + "&view=confirmed")
    assert ">Automatic<" in body and "2 shared issues" in body
    await post(client, PATH, review_token=token, action="undo")
    manual, suggestion = await review(client, path)
    assert "Previously undone" in suggestion
    await post(client, PATH, review_token=manual, action="confirm")
    _, saved = await review(client, path + "&view=confirmed")
    assert ">Manual<" in saved


async def test_consolidated_navigation_tracks_confirmation_and_undo(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        sid, issues, locg, cv = await roster(db, count=1)
    client = authenticated_client
    path = PATH + f"?series_id={sid}"
    token, body = await review(client, path)
    locg_path = f"/htmx/characters/{locg}/issues"
    cv_path = f"/htmx/characters/{cv}/issues"
    assert f'hx-get="{locg_path}"' in body and f'hx-get="{cv_path}"' in body
    last = f'href="/issues/{issues[1]}"'
    assert last not in (await client.get(locg_path)).text
    assert last in (await client.get(cv_path)).text
    await post(client, PATH, review_token=token, action="confirm")
    undo, body = await review(client, path + "&view=confirmed")
    assert last not in body
    for url in (locg_path, cv_path):
        response = await client.get(url)
        assert response.status_code == 200
        for iid in issues:
            assert response.text.count(f'href="/issues/{iid}"') == 1
    for url in (f"/issues/{issues[0]}", f"/htmx/issues/{issues[0]}/metadata"):
        page = await client.get(url)
        assert page.status_code == 200
        assert page.text.count('hx-get="/htmx/characters/') == 1
    assert (await client.get(f"/api/v1/characters/{locg}/issues")).json()["total"] == 1
    await post(client, PATH, review_token=undo, action="undo")
    assert last not in (await client.get(locg_path)).text
    assert (await client.get("/htmx/characters/99999999/issues")).status_code == 404
    assert (await client.get(cv_path + "?page=0")).status_code == 422


async def test_character_dialog_uses_confirmed_profiles_and_attributed_roles(
    authenticated_client, sec_db, monkeypatch
):
    from pullbox.services import character_artwork

    monkeypatch.setattr(character_artwork, "locg_enabled", lambda: True)
    async with sec_db.begin() as db:
        _, issues, locg, cv = await roster(db)
        hero = await db.get(LibraryCharacter, locg)
        hero.image_url = "https://s3.amazonaws.com/comicgeeks/characters/avatars/medium-17476.jpg"
        other = await db.get(LibraryCharacter, cv)
        other.description = "A <strong>hero</strong>."
        other.aliases = ["Knockout", "Sarah", "Left Hook", "left hook"]
        occurrence = await db.scalar(
            select(CharacterOccurrence)
            .where(CharacterOccurrence.character_id == locg)
            .order_by(CharacterOccurrence.id)
        )
        original = await db.get(ContentAppearance, occurrence.appearance_id)
        for position, role in enumerate(["main", "supporting"], start=1):
            credit = ContentAppearance(
                content_id=original.content_id,
                kind="characters",
                position=position,
                external_id=str(900 + position),
                resource_external_id=hero.external_id,
                name=hero.name,
                role=role,
            )
            db.add(credit)
            await db.flush()
            db.add(
                CharacterOccurrence(
                    character_id=locg,
                    identity_id=occurrence.identity_id,
                    parent_id=occurrence.parent_id,
                    occurrence_key=str(credit.id),
                    appearance_id=credit.id,
                )
            )
        db.add(
            ContentAppearance(
                content_id=original.content_id,
                kind="universes",
                position=1,
                external_id="111",
                resource_external_id="111",
                name="Another universe",
            )
        )
    for cid in (locg, cv):
        response = await authenticated_client.get(f"/htmx/characters/{cid}/issues")
        assert response.status_code == 200
        body = response.text
        assert f'src="/api/v1/characters/{locg}/portrait' in body
        assert "amazonaws.com" not in body
        assert "Invincible Universe" in body and "Another universe" not in body
        assert "A &lt;strong&gt;hero&lt;/strong&gt;." in body
        assert "Left Hook" in body and "left hook" not in body
        assert body.count("Knockout") == body.count("Sarah") == 1
        rows = body.split("</li>")
        assert rows[0].count(">Main<") == rows[0].count(">Supporting<") == 1
        assert "1 appearance" in rows[0] and "Supporting" not in rows[1]
        assert f'href="/issues/{issues[-1]}"' in rows[2] and ">Main<" not in rows[2]


async def test_character_dialog_keeps_unconfirmed_profiles_separate(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        _, issues, locg, cv = await roster(db, count=1)
        other = await add_metron(db, issues)
        other.relationships = {"universes": [{"id": "15", "name": "Earth Alpha"}]}
        mid = other.id
    for cid, universe in ((locg, "Invincible Universe"), (mid, "Earth Alpha"), (cv, None)):
        response = await authenticated_client.get(f"/htmx/characters/{cid}/issues")
        assert response.status_code == 200
        body = response.text
        assert "<img" not in body and "Aliases" not in body
        for world in ("Earth Alpha", "Invincible Universe"):
            assert (world in body) == (universe == world)
        if cid == cv:
            assert ">Main<" not in body and "Universe" not in body


async def test_invalid_decisions_and_scopes(
    authenticated_client, unauthenticated_client, sec_db, sec_api_key
):
    async with sec_db.begin() as db:
        sid, *_ = await roster(db, count=1)
    client = authenticated_client
    path = PATH + f"?series_id={sid}"
    token, _ = await review(client, path)
    assert (await client.get(path + "&scope=library")).status_code == 422
    assert (await client.get(path + "&view=confirmed&view=rejected")).status_code == 422
    data = dict(review_token=token, action="confirm")
    assert (
        await unauthenticated_client.post(
            PATH, headers={"X-API-Key": sec_api_key}, data=data, follow_redirects=False
        )
    ).status_code in (401, 403)
    assert (
        await client.post(PATH, headers=headers(client), data={**data, "target_id": "5"})
    ).status_code == 422
    for invalid in [{"review_token": token + "x"}, {"action": "undo"}]:
        assert (
            await client.post(PATH, headers=headers(client), data={**data, **invalid})
        ).status_code == 409
    await review(client, path)
