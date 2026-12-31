"""One operator decision affects one saved issue byline, not provider identities."""

import re

import pytest
from sqlalchemy import select, update

from pullbox.models import Creator, CreatorCredit, CreatorMatch, IssueCreator
from pullbox.models.metadata_identity import IssueExternalIdentity as Link
from pullbox.services import creator_presentation
from tests.ui.test_creator_cards import save_credit
from tests.ui.test_creator_matches import credits
from tests.ui.test_enrichment_jobs import headers

pytest_plugins = ["conftest_security"]
PATH = "/htmx/issues/1/creator-credits/1"


async def preview(client):
    response = await client.get(PATH)
    assert response.status_code == 200
    return re.search(r'name="review_token" value="([^"]+)"', response.text)[1], response.text


async def decide(client, token, choice, status=200, path=PATH):
    response = await client.post(
        path, headers=headers(client), data={"review_token": token, "choice": choice}
    )
    assert response.status_code == status
    return response.text


async def test_credit_choice_is_reversible_and_preserves_saved_billing(
    authenticated_client, sec_db
):
    client = authenticated_client
    async with sec_db.begin() as db:
        _, people = await credits(db, 2, ("comicvine",), names=("Xermanico",), roles=("artist",))
        pid = people["comicvine"].id
        await save_credit(db, "Xermanico", "Penciller")
        db.add(IssueCreator(issue_id=2, creator_id=1, role="Penciller"))
    assert PATH in (await client.get("/issues/1")).text
    token, body = await preview(client)
    assert "Comic Vine #71" in body and "artist" in body and "penciller" in body
    await decide(client, token, pid, 409, PATH.replace("issues/1", "issues/2"))
    await decide(client, token, 999, 409)
    page = await decide(client, token, pid)
    assert "Undo" in page or "Linked" in page
    await decide(client, token, "local", 409)
    async with sec_db() as db:
        (card,) = await creator_presentation.issue_cards(db, 1)
        assert (card.profile_id, card.name, card.role) == (pid, "Xermanico", "penciller")
        other = await creator_presentation.issue_cards(db, 2)
        assert not other[0].profile_id
        assert (await db.get(IssueCreator, (1, 1))).role == "Penciller"
        assert (await db.get(Creator, 1)).comicvine_id is None
        assert not await db.scalar(select(CreatorMatch))
    library = f"/htmx/creators/{pid}/issues?library=true"
    profile = (await client.get(library)).text
    assert 'href="/issues/1"' in profile and 'href="/issues/2"' not in profile
    assert ">Penciller<" in profile
    api = f"/api/v1/creators/{pid}/issues"
    saved = await client.get(api, params={"library": True, "role": "Penciler"})
    assert saved.status_code == 200
    (row,) = saved.json()["items"]
    assert row["id"] == 1 and row["credits"][0]["credited_as"] == "Xermanico"
    assert row["roles"] == ["penciller"]
    assert (await client.get(api)).json()["total"] == 2
    for flag in ("include_linked=false", "include_supplemental=true"):
        assert (await client.get(f"{api}?library=true&{flag}")).status_code == 422
    undo, body = await preview(client)
    assert "Undo" in body
    await decide(client, undo, "undo")
    assert 'href="/issues/1"' not in (await client.get(library)).text
    assert (await client.get(api + "?library=true")).json()["total"] == 0
    await decide(client, token, pid, 409)


async def test_competing_aliases_and_keep_local(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        _, people = await credits(
            db,
            1,
            ("comicvine", "metron"),
            names=("Frank Martin Jr.", "Frank Martin"),
            roles=("colorist",) * 2,
        )
        people["metron"].aliases = ["Frank Martin Jr."]
        await save_credit(db, "Frank Martin Jr.", "colorist")
    token, body = await preview(authenticated_client)
    assert "Comic Vine #71" in body and "Metron #72" in body
    pid = people["metron"].id
    await decide(authenticated_client, token, pid)
    async with sec_db.begin() as db:
        cards = await creator_presentation.issue_cards(db, 1)
        assert [(c.name, c.profile_id) for c in cards if not c.additional] == [
            ("Frank Martin Jr.", pid)
        ]
        assert not await db.scalar(select(CreatorMatch))
        await db.execute(
            update(Link)
            .where(Link.identity_namespace == "metron")
            .values(verification_state="stale")
        )
    async with sec_db() as db:
        assert (await creator_presentation.issue_cards(db, 1))[0].profile_id is None
    token, body = await preview(authenticated_client)
    assert "Undo" in body and "Metron #72" not in body
    await decide(authenticated_client, token, "local")
    async with sec_db() as db:
        assert (await creator_presentation.issue_cards(db, 1))[0].profile_id is None
    token, _ = await preview(authenticated_client)
    await decide(authenticated_client, token, "undo")
    async with sec_db() as db:
        assert (await creator_presentation.issue_cards(db, 1))[0].profile_id == people[
            "comicvine"
        ].id


@pytest.mark.parametrize("scope", ["cover", "supplement", "preview"])
async def test_stale_form_and_out_of_scope_evidence(authenticated_client, sec_db, scope):
    async with sec_db.begin() as db:
        await credits(db, 1, ("comicvine",), names=("Javier Fernández",), roles=("artist",))
        await save_credit(db, "Javi Fernandez", "inker")
    token, body = await preview(authenticated_client)
    assert "Javier Fernández" in body
    async with sec_db.begin() as db:
        await db.execute(update(CreatorCredit).values(scope=scope))
    await decide(authenticated_client, token, 1, 409)
    new, body = await preview(authenticated_client)
    assert "Comic Vine #71" not in body and "Keep local" in body
    await decide(authenticated_client, new, 1, 409)


async def test_open_review_cannot_follow_a_changed_credit(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        await credits(db, 1, ("comicvine",), names=("Xermanico",), roles=("artist",))
        await save_credit(db, "Xermanico", "penciller")
    token, _ = await preview(authenticated_client)
    async with sec_db.begin() as db:
        await db.execute(update(IssueCreator).values(role="inker"))
    await decide(authenticated_client, token, 1, 409)
    new, body = await preview(authenticated_client)
    assert new != token and "inker" in body
    await decide(authenticated_client, new, 1)


async def test_cover_only_cannot_link_mixed_interior_credit(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        await credits(db, 1, ("comicvine",), roles=("cover artist",), scope="cover")
        await save_credit(db, "Kurt Busiek", "penciller, cover colorist")
    token, body = await preview(authenticated_client)
    assert "Comic Vine #71" not in body
    await decide(authenticated_client, token, 1, 409)
