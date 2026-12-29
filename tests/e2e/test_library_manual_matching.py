"""Manual matching must show a review, not assign an issue on picker click."""

from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from pullbox.database import get_session_factory
from pullbox.models.issue import Issue
from pullbox.models.library import LibraryRoot
from pullbox.models.series import Series
from tests.e2e.conftest import _LiveServerURL, seeded_library_dir
from tests.e2e.pages.library import LibraryPage
from tests.integration.metadata_identity.test_library_matching import _unlinked
from tests.integration.metadata_identity.test_rescan_identity import _comic

pytestmark = pytest.mark.e2e


async def _seed(root: Path) -> int:
    async with get_session_factory()() as session:
        folder = root / "Harbor Lights"
        folder.mkdir()
        library = LibraryRoot(name=root.name, path=str(root), enabled=True)
        series = Series(title=f"Harbor Lights {root.name}", sort_title="harbor lights")
        session.add_all([library, series])
        await session.flush()
        issue = Issue(series_id=series.id, issue_number=3, comicvine_id=71000 + series.id)
        session.add(issue)
        await session.flush()
        session.add(Issue(series_id=series.id, issue_number=4))
        path = _comic(folder, "loose.cbz", ci="<Number>3</Number>")
        file = await _unlinked(session, library, issue, path)
        await session.commit()
        return file.id


def test_local_comparison_and_confirmation(
    seeded_server: _LiveServerURL, authed_page: Page, tmp_path: Path
) -> None:
    file_id = seeded_server.run_on_server(_seed(tmp_path.resolve()))
    page = authed_page
    title = f"Harbor Lights {tmp_path.name}"
    page.set_viewport_size({"width": 390, "height": 740})
    page.goto(f"{seeded_server}/library/matching")
    row = page.locator(f"#match-file-{file_id}")
    dialog = page.get_by_role("dialog", name="Review match")
    save = dialog.get_by_role("button", name="Match file", exact=True)
    posts = []
    page.on("request", lambda r: posts.append(r.url) if r.url.endswith("/library/match") else None)
    row.get_by_role("button", name="Review match").click()
    expect(dialog).to_contain_text("ComicInfo.xml")
    expect(save).not_to_be_visible()
    for number in (4, 3):
        dialog.locator(
            "button", has_text="Choose another issue" if number == 3 else "Search library series"
        ).click()
        dialog.get_by_label("Search library series").fill(title)
        dialog.get_by_role("button", name=title, exact=False).click()
        dialog.get_by_role("button", name=f"Review #{number}").click()
        if number == 4:
            expect(dialog).to_contain_text("issue number differs")
            expect(save).not_to_be_visible()
    expect(save).to_be_visible()
    expect(dialog).to_contain_text("Comic Vine 71")
    assert dialog.evaluate("(el) => el.scrollWidth <= el.clientWidth")
    assert not posts
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()
    expect(row).to_be_visible()
    page.set_viewport_size({"width": 1280, "height": 900})
    row.get_by_role("button", name="Review match").click()
    dialog.get_by_role("button", name="Search library series").click()
    dialog.get_by_label("Search library series").fill(title)
    dialog.get_by_role("button", name=title, exact=False).click()
    dialog.get_by_role("button", name="Review #3").click()
    expect(dialog).to_contain_text("Confirm the match")
    save.click()
    expect(row).to_have_count(0)
    assert len(posts) == 1


def test_properties_show_the_assigned_issue(
    seeded_server: _LiveServerURL, authed_page: Page
) -> None:
    library = LibraryPage(authed_page, seeded_server)
    library.goto_path(str(seeded_library_dir() / "01-batman"))
    library.right_click_row("Batman 001 (2016).cbz")
    library.context_action("properties").click()
    expect(library.properties_modal).to_contain_text("Primary file")
    expect(library.properties_modal).to_contain_text("Batman (2016) #1")
    expect(library.properties_modal.get_by_role("link", name="Issue details")).to_be_visible()
