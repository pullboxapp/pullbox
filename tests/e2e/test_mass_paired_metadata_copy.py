"""Mass Convert metadata writer, required checks and explicit repacking."""

import pytest
from playwright.sync_api import expect

from pullbox.config import get_settings
from tests.e2e.accessibility import assert_no_axe_violations

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390), ("tron", 1280)])
@pytest.mark.parametrize("paired", [True, False], ids=["paired", "comicinfo-only"])
def test_mass_paired_metadata_copy_and_keyboard_toggle(
    authed_page, seeded_server, monkeypatch, theme, width, paired
):
    settings = get_settings().model_copy(
        update={"metadata_paired_conversion_writer_enabled": paired}
    )
    monkeypatch.setattr("pullbox.ui.utilities_routes.get_settings", lambda: settings)
    page = authed_page
    page.set_viewport_size({"width": width, "height": 1000})
    page.emulate_media(reduced_motion="reduce")
    page.goto(f"{seeded_server}/utilities/mass-convert")
    page.evaluate("theme => applyTheme(theme)", theme)

    label = "Embed paired metadata" if paired else "Embed ComicInfo.xml"
    expect(page.get_by_text(label, exact=True)).to_be_visible()
    help_text = page.locator("#utilities-mass-convert-metadata-help")
    expect(help_text).to_contain_text(
        "ComicInfo.xml and MetronInfo.xml" if paired else "This step updates only ComicInfo.xml."
    )
    if not paired:
        expect(help_text).to_contain_text("MetronInfo.xml")
    expect(help_text).to_be_visible()
    checkbox = page.locator('input[x-model="steps.metadata"]')
    expect(checkbox).to_be_checked()
    checkbox.focus()
    checkbox.press("Space")
    expect(checkbox).not_to_be_checked()
    expect(checkbox).to_be_focused()
    expect(help_text).not_to_be_visible()
    checkbox.press("Space")
    expect(help_text).to_be_visible()
    expect(checkbox).to_be_focused()
    verify = page.get_by_role("checkbox", name="Verify integrity (required)")
    expect(verify).to_be_checked()
    expect(verify).to_be_disabled()
    advanced = page.get_by_text("Advanced options", exact=True)
    advanced.press("Enter")
    repack = page.get_by_role("checkbox", name="Repack existing CBZ files")
    expect(repack).to_be_visible()
    expect(repack).not_to_be_checked()
    expect(page.get_by_test_id("utilities-mass-convert-footer-dock")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_no_axe_violations(
        page,
        name=f"mass-metadata-{paired}-{theme}",
        include=['[data-testid="utilities-mass-convert-workspace"]'],
    )


def test_mass_convert_requires_current_preview_and_explicit_repack(authed_page, seeded_server):
    page = authed_page

    def preview(route):
        request = route.request.post_data_json
        assert request["embed_metadata"] is True
        repack = request["repack_cbz"]
        route.fulfill(
            json={
                "item_count": int(repack),
                "preview_key": "repack" if repack else "convert",
                "repack_count": int(repack),
                "excluded_cbz_count": int(not repack),
                "total_size_bytes": 500 if repack else 0,
                "items": [
                    {
                        "action": "Repack",
                        "file_path": "/library/book.cbz",
                        "source_name": "book.cbz",
                        "source_format": "CBZ",
                        "output_name": "book.cbz",
                        "size_bytes": 500,
                    }
                ]
                if repack
                else [],
            }
        )

    page.route("**/api/v1/utilities/mass-convert/preview", preview)
    page.route("**/api/v1/utilities/jobs", lambda route: route.fulfill(status=422, json={}))
    page.goto(f"{seeded_server}/utilities/mass-convert")
    start = page.get_by_test_id("utilities-mass-convert-start")
    page.get_by_test_id("utilities-mass-convert-scope-library").click()
    expect(page.get_by_text("1 existing CBZ skipped")).to_be_visible()
    expect(start).to_be_disabled()
    page.get_by_text("Advanced options", exact=True).click()
    repack = page.get_by_role("checkbox", name="Repack existing CBZ files")
    repack.press("Space")
    expect(page.get_by_text("1 to repack")).to_be_visible()
    expect(page.get_by_role("cell", name="Repack")).to_be_visible()
    expect(start).to_be_enabled()
    repack.uncheck()
    expect(page.get_by_text("1 existing CBZ skipped")).to_be_visible()
    expect(start).to_be_disabled()
    repack.check()
    with page.expect_request("**/api/v1/utilities/jobs") as job:
        start.click()
    config = job.value.post_data_json["config"]
    assert config["repack_cbz"] is True
    assert config["preview_key"] == "repack"
    assert config["steps"] == [1, 2, 4]
