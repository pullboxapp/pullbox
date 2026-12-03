"""Select a real comic from an issue page and review only its managed copy."""

from pathlib import Path

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.database import get_session_factory
from pullbox.models import LibraryFile
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_import_pair_editor_follow_up import seeded_server as seeded_server
from tests.e2e.test_torrent_metadata_review import apply_page_count_review
from tests.integration.metadata_identity.test_manual_import_preserved_pair import (
    tagged_manual_source,
)

pytestmark = pytest.mark.e2e


def test_issue_picker_preserves_both_documents_until_review(
    authed_page, seeded_server, tmp_path, monkeypatch
):
    monkeypatch.setenv("PULLBOX_METADATA_PAIRED_IMPORT_WRITER_ENABLED", "false")
    get_settings.cache_clear()
    factory = get_session_factory()
    issue, source, members = _run_async_blocking(
        tagged_manual_source(factory, tmp_path, 12, "copy")
    )
    original = source.read_bytes()
    page = authed_page
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_test_id("issue-action-import").click()
    picker = page.get_by_test_id("file-browser-modal")
    for part in source.parent.resolve().parts[1:]:
        picker.get_by_test_id("file-browser-directory-entry").get_by_text(part, exact=True).click()
    with page.expect_response(f"**/issues/{issue}/import-file/start") as started:
        picker.get_by_test_id("file-browser-file-entry").get_by_text(
            source.name, exact=True
        ).click()
    assert started.value.status == 202
    expect(page.get_by_test_id("issue-detail-status-row")).to_contain_text("Owned", timeout=15000)
    notice = page.get_by_test_id("download-metadata-preserved")
    expect(notice).to_contain_text(
        "ComicInfo.xml would have recorded 2 pages; MetronInfo.xml recorded 12."
    )

    async def current_file():
        async with factory() as db:
            return Path(
                await db.scalar(select(LibraryFile.file_path).where(LibraryFile.issue_id == issue))
            )

    target = _run_async_blocking(current_file())
    assert not source.samefile(target)
    apply_page_count_review(page, target, original, members, notice)
    assert source.read_bytes() == original
