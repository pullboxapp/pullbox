"""Keyboard, layout and production markup checks for shared sort headers."""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

import pytest
from playwright.sync_api import expect

from pullbox.ui.library_presenters import library_href
from pullbox.ui.routes import templates
from pullbox.ui.table_sorting import SortColumn

if TYPE_CHECKING:
    from playwright.sync_api import Page

pytestmark = pytest.mark.e2e


def test_sort_headers_in_two_tables_keep_their_own_focus_and_order(page: Page) -> None:
    template = templates.env.from_string("""
        {% from "components/sort_header.html" import sort_header %}
        {% for density, applied in [("standard", "-size"), ("compact", "size")] %}
          <table class="downloads-table" aria-label="{{ density }}" data-density="{{ density }}">
            <thead><tr>{{ sort_header(size, applied, href) }}</tr></thead>
          </table>
        {% endfor %}
    """)
    page.set_content(
        template.render(
            size=SortColumn(
                "size", "Size", kind="bytes", align="right", first="desc", binding="size"
            ),
            href=partial(library_href, "/Comics"),
        )
    )
    page.add_style_tag(path="src/pullbox/ui/static/css/tailwind.css")

    for density, height, order, action in (
        ("standard", 40, "descending", "ascending"),
        ("compact", 36, "ascending", "descending"),
    ):
        table = page.get_by_role("table", name=density)
        expect(table.get_by_role("columnheader")).to_have_attribute("aria-sort", order)
        link = table.get_by_role("link", name=f"Size, sort {action}", exact=True)
        page.keyboard.press("Tab")
        expect(link).to_be_focused()
        expect(link).to_have_css("min-height", f"{height}px", timeout=1000)
        expect(link).to_have_css("font-size", "13px")
        expect(link).to_have_css("line-height", "18px")
        expect(link).to_have_css("font-weight", "600")
        expect(link).to_have_css("text-transform", "none")
        expect(link).to_have_css("outline-width", "2px")
        expect(link).to_have_css("outline-style", "solid")
        expect(link.locator("svg")).to_be_visible()
        expect(link).to_have_attribute(
            "href", f"/library?path=%2FComics&sort={'size' if action == 'ascending' else '-size'}"
        )


@pytest.mark.parametrize(
    ("path", "table_name", "tag", "labels"),
    [
        (
            "/library?sort=-size",
            "Library files and folders",
            "a",
            ["Name", "Items", "Size", "Type", "Modified"],
        ),
        (
            "/downloads?tab=history&sort=-size",
            "Download history",
            "button",
            ["Release", "Issue", "Status", "Client", "Size", "Updated"],
        ),
    ],
)
def test_migrated_tables_render_one_native_control_per_sortable_header(
    authed_page: Page, seeded_server: str, path: str, table_name: str, tag: str, labels: list[str]
) -> None:
    page = authed_page
    page.goto(seeded_server + path)
    table = page.get_by_role("table", name=table_name, exact=True)
    expect(table).to_be_visible()
    controls = table.locator(f'thead th[scope="col"].sort-header > {tag}.sort-header__control')
    assert [text.strip() for text in controls.all_text_contents()] == labels
    expect(table.locator("thead :is(a,button,[role=button])")).to_have_count(len(labels))
    expect(table.locator("thead [aria-sort]")).to_have_count(1)
    active = table.locator('th[aria-sort="descending"]')
    expect(active).to_have_text("Size")
    expect(active.locator(tag)).to_have_accessible_name("Size, sort ascending")
    expect(controls.locator('svg[aria-hidden="true"]')).to_have_count(len(labels))
    misplaced_icons = controls.evaluate_all(
        """controls => controls.filter(control =>
            control.querySelector('svg').getBoundingClientRect().left <=
            control.querySelector('span').getBoundingClientRect().right
        ).map(control => control.textContent.trim())"""
    )
    assert not misplaced_icons, (
        f"Sort icons must sit to the right of their labels: {misplaced_icons}"
    )


@pytest.mark.parametrize(
    ("path", "table_name"),
    [("/library", "Library files and folders"), ("/downloads?tab=history", "Download history")],
)
def test_narrow_table_keeps_keyboard_focus_visible_after_sort_and_restore(
    authed_page: Page, seeded_server: str, path: str, table_name: str
) -> None:
    page = authed_page
    page.set_viewport_size({"width": 320, "height": 850})
    page.goto(seeded_server + path)
    table = page.get_by_role("table", name=table_name)
    size = table.locator('thead [data-testid$="-sort-size"]')
    size.scroll_into_view_if_needed()
    size.focus()
    expect(size).to_be_in_viewport(ratio=0.99)
    page.keyboard.press("Enter")
    expect(table.locator('th[aria-sort="descending"]')).to_have_text("Size")
    expect(size).to_be_focused()
    expect(size).to_be_in_viewport(ratio=0.99, timeout=1500)
    page.go_back()
    expect(table.locator("th[aria-sort]")).not_to_have_text("Size")
    expect(size).to_be_focused()
    expect(size).to_be_in_viewport(ratio=0.99, timeout=1500)
