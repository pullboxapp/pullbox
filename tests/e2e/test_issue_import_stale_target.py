"""A stale issue tab must not silently replace a newly acquired comic."""

from pathlib import Path
from zipfile import ZipFile

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.database import get_session_factory
from pullbox.models import LibraryFile
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_import_pair_editor_follow_up import seeded_server as seeded_server
from tests.integration.metadata_identity.test_download_paired_metadata import write_tagged_download
from tests.integration.metadata_identity.test_manual_import_preserved_pair import (
    tagged_manual_source,
)
from tests.unit.test_nonzip_metadata_writing import nonzip_archive

pytestmark = pytest.mark.e2e


def pick(page, path):
    page.get_by_test_id("issue-action-import").click()
    picker = page.get_by_test_id("file-browser-modal")
    entry = picker.get_by_test_id("file-browser-file-entry").get_by_text(path.name, exact=True)
    if not entry.is_visible():
        for part in path.parent.resolve().parts[1:]:
            picker.get_by_test_id("file-browser-directory-entry").get_by_text(
                part, exact=True
            ).click()
    entry.click()


def test_wanted_tab_rechecks_current_file_before_replacement(
    authed_page, seeded_server, tmp_path, monkeypatch
):
    monkeypatch.setenv("PULLBOX_METADATA_PAIRED_IMPORT_WRITER_ENABLED", "false")
    get_settings.cache_clear()
    factory = get_session_factory()
    issue, first, _ = _run_async_blocking(tagged_manual_source(factory, tmp_path, 2, "copy"))
    members = write_tagged_download(tmp_path / "replacement.cbz", 12)
    second = nonzip_archive(first.with_suffix(".cb7"), list(members.items()))
    sources = [p.read_bytes() for p in (first, second)]
    url = f"{seeded_server}/issues/{issue}"
    page = authed_page
    page.goto(url)
    expect(page.get_by_test_id("issue-detail-status-row")).to_contain_text("Wanted")
    other = page.context.new_page()
    try:
        other.goto(url)
        pick(other, first)
        expect(other.get_by_test_id("issue-detail-status-row")).to_contain_text(
            "Owned", timeout=15000
        )
    finally:
        other.close()

    async def current_path():
        async with factory() as db:
            return Path(
                await db.scalar(select(LibraryFile.file_path).where(LibraryFile.issue_id == issue))
            )

    owned = _run_async_blocking(current_path())
    before = owned.read_bytes()
    starts = []
    page.on("request", lambda r: starts.append(r) if r.url.endswith("/import-file/start") else None)
    pick(page, second)
    confirm = page.get_by_role("dialog", name="Replace Issue File")
    expect(confirm.get_by_role("button", name="Replace File", exact=True)).to_be_visible()
    confirm.get_by_role("button", name="Cancel", exact=True).click()
    assert not starts and owned.read_bytes() == before
    page.reload()
    pick(page, second)
    with page.expect_response(f"**/issues/{issue}/import-file/start") as started:
        confirm.get_by_role("button", name="Replace File", exact=True).click()
    assert started.value.status == 202
    expect(page.get_by_test_id("download-metadata-preserved")).to_contain_text(
        "MetronInfo.xml recorded 12", timeout=20000
    )
    with ZipFile(_run_async_blocking(current_path())) as current:
        assert {n: current.read(n) for n in current.namelist()} == members
    assert [p.read_bytes() for p in (first, second)] == sources
    assert any(p.read_bytes() == before for p in (tmp_path / "trash").rglob("*.cbz"))
