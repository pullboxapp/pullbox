"""The operator can act only on the pair reviewed, with no provider requests."""

import re

import pytest

from tests.integration.metadata_identity.test_character_matches import roster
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
