"""A regular field and an extra file field share one guarded approval."""

from zipfile import ZipFile

import pytest
from defusedxml import ElementTree
from playwright.sync_api import expect

from tests.e2e.test_issue_credit_editor import credit_issue as credit_issue

pytestmark = pytest.mark.e2e


def test_extra_and_regular_fields_one_approval(
    authed_page, seeded_server, credit_issue, browser_name
):
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    title = f"Revised edition {browser_name}"
    before = path.read_bytes()
    page = authed_page
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    dialog.get_by_label("New Title", exact=True).fill(title)
    extra = dialog.get_by_role("button", name="Additional file fields", exact=True)
    expect(extra).to_have_attribute("aria-expanded", "false")
    characters = dialog.get_by_role("button", name="Add character", exact=True)
    cast = dialog.get_by_role("list", name="Issue characters")

    def add_character(name):
        characters.click()
        dialog.get_by_label("Name on this issue").fill(name)
        dialog.get_by_role("button", name="Apply character").click()

    lock = dialog.get_by_role("button", name="Protect Characters from refresh")
    undo = dialog.get_by_role("button", name="Undo Characters value change")
    # This module's managed issue is shared by both browsers. Exercise unlocking
    # the last browser's protected save rather than replacing the fixture.
    if lock.get_attribute("aria-pressed") == "true":
        expect(characters).to_be_disabled()
        lock.click()
    expect(characters).to_be_enabled()
    original = cast.inner_text()
    lock.click()
    expect(characters).to_be_disabled()
    expect(undo).to_be_disabled()
    lock.click()
    add_character("Temporary")
    undo.click()
    expect(cast).to_have_text(original)
    names = ["Alex", f"Jo {browser_name}"]
    remove = cast.get_by_role("button", name="Remove character:", exact=False)
    for _ in range(remove.count()):
        remove.first.click()
    for name in names:
        add_character(name)
    lock.click()
    with page.expect_response("**/metadata-editor/preview") as result:
        dialog.get_by_role("button", name="Save changes", exact=True).click()
    assert result.value.ok, result.value.text()
    data = result.value.json()
    assert data["ready"], [c["key"] for c in data["conflicts"] if not c["selected"]]
    assert set(result.value.request.post_data_json["edits"]) == {"title", "characters"}
    expect(
        dialog.get_by_text(f"Characters: Alex Jo {browser_name} (protected)", exact=True)
    ).to_be_visible()
    assert path.read_bytes() == before
    dialog.get_by_role("button", name="Apply selected changes", exact=True).click()
    expect(dialog.get_by_text("Library and comic file saved.", exact=True)).to_be_visible(
        timeout=30000
    )
    page.reload()
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    expect(extra).to_have_attribute("aria-expanded", "false")
    expect(characters).to_be_disabled()
    expect(cast.get_by_role("listitem")).to_have_count(2)
    for name in names:
        expect(cast.get_by_role("button", name=f"Edit character: {name}")).to_be_disabled()
    with ZipFile(path) as archive:
        assert archive.read("page.jpg") == b"page bytes"
        ci = ElementTree.fromstring(archive.read("ComicInfo.xml"))
        mi = ElementTree.fromstring(archive.read("MetronInfo.xml"))
        assert ci.findtext("Title") == mi.findtext("Stories/Story") == title
        assert ci.findtext("Characters") == ", ".join(names)
        assert [node.text for node in mi.findall("Characters/Character")] == names
