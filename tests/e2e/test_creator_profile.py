"""Check the local creator profile across modal updates on a narrow issue page."""

import pytest
from playwright.sync_api import expect
from sqlalchemy import delete, select

from pullbox.database import get_session_factory
from pullbox.models import Creator, CreatorCredit, Issue, IssueCreator, IssueCreatorDecision
from tests.e2e.accessibility import assert_no_axe_violations
from tests.ui.test_creator_matches import credits

pytestmark = pytest.mark.e2e


@pytest.fixture(scope="module")
def review_fixture(seeded_server):
    async def seed():
        async with get_session_factory().begin() as db:
            sid, _ = await credits(
                db, 1, providers=("comicvine",), names=("Xermanico",), roles=("artist",)
            )
            iid = await db.scalar(select(Issue.id).where(Issue.series_id == sid))
            person = Creator(name="Xermanico")
            db.add(person)
            await db.flush()
            db.add(IssueCreator(issue_id=iid, creator_id=person.id, role="penciller"))
            return iid

    return seeded_server.run_on_server(seed())


@pytest.fixture
def credit_issue(seeded_server, review_fixture):
    yield review_fixture

    async def cleanup():
        async with get_session_factory().begin() as db:
            await db.execute(
                delete(IssueCreatorDecision).where(IssueCreatorDecision.issue_id == review_fixture)
            )

    seeded_server.run_on_server(cleanup())


def test_issue_credit_review(authed_page, seeded_server, credit_issue):
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/issues/{credit_issue}")
    dialog = page.get_by_role("dialog", name="Review creator credit")
    pending = page.get_by_role("button", name="Review credit: Xermanico")
    pending.press("Enter")
    link = dialog.get_by_role("button", name="Link profile: Comic Vine #71")
    expect(link).to_be_visible()
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert_no_axe_violations(page, name="issue-credit", include=["#creator-credit-dialog"])
    page.keyboard.press("Escape")
    expect(pending).to_be_focused()
    pending.click()
    link.click()
    expect(dialog).not_to_be_visible()
    linked = page.get_by_role("button", name="Linked: Xermanico")
    expect(linked).to_be_focused()
    expect(page.get_by_role("button", name="View profile for Xermanico")).to_be_visible()
    linked.click()
    dialog.get_by_role("button", name="Keep local").click()
    local = page.get_by_role("button", name="Kept local: Xermanico")
    expect(local).to_be_focused()
    local.click()
    dialog.get_by_role("button", name="Undo").click()
    expect(pending).to_be_focused()


@pytest.fixture(scope="module")
def byline_issues(seeded_server):
    async def seed():
        async with get_session_factory().begin() as db:
            sid, _ = await credits(
                db, 3, providers=("gcd",), names=("Profile Name",), roles=("artist, cover artist",)
            )
            return (
                await db.scalars(select(Issue.id).where(Issue.series_id == sid).order_by(Issue.id))
            ).all()

    ids = seeded_server.run_on_server(seed())
    return dict(zip(("chromium", "firefox", "webkit"), ids, strict=True))


