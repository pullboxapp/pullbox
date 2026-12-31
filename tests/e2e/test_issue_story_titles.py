"""Resolve ordered story titles without changing the issue title or the original file."""

import re

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.services.issue_library_editor import save_issue_library
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_issue_credit_editor import credit_issue as credit_issue
from tests.integration.metadata_identity.test_issue_content_rating import read, review
from tests.integration.metadata_identity.test_issue_tag_editor import source

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("choice", ["library", "MetronInfo.xml", "clear"])
def test_choose_story_titles_before_writing(authed_page, seeded_server, credit_issue, choice):
    path, plan = credit_issue
    iid = plan.target.binding.metadata.issues[0].local_id
    saved = "First, Part II\nFinale"

    async def setup():
        factory = get_session_factory()
        await source(
            factory,
            plan,
            path,
            "",
            "",
            mi_extra='<Stories><Story id="5">Finale</Story><Story>Opening</Story></Stories>',
        )
        current = await read(factory, iid)
        edit = (
            {"source": "clear", "protect": True}
            if choice == "clear"
            else {"source": "custom", "value": saved, "protect": False}
        )
        async with factory.begin() as db:
            await save_issue_library(db, iid, review(current, story_titles=edit))

    _run_async_blocking(setup())
    before = path.read_bytes()
    page = authed_page
    page.goto(f"{seeded_server}/issues/{iid}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    editor = page.get_by_role("dialog", name="Edit issue metadata")
    expect(editor.locator("footer").get_by_role("status")).to_contain_text(
        "resolution: Story titles"
    )
    library = editor.get_by_role(
        "radio", name=re.compile("^Library (Keep this list empty|First, Part II)")
    )
    file = editor.get_by_role("radio", name="MetronInfo.xml Finale Opening")
    submit = editor.get_by_role("button", name=re.compile("^(Preview file changes|Save changes)$"))
    expect(submit).to_be_disabled()
    expect(library).not_to_be_checked()
    if choice == "clear":
        expect(file).to_be_disabled()
    else:
        file.check()
        expect(file).to_be_checked()
        expect(submit).to_be_enabled()
    if choice != "MetronInfo.xml":
        library.check()
        expect(library).to_be_checked()
    with page.expect_response("**/metadata-editor/preview") as result:
        submit.click()
    request = result.value.request.post_data_json
    assert request["file_revision"]
    edit = request["edits"]["story_titles"]
    if choice == "MetronInfo.xml":
        assert edit["selection"]["source"] == choice
        assert edit["selection"]["proof"]
        assert edit["value"] == "Finale\nOpening"
    else:
        assert edit["source"] == choice
    assert "title" not in request["edits"]
    expect(editor.get_by_role("button", name="Apply selected changes")).to_be_enabled()
    assert path.read_bytes() == before
