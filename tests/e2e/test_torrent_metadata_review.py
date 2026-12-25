"""Review a preserved download through the issue editor without changing the torrent."""

from pathlib import Path
from zipfile import ZipFile

import pytest
from defusedxml import ElementTree
from playwright.sync_api import expect

from pullbox.config import get_settings
from pullbox.database import get_session_factory
from pullbox.models.download import DownloadHistory
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_import_pair_editor_follow_up import seeded_server as seeded_server
from tests.integration.metadata_identity.test_download_paired_metadata import (
    completed_download,
    drain,
    write_tagged_download,
)

pytestmark = pytest.mark.e2e


def test_review_preserved_torrent_from_issue(authed_page, seeded_server, tmp_path, monkeypatch):
    monkeypatch.setenv("PULLBOX_METADATA_PAIRED_DOWNLOAD_WRITER_ENABLED", "false")
    get_settings.cache_clear()

    async def import_torrent():
        factory = get_session_factory()
        download_id, issue_id, source = await completed_download(
            factory, tmp_path.resolve(), method="hardlink", torrent=True
        )
        members = write_tagged_download(source, 12, conflicting_title=True)
        before = source.read_bytes()
        await drain(factory)
        async with factory() as session:
            dl = await session.get(DownloadHistory, download_id)
            assert dl.imported_at is not None, dl.error_message
            return issue_id, source, Path(dl.final_path), before, members

    issue_id, source, managed, original, members = _run_async_blocking(import_torrent())
    page = authed_page
    page.goto(f"{seeded_server}/issues/{issue_id}")
    notice = page.get_by_test_id("download-metadata-preserved")
    expect(notice).to_be_visible()
    assert_no_axe_violations(
        page,
        name="download-metadata-preserved",
        include=['[data-testid="issue-library-file-section"]'],
    )
    apply_title_review(page, managed, original, members, notice)
    assert source.read_bytes() == original


def apply_title_review(page, managed, original, members, notice):
    expect(notice).to_contain_text("Edit metadata")
    expect(notice).to_contain_text("review the differences")
    with page.expect_response("**/metadata-editor/preview") as initial:
        page.get_by_role("button", name="Edit metadata", exact=True).click()
        expect(
            page.get_by_role("button", name="Additional file fields", exact=True)
        ).to_be_visible()
    assert initial.value.ok, initial.value.text()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    dialog.get_by_role("button", name="Compare Title sources", exact=True).click()
    dialog.get_by_role("menuitem", name="ComicInfo.xml:", exact=False).click()
    expect(dialog.get_by_label("New Catalog page count", exact=True)).not_to_have_value("12")
    with page.expect_response("**/metadata-editor/preview") as response:
        dialog.get_by_role("button", name="Save changes", exact=True).click()
    assert response.value.ok
    preview = response.value.json()
    assert preview["ready"], [c["key"] for c in preview["conflicts"] if not c["selected"]]
    assert managed.read_bytes() == original
    dialog.get_by_role("button", name="Apply selected changes", exact=True).click()
    expect(dialog.get_by_text("Library and comic file saved.", exact=True)).to_be_visible(
        timeout=30000
    )
    with ZipFile(managed) as archive:
        for name in ("ComicInfo.xml", "MetronInfo.xml"):
            assert ElementTree.fromstring(archive.read(name)).findtext("PageCount") == "2"
            tag = "Title" if name == "ComicInfo.xml" else "Stories/Story"
            assert ElementTree.fromstring(archive.read(name)).findtext(tag) == "Archive title"
        for name in ("page-1.jpg", "page-2.jpg"):
            assert archive.read(name) == members[name]
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(notice).to_be_hidden()
    page.reload()
    expect(page.get_by_role("button", name="Edit metadata", exact=True)).to_be_visible()
    expect(notice).to_have_count(0)