def test_structured_byline(authed_page, seeded_server, byline_issues, browser_name):
    iid = byline_issues[browser_name]
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/issues/{iid}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    editor = page.get_by_role("dialog", name="Edit issue metadata")
    editor.get_by_role("button", name="Add creator", exact=True).click(timeout=4500)
    editor.get_by_label("Credited as").fill("Cover Artist")
    editor.get_by_label("Credit target", exact=True).click()
    page.get_by_role("option", name="Cover", exact=True).click()
    editor.get_by_label("Add role", exact=True).click()
    page.get_by_role("option", name="Colorist", exact=True).click()
    editor.get_by_role("button", name="Apply credit").click()
    expect(editor.get_by_text("cover colorist", exact=True)).to_be_visible()
    editor.get_by_role("button", name="Add creator", exact=True).click()
    editor.get_by_label("Creator profile", exact=True).click()
    page.get_by_label("Search credited profiles").fill("Profile Name")
    page.get_by_role("option", name="Profile Name").click()
    byline = editor.get_by_label("Credited as")
    expect(byline).to_have_value("Profile Name")
    # The toolbar must not steal a column from every row on narrow screens.
    group = editor.get_by_role("group", name="Creator credits", exact=True)
    assert byline.bounding_box()["width"] > 0.75 * group.bounding_box()["width"]
    byline.fill("A. Byline")
    apply = editor.get_by_role("button", name="Apply credit")
    expect(apply).to_be_disabled()
    for role in ("Penciller", "Inker"):
        editor.get_by_label("Add role", exact=True).click()
        page.get_by_role("option", name=role, exact=True).click()
    expect(editor.get_by_role("button", name="Save changes")).to_be_disabled()
    assert editor.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert_no_axe_violations(
        page, name="structured-credits", include=['[aria-labelledby="issue-editor-title"]']
    )
    apply.click()
    expect(editor.get_by_role("button", name="Edit credit: A. Byline")).to_be_visible()
    editor.get_by_role("button", name="Add creator", exact=True).click()
    editor.get_by_label("Creator profile", exact=True).click()
    page.get_by_role("option", name="Profile Name").click()
    byline.fill("J. Cover")
    editor.get_by_label("Credit target", exact=True).click()
    page.get_by_role("option", name="Cover", exact=True).click()
    editor.get_by_label("Add role", exact=True).click()
    page.get_by_role("option", name="Colorist", exact=True).click()
    apply.click()
    editor.get_by_role("button", name="Save changes").click()
    expect(editor).to_be_hidden()
    profile = page.get_by_role("button", name="View profile for A. Byline")
    expect(profile).to_be_visible()
    expect(profile).to_contain_text("J. Cover")
    expect(profile.locator(".issue-domain-creator-role")).to_have_text(
        ["inker, penciller", "cover colorist"]
    )
    expect(page.get_by_role("button", name="Kept local: Cover Artist")).to_be_visible()
    profile.click()
    dialog = page.get_by_role("dialog", name="Creator profile", exact=True)
    expect(dialog.get_by_role("heading", name="Profile Name")).to_be_visible()
    issues = dialog.get_by_role("list", name="Library issues")
    row = issues.get_by_role("listitem").filter(has=page.locator(f'a[href="/issues/{iid}"]'))
    expect(row.get_by_text("A. Byline", exact=True)).to_be_visible()
    expect(row.get_by_text("J. Cover", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Inker", exact=True).click()
    expect(dialog.get_by_role("button", name="Inker", exact=True)).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(row).to_contain_text("Penciller")
    expect(row).to_contain_text("Cover Colorist")
    expect(row).not_to_contain_text("Cover Artist")
    dialog.get_by_role("button", name="Provider evidence").click()
    expect(dialog.get_by_role("button", name="Provider evidence")).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(issues).not_to_contain_text("A. Byline")


@pytest.fixture(scope="module")
def profile_issue(seeded_server):
    async def seed():
        async with get_session_factory().begin() as db:
            sid, people = await credits(db, count=52, providers=("metron",))
            mid = people["metron"].id
            people["metron"].biography = "A long biography. " * 30
            people["metron"].aliases = ["A" * 80]
            issue = await db.scalar(
                select(Issue).where(Issue.series_id == sid, Issue.issue_number == 1)
            )
            person = Creator(name="Kurt Busiek")
            db.add(person)
            await db.flush()
            db.add(IssueCreator(issue_id=issue.id, creator_id=person.id, role="writer"))
            last = await db.scalar(
                select(CreatorCredit)
                .where(CreatorCredit.profile_id == mid)
                .order_by(CreatorCredit.id.desc())
            )
            last.role = "editor"
            return issue.id

    return seeded_server.run_on_server(seed())


def test_creator_profile_navigation(authed_page, seeded_server, profile_issue):
    page = authed_page
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/issues/{profile_issue}")
    trigger = page.get_by_role("button", name="View profile for Kurt Busiek")
    expect(trigger).to_be_visible()
    assert_no_axe_violations(
        page, name="creator-cards", include=["[data-testid=issue-creators-section]"]
    )
    trigger.press("Enter")
    dialog = page.get_by_role("dialog", name="Creator profile", exact=True)
    expect(dialog.get_by_role("button", name="Saved in library")).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(dialog).to_contain_text("1 library issue")
    expect(dialog.get_by_role("link")).to_have_count(1)
    dialog.get_by_role("button", name="Provider evidence").click()
    expect(dialog).to_contain_text("52 library issues")
    dialog.get_by_text("Biography", exact=True).click()
    expect(dialog.get_by_text("A long biography.", exact=False)).to_be_visible()
    assert dialog.locator("#creator-issue-list").evaluate("el => el.scrollWidth <= el.clientWidth")
    assert_no_axe_violations(page, name="creator-profile", include=["#creator-issues"])
    dialog.get_by_role("button", name="Writer", exact=True).click()
    expect(dialog).to_contain_text("51 library issues")
    dialog.get_by_role("button", name="Next").click()
    expect(dialog.get_by_role("link", name="The Secret #51", exact=True)).to_be_visible()
    expect(dialog.get_by_role("link")).to_have_count(1)
    # The replacement controls are visible before HTMX binds their click handlers.
    expect(dialog.locator("#creator-issue-list.htmx-settling")).to_have_count(0)
    dialog.get_by_role("button", name="Editor", exact=True).click()
    expect(dialog.get_by_role("link", name="The Secret #52", exact=True)).to_be_visible()
    expect(dialog.get_by_role("button", name="Previous")).to_have_count(0)
    page.keyboard.press("Escape")
    expect(trigger).to_be_focused()
    trigger.click()
    expect(dialog.get_by_role("button", name="Saved in library")).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(dialog.get_by_role("link")).to_have_count(1)
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(dialog).not_to_be_visible()
    expect(trigger).to_be_focused()
    expect(page).to_have_url(f"{seeded_server}/issues/{profile_issue}")
