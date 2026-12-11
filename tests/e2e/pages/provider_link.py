"""Shared expectations for the provider picker on series and story arcs."""

from playwright.sync_api import Locator, expect


def check_provider_picker(dialog: Locator, title_label: str) -> None:
    expect(dialog.get_by_role("button", name="Close review")).to_be_visible()
    search = dialog.locator('[data-search-field-contract="baseline-v2"]')
    expect(search).to_be_visible()
    provider = dialog.get_by_label("Provider", exact=True)
    title = dialog.get_by_label(title_label, exact=True)
    gaps = []
    for control, shell in [(provider, provider), (title, search)]:
        label = dialog.locator(f'label[for="{control.get_attribute("id")}"]')
        box, field = label.bounding_box(), shell.bounding_box()
        assert box and field
        gaps.append(field["y"] - (box["y"] + box["height"]))
    assert min(gaps) >= 6 and abs(gaps[0] - gaps[1]) <= 1
    initial = title.input_value()
    search.get_by_role("button", name="Clear search").click()
    expect(title).to_be_focused()
    expect(title).to_have_value("")
    title.fill(initial)
