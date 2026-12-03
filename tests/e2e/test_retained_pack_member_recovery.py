"""A fresh worker can finish a retained pack after the catalog is corrected."""

import asyncio
import io
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from playwright.sync_api import expect
from sqlalchemy import select
from sqlalchemy.engine import make_url

from pullbox.config import get_settings
from pullbox.database import get_session_factory
from pullbox.models import Issue, LibraryFile, LibraryRoot, Series
from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    DirectArtifactAttempt,
)
from pullbox.models.download import DownloadHistory
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.tasks.direct_acquisition_task import get_direct_acquisition_runner
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_import_pair_editor_follow_up import seeded_server as seeded_server
from tests.integration.metadata_identity.test_direct_pack_writer_boundary import (
    seed_two_member_pack,
)
from tests.integration.metadata_identity.test_direct_paired_metadata import (
    execute,
    no_global_sync,  # noqa: F401
)

pytestmark = pytest.mark.e2e


def _original_worker():
    async def run():
        settings = get_settings()
        data = Path(settings.data_dir)
        assert Path(make_url(settings.db_url).database) == data.parent / "e2e_test.db"
        assert data.parent.name.startswith("pullbox-e2e-")
        factory = get_session_factory()
        root = data / "direct-downloads"
        attempt, artifact, (target, sibling), pack = await seed_two_member_pack(factory, root)
        with ZipFile(pack) as archive:
            other = archive.read("Canonical series #6.cbz")
        owned = root / "comics" / "owned-six.cbz"
        owned.write_bytes(other)
        book = io.BytesIO()
        with ZipFile(book, "w") as member:
            member.writestr("page.jpg", b"issue five page")
            member.writestr(
                "ComicInfo.xml",
                "<ComicInfo><Series>Canonical series</Series>"
                "<Number>5</Number><Count>7</Count></ComicInfo>",
            )
        with ZipFile(pack, "w") as archive:
            archive.writestr("Canonical series #5.cbz", book.getvalue())
            archive.writestr("Canonical series #6.cbz", other)
        original = pack.read_bytes()
        async with factory.begin() as db:
            series_id = (await db.get(Issue, target)).series_id
            (await db.get(Series, series_id)).issue_count = 5
            (await db.get(Issue, sibling)).status = IssueStatus.OWNED
            db.add(
                LibraryFile(
                    file_path=str(owned),
                    file_name=owned.name,
                    file_size=owned.stat().st_size,
                    file_format=FileFormat.CBZ,
                    library_root_id=await db.scalar(
                        select(LibraryRoot.id).where(LibraryRoot.path == str(owned.parent))
                    ),
                    file_modified_at=datetime.fromtimestamp(owned.stat().st_mtime, UTC),
                    issue_id=sibling,
                )
            )
        assert (
            await execute(factory, root, attempt, artifact)
        ).state is DirectAcquisitionState.INTERVENTION
        assert pack.read_bytes() == original
        return attempt, target, sibling, series_id, owned

    return asyncio.run(run())


