"""A saved utility preview can be reopened after leaving the page."""

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e


def test_reopen_rename_from_history_without_rescanning(authed_page, seeded_server):
    page = authed_page
    url = f"{seeded_server}/utilities/mass-rename"
    page.goto(url)
    root = page.locator("[x-data^='utilitiesMassRenamePage']")
    root.wait_for()
    requests = []
    page.on(
        "request",
        lambda req: requests.append(req.url) if req.url.endswith("/rename/preview") else None,
    )
    with page.expect_response(lambda response: response.url.endswith("/rename/preview")) as post:
        root.evaluate("el => window.Alpine.$data(el).setScope('library')")
    assert post.value.status == 202
    key = post.value.json()["job_id"]
    page.goto(f"{seeded_server}/utilities?tab=queue")
    page.goto(f"{url}?preview_run={key}")
    page.wait_for_function(
        """() => {
        const el = document.querySelector("[x-data^='utilitiesMassRenamePage']");
        return window.Alpine && el && window.Alpine.$data(el).previewLoaded;
    }""",
        timeout=10000,
    )
    expect(root).to_be_visible()
    assert root.evaluate("el => window.Alpine.$data(el).scope") == "library"
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("kind", "tool", "component", "options", "preview", "check"),
    [
        (
            "permissions",
            "permissions",
            "Permissions",
            dict(
                scope="library",
                folder_mode="750",
                file_mode="640",
                include_files=True,
                include_folders=False,
                include_artwork=False,
                include_arc_copies=True,
            ),
            dict(items=[], item_count=0, preview_token="saved"),
            "s.fileMode === '640' && s.runMode === 'dry_run' && !s.confirmApply && s.includeArcCopies",
        ),
        (
            "db-check",
            "db-check",
            "DbCheck",
            dict(checks=["relationships"]),
            dict(findings=[]),
            "s.checks.relationships && !s.checks.orphans",
        ),
        (
            "mass-convert",
            "mass-convert",
            "MassConvert",
            dict(scope="library", repack_cbz=True, embed_metadata=False),
            dict(items=[], item_count=0),
            "s.repackCbz && !s.steps.metadata && s.scope === 'library'",
        ),
        (
            "convert",
            "converter",
            "Converter",
            dict(
                scope="manual",
                file_paths=["/test/comic.pdf"],
                source_format="pdf",
                target_format="cbz",
                sync_metadata=False,
                pdf_quality="high",
            ),
            dict(files=[], blocked=[], total_count=0),
            "s.sourceFormat === 'pdf' && s.selectedFiles[0].name === 'comic.pdf'",
        ),
    ],
)
def test_restore_options_without_submitting_again(
    authed_page, seeded_server, kind, tool, component, options, preview, check
):
    page = authed_page
    posts = []
    page.on(
        "request",
        lambda req: (
            posts.append(req.url) if req.method == "POST" and "/utilities/" in req.url else None
        ),
    )
    page.route(
        f"**/api/v1/utilities/previews/{kind}/example",
        lambda route: route.fulfill(json={"options": options, "preview": preview}),
    )
    page.goto(f"{seeded_server}/utilities/{tool}?preview_run=example")
    page.wait_for_function(
        f"""() => {{
      const root = document.querySelector("[x-data^='utilities{component}Page']");
      if (!root || !window.Alpine) return false;
      const s = window.Alpine.$data(root);
      return s.previewLoaded && !s.previewLoading && {check};
    }}""",
        timeout=5000,
    )
    page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
    assert not posts


def test_cache_report_reopens_from_history(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/utilities/metadata-cache")
    page.get_by_role("button", name="Analyze cache").click()
    expect(page.get_by_text("Saved cache analysis.", exact=False)).to_be_visible(timeout=10000)
    url = page.url
    assert "/utilities/analysis/metadata-cache/" in url
    key = url.split("/")[-1]
    page.goto(f"{seeded_server}/utilities?tab=history&job_id={key}")
    page.locator(f"#utility-job-{key}").get_by_role("link", name="Metadata cache analysis").click()
    expect(page).to_have_url(url)
    expect(page.get_by_role("button", name="Clear obsolete")).to_be_visible()
