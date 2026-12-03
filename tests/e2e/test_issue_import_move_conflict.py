"""A one-file Copy instead decision must not inherit an old replacement confirmation."""

from pathlib import Path
from zipfile import ZipFile

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.database import get_session_factory
from pullbox.models import LibraryFile
from pullbox.models.config import SystemConfig
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_import_pair_editor_follow_up import seeded_server as seeded_server
from tests.e2e.test_issue_import_stale_target import pick
from tests.integration.metadata_identity.test_download_paired_metadata import write_tagged_download
from tests.integration.metadata_identity.test_manual_import_preserved_pair import (
    tagged_manual_source,
)
from tests.integration.metadata_identity.test_manual_import_preserved_pair import (
    unpaired_import as unpaired_import,
)
from tests.unit.test_nonzip_metadata_writing import nonzip_archive

pytestmark = pytest.mark.e2e


@pytest.mark.usefixtures("unpaired_import")
def test_copy_instead_rechecks_owned_target(authed_page, seeded_server, tmp_path, monkeypatch):
    factory = get_session_factory()
    issue, first, _ = _run_async_blocking(tagged_manual_source(factory, tmp_path, 2, "move"))
    monkeypatch.setenv("HOME", str(first.parent.resolve()))
    members = write_tagged_download(tmp_path / "replacement.cbz", 12)
    second = nonzip_archive(first.with_suffix(".cb7"), list(members.items()))
    before = second.read_bytes(), second.stat().st_mtime_ns
    page = authed_page
    page.goto(f"{seeded_server}/issues/{issue}")
    pick(page, first)
    expect(page.get_by_test_id("issue-detail-status-row")).to_contain_text("Owned", timeout=15000)
    assert not first.exists()

    async def owned_path():
        async with factory() as db:
            assert (await db.get(SystemConfig, "post_processing_method")).value == "move"
            return Path(
                await db.scalar(select(LibraryFile.file_path).where(LibraryFile.issue_id == issue))
            )

    owned = _run_async_blocking(owned_path())
    original = owned.read_bytes()
    confirm = page.get_by_role("dialog", name="Replace Issue File")
    modal = page.get_by_test_id("issue-import-modal")
    starts = []
    page.on(
        "request",
        lambda r: starts.append(r.post_data_json) if r.url.endswith("/import-file/start") else None,
    )
    for cancel in (True, False):
        page.reload()
        pick(page, second)
        confirm.get_by_role("button", name="Replace File", exact=True).click()
        expect(modal.get_by_role("button", name="Copy instead")).to_be_visible(timeout=15000)
        expect(modal).to_contain_text("The source was not moved")
        assert owned.read_bytes() == original
        assert (second.read_bytes(), second.stat().st_mtime_ns) == before
        assert not list((tmp_path / "trash").rglob("*.cbz"))
        assert not starts[-1].get("preserve_source")
        submitted = len(starts)
        with page.expect_response("**/import-file/metadata-preview") as recheck:
            modal.get_by_role("button", name="Copy instead").click()
        reviewed_target = recheck.value.headers["x-pullbox-import-target"]
        replace = confirm.get_by_role("button", name="Replace File", exact=True)
        expect(replace).to_be_visible()
        if cancel:
            confirm.get_by_role("button", name="Cancel", exact=True).click()
            expect(replace).not_to_be_visible()
            assert len(starts) == submitted and owned.read_bytes() == original
        else:
            replace.click()
    expect(page.get_by_test_id("download-metadata-preserved")).to_contain_text(
        "MetronInfo.xml recorded 12", timeout=15000
    )
    assert len(starts) == 3 and starts[-1]["preserve_source"] is True
    assert starts[-1]["reviewed_target"] == reviewed_target != "unowned"
    with ZipFile(_run_async_blocking(owned_path())) as current:
        assert {n: current.read(n) for n in current.namelist()} == members
    assert (second.read_bytes(), second.stat().st_mtime_ns) == before
    assert any(p.read_bytes() == original for p in (tmp_path / "trash").rglob("*.cbz"))
