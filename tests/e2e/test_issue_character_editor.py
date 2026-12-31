"""Inline cast decisions and structured issue edits use local verified evidence."""

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.database import get_session_factory
from pullbox.models import Issue
from pullbox.schemas.issue_metadata_editor import IssueMetadataEditorReview
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.services.metadata_issue_contents import save_index
from tests.e2e.accessibility import assert_no_axe_violations
from tests.integration.metadata_identity.test_character_reconciliation import entry
from tests.ui.test_creator_matches import credits

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def cast_series(seeded_server):
    async def seed():
        async with get_session_factory().begin() as db:
            sid, _ = await credits(db, 6, ("locg",))
            return list(await db.scalars(select(Issue.id).where(Issue.series_id == sid)))

    return iter(seeded_server.run_on_server(seed()))


@pytest.fixture
def cast_issue(seeded_server, cast_series):
    iid = next(cast_series)

    async def seed():
        async with get_session_factory().begin() as db:
            await save_index(
                db,
                iid,
                "locg",
                str(iid),
                "42",
                (
                    entry(1, "Story", "Hero", "Main"),
                    entry(2, "Text Story", "Guest", "Cameo", person="82"),
                ),
            )
            view = await read_issue_library(db, iid)
            await save_issue_library(
                db,
                iid,
                IssueMetadataEditorReview.model_validate(
                    {
                        "library_revision": view.revision,
                        "edits": {
                            "characters": {"source": "custom", "value": "Hero", "protect": False}
                        },
                    }
                ),
            )
            return iid

    return seeded_server.run_on_server(seed())


def test_confirm_character_keyboard_and_undo(authed_page, seeded_server, cast_issue):
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/issues/{cast_issue}")
    action = page.get_by_role("button", name="Review character: Hero")
    action.press("Enter", timeout=6000)
    dialog = page.get_by_role("dialog", name="Review character")
    link = dialog.get_by_role("button", name="Link profile: LOCG #81")
    expect(link).to_be_visible()
    expect(dialog).not_to_contain_text("Guest")
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert_no_axe_violations(page, name="issue-character", include=["#character-credit-dialog"])
    page.keyboard.press("Escape")
    expect(action).to_be_focused()
    action.click()
    link.click()
    linked = page.get_by_role("button", name="Linked: Hero")
    expect(linked).to_be_focused()
    linked.click()
    dialog.get_by_role("button", name="Keep local").click()
    local = page.get_by_role("button", name="Kept local: Hero")
    expect(local).to_be_focused()
    local.click()
    dialog.get_by_role("button", name="Undo").click()
    expect(action).to_be_focused()


def test_edit_character(authed_page, seeded_server, cast_issue):
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/issues/{cast_issue}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    dialog.get_by_role("button", name="Edit character: Hero").click(timeout=6000)
    dialog.get_by_label("Character profile", exact=True).click()
    page.get_by_label("Search verified characters").fill("Hero")
    page.get_by_role("option", name="Hero").click()
    dialog.get_by_label("Name on this issue").fill("Hero, Jr.")
    expect(dialog.get_by_role("button", name="Save changes")).to_be_disabled()
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert_no_axe_violations(
        page, name="issue-cast", include=['[aria-labelledby="issue-editor-title"]']
    )
    dialog.get_by_role("button", name="Apply character").click()
    dialog.get_by_role("button", name="Add character", exact=True).click()
    dialog.get_by_label("Name on this issue").fill("Another")
    dialog.get_by_role("button", name="Apply character").click()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).to_be_hidden()
    expect(page.get_by_role("button", name="Linked: Hero, Jr.")).to_be_visible()
    expect(page.get_by_role("button", name="Kept local: Another")).to_be_visible()
    page.reload()
    expect(page.get_by_role("button", name="Linked: Hero, Jr.")).to_be_visible()
    page.get_by_role("button", name="View issues for Hero, Jr.", exact=True).click()
    profile = page.get_by_role("dialog", name="Character appearances")
    saved = profile.get_by_role("list", name="Library issues")
    current = saved.get_by_role("listitem").filter(
        has=page.locator(f'a[href="/issues/{cast_issue}"]')
    )
    expect(profile.get_by_role("heading", name="Hero", exact=True)).to_be_visible()
    expect(current.get_by_text("Hero, Jr.", exact=True)).to_be_visible()
    expect(current.get_by_text("Main", exact=True)).to_be_visible()
    expect(saved).not_to_contain_text("Another")
    assert profile.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert_no_axe_violations(page, name="saved-character", include=["#character-issues"])
    profile.get_by_role("button", name="Provider evidence").click()
    expect(profile.get_by_role("button", name="Provider evidence")).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(saved).not_to_contain_text("Hero, Jr.")
    expect(current.get_by_text("Main", exact=True)).to_be_visible()