@pytest.mark.usefixtures("no_global_sync")
def test_retry_retained_pack_after_original_worker_exits(authed_page, seeded_server, monkeypatch):
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
        attempt, target, sibling, series_id, owned = pool.submit(_original_worker).result(
            timeout=45
        )
    sibling_before = owned.read_bytes(), owned.stat().st_ino, owned.stat().st_mtime_ns
    factory = get_session_factory()
    resolver = AsyncMock(side_effect=AssertionError("A retained pack must not be reacquired"))
    monkeypatch.setattr(get_direct_acquisition_runner(), "_source_resolver", resolver)

    async def correct_catalog():
        async with factory.begin() as db:
            assert (
                await db.scalar(select(LibraryFile.id).where(LibraryFile.issue_id == target))
                is None
            )
            (await db.get(Series, series_id)).issue_count = 7

    page = authed_page
    page.goto(f"{seeded_server}/intervention?tab=recovery")
    expect(
        page.get_by_role("cell").filter(has_text="Metadata for issue #5 could not be reconciled.")
    ).to_be_visible()
    expect(page.get_by_role("button", name="Review metadata")).to_have_count(0)
    comparison = page.get_by_role("group", name="Metadata at last import check")
    page.get_by_role("button", name="Toggle details").click()
    expect(comparison.get_by_text("Series issue count", exact=True)).to_be_visible()
    expect(comparison.get_by_text("Library: 5", exact=True)).to_be_visible()
    expect(comparison.get_by_text("ComicInfo.xml: 7", exact=True)).to_be_visible()
    expect(comparison.get_by_text("MetronInfo.xml:")).to_have_count(0)

    async def restore_pre_upgrade_failure():
        async with factory.begin() as db:
            old_attempt = await db.get(DirectAcquisitionAttempt, attempt)
            old_artifact = (
                await db.scalars(
                    select(DirectArtifactAttempt).where(
                        DirectArtifactAttempt.acquisition_attempt_id == attempt
                    )
                )
            ).one()
            for row in (old_attempt, old_artifact):
                row.failure_code = "direct_metadata_review_required"
                row.error_message = (
                    "Pack metadata needs review. No pack issues were imported. "
                    "Check the member's ComicInfo.xml / MetronInfo.xml against its selected issue, "
                    "correct the source if needed, then retry."
                )
            pending = (
                await db.scalars(select(PendingMatch).where(PendingMatch.issue_id == target))
            ).one()
            details = {**pending.match_details, "failure_code": old_attempt.failure_code}
            details.pop("pack_review_reason", None)
            pending.match_details = details

    _run_async_blocking(restore_pre_upgrade_failure())
    page.reload()
    expect(page.get_by_role("button", name="Retry import")).to_be_visible()
    expect(page.get_by_role("button", name="Review metadata")).to_have_count(0)
    page.get_by_role("button", name="Toggle details").click()
    expect(comparison).to_have_count(0)
    page.get_by_role("button", name="Retry import").click()
    expect(
        page.get_by_text(
            "Continuing with the retained file. No new download was queued.", exact=True
        )
    ).to_be_visible()

    async def still_needs_review():
        async with asyncio.timeout(20):
            while True:
                async with factory() as db:
                    pending = await db.scalar(
                        select(PendingMatch).where(PendingMatch.issue_id == target)
                    )
                    if (
                        pending.status == PendingMatchStatus.PENDING
                        and pending.match_details["failure_code"] == "direct_pack_member_metadata"
                    ):
                        return
                await asyncio.sleep(0.1)

    _run_async_blocking(still_needs_review())
    page.reload()
    expect(
        page.get_by_role("cell").filter(has_text="Metadata for issue #5 could not be reconciled.")
    ).to_be_visible()
    _run_async_blocking(correct_catalog())
    page.get_by_role("button", name="Toggle details").click()
    expect(comparison.get_by_text("Library: 5", exact=True)).to_be_visible()
    page.get_by_role("button", name="Retry import").click()

    async def completed():
        async with asyncio.timeout(20):
            while True:
                async with factory() as db:
                    if (
                        await db.get(DirectAcquisitionAttempt, attempt)
                    ).state is DirectAcquisitionState.COMPLETED:
                        history = (
                            await db.scalars(
                                select(DownloadHistory).where(
                                    DownloadHistory.external_id == f"direct:{attempt}"
                                )
                            )
                        ).one()
                        assert history.imported_at is not None and history.issue_id == target
                        pending = (
                            await db.scalars(
                                select(PendingMatch).where(PendingMatch.issue_id == target)
                            )
                        ).one()
                        assert pending.status == PendingMatchStatus.APPROVED
                        files = list(
                            await db.scalars(
                                select(LibraryFile).where(
                                    LibraryFile.issue_id.in_((target, sibling))
                                )
                            )
                        )
                        assert len(files) == 2
                        return Path(next(f.file_path for f in files if f.issue_id == target))
                await asyncio.sleep(0.1)

    imported = _run_async_blocking(completed())
    with ZipFile(imported) as comic:
        assert comic.read("page.jpg") == b"issue five page"
        assert b"<Number>5</Number>" in comic.read("MetronInfo.xml")
    resolver.assert_not_awaited()
    assert (owned.read_bytes(), owned.stat().st_ino, owned.stat().st_mtime_ns) == sibling_before
    page.reload()
    expect(page.get_by_role("button", name="Retry import")).to_have_count(0)
