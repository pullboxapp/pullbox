"""Correct one imported direct-pack member through the issue page."""

from pathlib import Path

import pytest
from playwright.sync_api import expect
from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.database import get_session_factory
from pullbox.models import LibraryFile
from pullbox.models.direct_acquisition import DirectAcquisitionState
from pullbox.models.download import DownloadHistory
from pullbox.services import direct_acquisition_executor
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_import_pair_editor_follow_up import seeded_server as seeded_server
from tests.e2e.test_torrent_metadata_review import apply_page_count_review
from tests.integration.metadata_identity.test_direct_pack_writer_boundary import (
    tagged_direct_artifact,
)
from tests.integration.metadata_identity.test_direct_paired_metadata import execute

pytestmark = pytest.mark.e2e


def test_review_one_member_of_completed_direct_pack(
    authed_page, seeded_server, tmp_path, monkeypatch
):
    monkeypatch.setenv("PULLBOX_METADATA_PAIRED_DIRECT_WRITER_ENABLED", "false")
    monkeypatch.setattr(direct_acquisition_executor, "request_story_arc_sync_now", lambda: None)
    get_settings.cache_clear()
    factory = get_session_factory()

    async def import_pack():
        attempt, artifact, source, expected = await tagged_direct_artifact(
            factory, tmp_path, "pack", 2
        )
        assert (
            await execute(factory, tmp_path, attempt, artifact)
        ).state is DirectAcquisitionState.COMPLETED
        assert not source.exists()
        async with factory() as db:
            files = list(
                await db.scalars(select(LibraryFile).where(LibraryFile.issue_id.in_(expected)))
            )
            return {file.issue_id: Path(file.file_path) for file in files}, expected

    files, expected = _run_async_blocking(import_pack())
    sibling, issue = expected
    assert expected[sibling][0] == 2 and expected[issue][0] == 12
    before = files[sibling].read_bytes(), files[sibling].stat().st_mtime_ns
    page = authed_page
    page.goto(f"{seeded_server}/issues/{sibling}")
    expect(page.get_by_role("button", name="Edit metadata", exact=True)).to_be_visible()
    notice = page.get_by_test_id("download-metadata-preserved")
    expect(notice).to_have_count(0)
    page.goto(f"{seeded_server}/issues/{issue}")
    expect(notice).to_contain_text(
        "ComicInfo.xml would have recorded 2 pages; MetronInfo.xml recorded 12."
    )
    _, members, original = expected[issue]
    apply_page_count_review(page, files[issue], original, members, notice)
    assert (files[sibling].read_bytes(), files[sibling].stat().st_mtime_ns) == before

    async def check_history():
        async with factory() as db:
            record = await db.scalar(
                select(DownloadHistory).where(DownloadHistory.issue_id == sibling)
            )
            assert record.imported_at is not None

    _run_async_blocking(check_history())
