"""Shared expectations for Metadata Sources cards and the provider picker."""

from playwright.sync_api import Locator, expect


def click_with_spinner(dialog: Locator, button: Locator, url: str, message: str) -> None:
    """Hold just this request so even a fast response exercises the loading state."""
    page = dialog.page
    pending = []
    page.route(url, lambda route: pending.append(route), times=1)
    with page.expect_request(url):
        button.click()
    spinner = dialog.locator('[data-comicvine-search-loading-contract="v1"]:visible')
    try:
        expect(spinner).to_contain_text(message)
        expect(spinner.locator("svg.animate-spin")).to_be_in_viewport()
        expect(dialog.locator(".modal-footer:visible")).to_be_in_viewport()
        assert (
            spinner.bounding_box()["y"]
            < dialog.locator(".modal-footer:visible").bounding_box()["y"]
        )
    finally:
        if pending:
            pending[0].fallback()
    expect(spinner).to_have_count(0)


def assert_metadata_card_layout(card: Locator, *, narrow: bool = False) -> None:
    row = card.locator("[data-provider-row]").last
    expect(row).to_be_visible()
    bounds = card.bounding_box()
    providers = row.bounding_box()
    assert bounds and providers
    for label in ("Edit metadata", "Link provider", "Refresh metadata"):
        action = card.get_by_role("button", name=label, exact=True)
        expect(action).to_be_visible()
        box = action.bounding_box()
        assert box
        assert box["x"] + box["width"] <= bounds["x"] + bounds["width"]
        if not narrow:
            bottom = box["y"] + box["height"]
            assert abs(bottom - (providers["y"] + providers["height"])) < 0.5, label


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
