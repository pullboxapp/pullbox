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
    dialog.get_by_role("button", name="Additional file fields", exact=True).click()
    dialog.get_by_role("button", name="Value source for Characters", exact=True).click()
    page.get_by_role("option", name="Enter correction", exact=True).click()
    dialog.get_by_label("New Characters", exact=True).fill("Alex\nJo")
    with page.expect_response("**/metadata-editor/preview") as result:
        dialog.get_by_role("button", name="Save changes", exact=True).click()
    assert result.value.ok, result.value.text()
    data = result.value.json()
    assert data["ready"], [c["key"] for c in data["conflicts"] if not c["selected"]]
    assert set(result.value.request.post_data_json["edits"]) == {"title", "characters"}
    expect(dialog.get_by_text("Characters: Alex Jo", exact=True)).to_be_visible()
    assert path.read_bytes() == before
    dialog.get_by_role("button", name="Apply selected changes", exact=True).click()
    expect(dialog.get_by_text("Library and comic file saved.", exact=True)).to_be_visible(
        timeout=30000
    )
    with ZipFile(path) as archive:
        assert archive.read("page.jpg") == b"page bytes"
        ci = ElementTree.fromstring(archive.read("ComicInfo.xml"))
        mi = ElementTree.fromstring(archive.read("MetronInfo.xml"))
        assert ci.findtext("Title") == mi.findtext("Stories/Story") == title
        assert ci.findtext("Characters") == "Alex, Jo"
        assert [node.text for node in mi.findall("Characters/Character")] == ["Alex", "Jo"]
