"""Use the real issue editor to append to embedded, identified creator credits."""

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.services.metadata_credits import read_issue_credits, write_issue_credits
from tests.e2e.conftest import _run_async_blocking
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_tag_editor import source

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def credit_issue(seeded_server, tmp_path_factory):
    async def seed():
        factory = get_session_factory()
        async with prepared(factory, tmp_path_factory.mktemp("credits")) as (path, _, plan):
            return path, plan

    return _run_async_blocking(seed())


@pytest.mark.parametrize("agree", [True, False], ids=["agreeing-files", "different-writers"])
def test_preview_additional_creator_from_existing_xml(
    authed_page, seeded_server, credit_issue, agree
):
    page = authed_page
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    _run_async_blocking(
        source(
            get_session_factory(),
            plan,
            path,
            "",
            "",
            ci_extra="<Writer>Original Writer</Writer>"
            if agree
            else "<Writer>Other Writer</Writer>",
            mi_extra='<Credits><Credit><Creator id="c-1">Original Writer</Creator>'
            '<Roles><Role id="r-2">Writer</Role></Roles></Credit></Credits>',
        )
    )
    original = path.read_bytes(), path.stat().st_mtime_ns
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_role("button", name="Write file metadata", exact=True).click()
    page.get_by_role("button", name="Advanced fields", exact=True).click()
    editor = page.get_by_role("dialog", name="Write file metadata")
    editor.get_by_role("button", name="All fields", exact=True).click()
    editor.get_by_label("Update Creator credits", exact=True).check()
    editor.get_by_role("button", name="Value source for Creator credits").click()
    page.get_by_role("option", name="Enter correction", exact=True).click()
    draft = editor.get_by_label("New Creator credits", exact=True)
    expect(draft).to_have_value("Original Writer | writer" if agree else "")
    draft.fill("Original Writer | writer\nNew Translator | translator")
    editor.get_by_role("button", name="Update preview").click()
    expect(editor.get_by_role("button", name="Apply selected changes")).to_be_enabled()
    expect(
        editor.get_by_text("Approved preview:", exact=False).filter(has_text="New Translator")
    ).to_be_visible()
    editor.get_by_role("button", name="Close", exact=True).click()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original


def test_review_unsupported_library_credit_without_guessing_a_role(
    authed_page, seeded_server, credit_issue
):
    page = authed_page
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    factory = get_session_factory()

    async def set_credits(credits):
        async with factory.begin() as session:
            old = (await read_issue_credits(session, [issue])).get(issue, ())
            await write_issue_credits(session, {issue: credits})
        return old

    _run_async_blocking(source(factory, plan, path, "", ""))
    previous = _run_async_blocking(
        set_credits((MetadataCredit(name="Creator", role="art director, writer"),))
    )
    original = path.read_bytes(), path.stat().st_mtime_ns
    try:
        page.goto(f"{seeded_server}/issues/{issue}")
        page.get_by_role("button", name="Write file metadata", exact=True).click()
        page.get_by_role("button", name="Advanced fields", exact=True).click()
        editor = page.get_by_role("dialog", name="Write file metadata")
        field = editor.get_by_role("group", name="Creator credits", exact=True)
        expect(field).to_contain_text("does not support the creator role 'art director'")
        expect(editor.get_by_role("button", name="Apply selected changes")).to_be_disabled()
        field.get_by_text("Supported creator roles", exact=True).press("Enter")
        expect(field.get_by_text("Writer, Script,", exact=False)).to_be_visible()
        field.get_by_label("Update Creator credits").check()
        field.get_by_role("button", name="Value source for Creator credits").click()
        page.get_by_role("option", name="Enter correction", exact=True).click()
        draft = field.get_by_label("New Creator credits")
        expect(draft).to_have_value("Creator | art director, writer")
        draft.fill("Creator | other, writer")
        editor.get_by_role("button", name="Update preview").click()
        expect(editor.get_by_role("button", name="Apply selected changes")).to_be_enabled()
        editor.get_by_role("button", name="Close", exact=True).click()
        assert (path.read_bytes(), path.stat().st_mtime_ns) == original
    finally:
        _run_async_blocking(set_credits(previous))
