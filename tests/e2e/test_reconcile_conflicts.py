"""Reconcile uses the saved local comparison and never publishes the comic."""

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.models import Issue
from tests.e2e.accessibility import assert_no_axe_violations
from tests.integration.metadata_identity.test_metadata_conflicts import example

pytestmark = pytest.mark.e2e


def test_review_conflicts(authed_page, seeded_server, tmp_path):
    path, iid = seeded_server.run_on_server(example(get_session_factory(), tmp_path))
    before = path.read_bytes()
    page = authed_page
    page.set_viewport_size({"width": 320, "height": 860})
    page.goto(f"{seeded_server}/utilities/reconcile-metadata")
    panel = page.locator("#metadata-conflicts")
    panel.get_by_label("Filter conflicts by series title").fill("Example")
    panel.get_by_role("button", name="Preview metadata conflicts").click()
    choice = panel.get_by_label("Source for Summary")
    expect(choice).to_have_value("", timeout=15000)
    panel.get_by_role("link", name="Needs review").click()
    expect(panel.get_by_role("link", name="Example #50-X")).to_have_attribute(
        "href", f"/issues/{iid}"
    )
    expect(panel).to_contain_text("File summary")
    assert panel.evaluate("el=>el.scrollWidth<=el.clientWidth+1")
    assert_no_axe_violations(page, name="conflict-review", include=["#metadata-conflicts"])
    choice.select_option(label="ComicInfo.xml")
    panel.get_by_role("button", name="Save library decision").click()
    expect(panel).to_contain_text("Library decision saved")
    page.reload()
    expect(panel).to_contain_text("Summary: ComicInfo.xml (protected)")
    expect(choice).to_have_count(0)
    expect(panel).to_contain_text("File summary")
    assert page.url.endswith(f"#metadata-conflict-{iid}")

    async def saved():
        async with get_session_factory()() as db:
            return (await db.get(Issue, iid)).description

    assert seeded_server.run_on_server(saved()) == "File summary"
    assert path.read_bytes() == before
    panel.get_by_role(
        "button", name="Preview synchronization of all saved decisions in this run"
    ).click()
    preview = page.locator("#sync-results")
    expect(preview).to_contain_text("Decisions saved in Reconcile", timeout=15000)
    expect(preview.get_by_role("link", name="Example #50-X")).to_have_attribute(
        "href", f"/issues/{iid}", timeout=20000
    )
    expect(preview.get_by_role("checkbox", checked=True)).to_have_count(0)
    expect(preview).not_to_contain_text("series.json:")
    assert path.read_bytes() == before
