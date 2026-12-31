"""An issue confirmation must never merge profiles, edit another issue or change the saved name."""

import re

from sqlalchemy import select, update

from pullbox.models import IssueAppearance, LibraryCharacter
from pullbox.services import character_presentation
from tests.integration.metadata_identity.test_issue_character_editor import seed_cast
from tests.ui.test_issue_creator_links import decide

pytest_plugins = ["conftest_security"]
PATH = "/htmx/issues/1/character-memberships/1"


async def preview(client):
    response = await client.get(PATH)
    assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
    return re.search(r'name="review_token" value="([^"]+)"', response.text)[1], response.text


async def test_review_and_undo_one_saved_character(authenticated_client, sec_db):
    client = authenticated_client
    async with sec_db.begin() as db:
        people = await seed_cast(db)
        for i in (1, 2):
            db.add(IssueAppearance(id=i, issue_id=i, kind="characters", name="Hero", position=0))
    assert PATH in (await client.get("/issues/1")).text
    token, body = await preview(client)
    assert "LOCG #81" in body and "Main" in body and "Guest" not in body
    await decide(client, token, people["Hero"], 409, PATH.replace("issues/1", "issues/2"))
    await decide(client, token, people["Guest"], 409, PATH)
    linked = await decide(client, token, people["Hero"], 200, PATH)
    assert "Linked" in linked
    await decide(client, token, "local", 409, PATH)
    async with sec_db.begin() as db:
        first = (await character_presentation.library_cast(db, 1))[0]
        assert (first.name, first.id) == ("Hero", people["Hero"])
        assert (await character_presentation.library_cast(db, 2))[0].id is None
    undo, _ = await preview(client)
    assert "Review character" in await decide(client, undo, "undo", 200, PATH)
    local, _ = await preview(client)
    assert "Kept local" in await decide(client, local, "local", 200, PATH)
    outdated, _ = await preview(client)
    async with sec_db.begin() as db:
        await db.execute(
            update(LibraryCharacter)
            .where(LibraryCharacter.id == people["Hero"])
            .values(universe_id="2")
        )
    await decide(client, outdated, people["Hero"], 409, PATH)
    async with sec_db() as db:
        assert (await db.scalars(select(IssueAppearance.name))).all() == ["Hero", "Hero"]
        assert (await character_presentation.library_cast(db, 1))[0].id is None
