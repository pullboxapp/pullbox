"""Use the real issue editor to append to embedded, identified creator credits."""

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.schemas.creator import billing
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.services.creator_registry import index_credits
from pullbox.services.metadata_credits import read_issue_credits, write_issue_credits
from tests.e2e.conftest import _run_async_blocking
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_tag_editor import source

pytestmark = pytest.mark.e2e


def add_credit(page, editor, name, role):
    editor.get_by_role("button", name="Add creator", exact=True).click()
    editor.get_by_label("Credited as").fill(name)
    editor.get_by_label("Add role", exact=True).click()
    page.get_by_role("option", name=role, exact=True).click()
    editor.get_by_role("button", name="Apply credit").click()


def expect_credits(editor, *expected):
    rows = editor.get_by_role("list", name="Credited creators").get_by_role("listitem")
    expect(rows).to_have_count(len(expected))
    for i, (name, roles) in enumerate(expected):
        expect(rows.nth(i).get_by_text(name, exact=True)).to_be_visible()
        expect(rows.nth(i).get_by_text(roles, exact=True)).to_be_visible()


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
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    editor = page.get_by_role("dialog", name="Edit issue metadata")
    expect(editor.get_by_role("button", name="Additional file fields")).to_be_visible()
    if agree:
        expect_credits(editor, ("Original Writer", "writer"))
    else:
        expect_credits(editor)
        add_credit(page, editor, "Original Writer", "Writer")
    add_credit(page, editor, "New Translator", "Translator")
    editor.get_by_role("button", name="Save changes").click()
    expect(editor.get_by_role("button", name="Apply selected changes")).to_be_enabled()
    expect(
        editor.get_by_text("Creator credits:", exact=False).filter(has_text="New Translator")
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
        page.get_by_role("button", name="Edit metadata", exact=True).click()
        editor = page.get_by_role("dialog", name="Edit issue metadata")
        field = editor.get_by_role("group", name="Creator credits", exact=True)
        expect(field).to_contain_text("Library only: art director")
        expect(editor.get_by_role("button", name="Apply selected changes")).to_be_hidden()
        expect_credits(editor, ("Creator", "art director, writer"))
        field.get_by_role("button", name="Edit credit: Creator").click()
        expect(field.get_by_role("button", name="Apply credit")).to_be_enabled()
        field.get_by_role("button", name="Remove role: art director").click()
        field.get_by_label("Add role", exact=True).click()
        page.get_by_role("option", name="Other", exact=True).click()
        field.get_by_role("button", name="Apply credit").click()
        expect_credits(editor, ("Creator", "other, writer"))
        editor.get_by_role("button", name="Save changes").click()
        expect(editor.get_by_role("button", name="Apply selected changes")).to_be_enabled()
        editor.get_by_role("button", name="Close", exact=True).click()
        assert (path.read_bytes(), path.stat().st_mtime_ns) == original
    finally:
        _run_async_blocking(set_credits(previous))


@pytest.fixture
def assist_issue(credit_issue):
    factory = get_session_factory()
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id

    async def seed():
        await source(factory, plan, path, "", "")
        async with factory.begin() as db:
            previous = (await read_issue_credits(db, [issue])).get(issue, ())
            await index_credits(
                db,
                issue,
                "metron_api",
                "42",
                "12",
                billing("7955", "Inês Amaro", "Color Assists", scope="story"),
            )
            await write_issue_credits(
                db,
                {
                    issue: (
                        MetadataCredit(name="Ines Amaro", role="assistant, colorist"),
                        MetadataCredit(name="Other Writer", role="writer"),
                    )
                },
            )
            return previous

    async def restore():
        async with factory.begin() as db:
            await write_issue_credits(db, {issue: previous})

    previous = _run_async_blocking(seed())
    yield issue, path
    _run_async_blocking(restore())


def test_assist_suggestion_only_changes_the_selected_role_in_the_draft(
    authed_page, seeded_server, assist_issue
):
    issue, path = assist_issue
    original = path.read_bytes()
    page = authed_page
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    editor = page.get_by_role("dialog", name="Edit issue metadata")
    field = editor.get_by_role("group", name="Creator credits", exact=True)
    expect(field).to_contain_text("Library only: assistant")
    expect(field).to_contain_text("Metron #7955: Inês Amaro")
    field.get_by_role("button", name="Edit credit: Ines Amaro").click()
    field.get_by_role("button", name="Replace assistant with Color Assists").click()
    field.get_by_role("button", name="Apply credit").click()
    expect_credits(editor, ("Ines Amaro", "color assists, colorist"), ("Other Writer", "writer"))
    expect(field).not_to_contain_text("Library only: assistant")
    editor.get_by_role("button", name="Save changes").click()
    expect(editor.get_by_role("button", name="Apply selected changes")).to_be_enabled()
    assert path.read_bytes() == original
