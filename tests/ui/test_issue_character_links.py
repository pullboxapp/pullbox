"""An issue confirmation must never merge profiles, edit another issue or change the saved name."""

import re

from sqlalchemy import select, update

from pullbox.models import IssueAppearance, LibraryCharacter
from pullbox.services import character_presentation
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.utilities.export_catalog import export_records
from tests.api.test_issue_unlink import unlink
from tests.integration.metadata_identity.test_issue_character_editor import edit, seed_cast
from tests.ui.test_issue_creator_links import decide

pytest_plugins = ["conftest_security"]
PATH = "/htmx/issues/1/character-memberships/1"


async def test_saved_name_is_library_only_and_unlink_drops_profile(authenticated_client, sec_db):
    client = authenticated_client
    async with sec_db.begin() as db:
        pid = (await seed_cast(db))["Hero"]
        view = await read_issue_library(db, 1)
        await save_issue_library(db, 1, edit(view, ["New Alias"], {"New Alias": pid}))
    path = f"/api/v1/characters/{pid}/issues"
    observed = (await client.get(path)).json()
    assert observed["total"] == 2 and "saved_names" not in observed["items"][0]
    saved = (await client.get(path + "?library=true")).json()
    assert saved["total"] == 1 and saved["items"][0]["saved_names"] == ["New Alias"]
    for option in ("include_linked=false", "include_supplemental=true"):
        assert (await client.get(path + "?library=true&" + option)).status_code == 422
    modal = f"/htmx/characters/{pid}/issues"
    assert "New Alias" in (await client.get(modal + "?library=true")).text
    assert "New Alias" not in (await client.get(modal)).text

    target = dict(namespace="locg", external_id="1")
    review = await unlink(client, 1, **target)
    assert review.status_code == 200, review.text
    result = await unlink(client, 1, review.json()["review_key"], **target)
    assert result.status_code == 200, result.text
    assert (await client.get(path + "?library=true")).json()["total"] == 0
    assert (await client.get(path)).json()["total"] == 1
    async with sec_db() as db:
        after = await read_issue_library(db, 1)
        assert after.values["characters"] == "New Alias"
        assert after.character_options.stale == ("New Alias",)
        row = (await export_records(db, ["character_profiles"], "issues"))[0]
        assert row == {"character_profiles": [{"name": "New Alias", "roles": []}]}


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
