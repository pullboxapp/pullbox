"""Post-processing identity and recovery with disposable library files."""

from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.models import DownloadHistory, DownloadState, Issue, LibraryFile, Series
from pullbox.models.config import SystemConfig
from pullbox.models.issue import IssueType
from pullbox.models.library import FileFormat
from pullbox.schemas.issue_file_metadata import DownloadMetadataApproval
from pullbox.services.post_processing_metadata_review import (
    preview_download_metadata,
    queue_download_metadata_review,
)
from pullbox.services.post_processing_size_approval import PostProcessingSizeApprovalError
from pullbox.ui import post_processing_routes as pp
from tests.integration.metadata_identity.test_archive_metadata_binding import seed
from tests.integration.metadata_identity.test_dashboard_acquisition import download
from tests.integration.metadata_identity.test_download_paired_metadata import (
    completed_download,
    drain,
    paired_download_setting,
)
from tests.integration.metadata_identity.test_download_search_history import request
from tests.integration.metadata_identity.test_whats_new_issue_state import prepare

USER = SimpleNamespace(id=1, username="test", is_admin=True)


async def page(session, tab="history", query="", history_id=None):
    return (
        await pp.post_processing(
            request("/post-processing"),
            USER,
            session,
            tab,
            None,
            None,
            None,
            query,
            "issue",
            1,
            history_id,
        )
    ).body.decode()


async def test_history_exact_issue_sort_and_publication_on_all_surfaces(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory.begin() as s:
        _, series, special = await prepare(s, tmp_path, number="1A")
        special.issue_type = IssueType.ANNUAL
        other = Issue(series_id=series.id, issue_number=1)
        later = Issue(series_id=series.id, issue_number=11)
        s.add_all([other, later])
        await s.flush()
        for item in (other, special, later):
            row = download(item, DownloadState.FAILED, downloaded_path="download")
            row.title = "Badrock #11"
            s.add(row)
        queued = download(special, DownloadState.POST_PROCESSING)
        s.add(queued)
        await s.flush()
        for query, expected in [
            ("", [other.id, special.id, later.id]),
            ("Badrock #1", [other.id]),
            ("#1a", [special.id]),
            ("Badrock #11", [later.id]),
            ("% ", []),
            ("_", []),
        ]:
            ctx = await pp.load_post_processing_history_context(
                s, result_value=None, client_value=None, search_query=query, page=1, sort="issue"
            )
            assert [item.issue_id for item in ctx["history_items"]] == expected, query
        for body in (
            await page(s, "history", "#1A"),
            await page(s, "queue"),
            (await pp.htmx_pp_queue_detail(request("/"), queued.id, USER, s)).body.decode(),
        ):
            assert "Badrock #1A" in body and "Annual" in body


async def test_conversion_uses_current_trash_setting_without_rewriting_error(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    fid, iid, _, _, path = await seed(factory, tmp_path)
    error = "Configure a library trash directory before converting this download."
    async with factory.begin() as s:
        file = await s.get_one(LibraryFile, fid)
        file.file_path = str(path.with_suffix(".cbr"))
        file.file_format = FileFormat.CBR
        row = download(
            await s.get_one(Issue, iid),
            DownloadState.FAILED,
            downloaded_path="download",
            final_path=file.file_path,
            error_message=error,
        )
        s.add(row)
        await s.flush()
        assert 'href="/settings?tab=utilities"' in await page(s)
        s.add(
            SystemConfig(
                key="utility_trash_folder", value=str(tmp_path / "trash"), value_type="string"
            )
        )
        await s.flush()
        body = await page(s)
        assert "Retry conversion" in body
        assert f"pp-history-retry-{row.id}" in body
        assert "Original error" in body and error in body
        assert "Trash folder</a>" not in body
        assert f"pp-history-review-metadata-{row.id}" not in body
        await s.refresh(row)
        assert row.error_message == error and row.state == DownloadState.FAILED


@pytest.mark.usefixtures(paired_download_setting.__name__)
async def test_legacy_saved_cbz_review_survives_changed_error_wording(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    did, _, source = await completed_download(factory, tmp_path, conflict=True, torrent=True)
    original = source.read_bytes()
    await drain(factory)
    async with factory.begin() as s:
        row = await s.get_one(DownloadHistory, did)
        assert row.state == DownloadState.FAILED and row.final_path
        # Legacy imports predate both halves of the download registration receipt.
        file = await s.scalar(select(LibraryFile).where(LibraryFile.issue_id == row.issue_id))
        file.naming_snapshot = {
            key: value
            for key, value in (file.naming_snapshot or {}).items()
            if key != "download_registration"
        }
        row.recovery_history = []
        row.error_message = "The embedded metadata could not be safely reconciled."
    async with factory() as s:
        row = await s.get_one(DownloadHistory, did)
        body = await page(s, history_id=did)
        assert f"pp-history-review-metadata-{did}" in body
        assert "Original error" in body and row.error_message in body
        preview = await preview_download_metadata(s, row, {})
        assert [c.key for c in preview.conflicts] == ["series.issue_count"]
        choices = {"series.issue_count": "library"}
        approved = await preview_download_metadata(s, row, choices)
        assert approved.ready
        await queue_download_metadata_review(
            s,
            row,
            DownloadMetadataApproval(
                review_key=approved.review_key,
                choices=choices,
                expanded_bytes=approved.expanded_bytes,
                limit_bytes=approved.limit_bytes,
            ),
        )
        await s.commit()
    await drain(factory)
    async with factory() as s:
        row = await s.get_one(DownloadHistory, did)
        assert row.imported_at, row.error_message
        with ZipFile(row.final_path) as cbz:
            assert cbz.read("page.jpg") == b"page bytes"
            assert {"ComicInfo.xml", "MetronInfo.xml"}.issubset(cbz.namelist())
    assert source.read_bytes() == original


async def test_reused_path_and_active_claim_do_not_offer_review(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    fid, iid, _, _, path = await seed(factory, tmp_path)
    async with factory.begin() as s:
        row = download(
            await s.get_one(Issue, iid),
            DownloadState.FAILED,
            downloaded_path="download",
            final_path=str(path),
            error_message="The download's embedded metadata disagrees with its library metadata.",
            post_processing_claim_token="busy",
        )
        s.add(row)
        await s.flush()
        for changed in (False, True):
            if changed:
                row.post_processing_claim_token = None
                file = await s.get_one(LibraryFile, fid)
                file.naming_snapshot = {"download_registration": {"download_id": "other"}}
                await s.flush()
            body = await page(s)
            assert f"pp-history-review-metadata-{row.id}" not in body
            with pytest.raises(PostProcessingSizeApprovalError):
                await preview_download_metadata(s, row, {})


@pytest.mark.parametrize("publisher", ["DC", "DC Black Label"])
@pytest.mark.usefixtures(paired_download_setting.__name__)
async def test_review_uses_same_verified_aliases_as_acquisition(
    identity_probe_db, tmp_path, publisher
):
    from tests.api.test_automatic_metadata_sync import seed_provider_dates
    from tests.integration.metadata_identity.test_archive_metadata_publication import seed_archive

    _, factory, _ = identity_probe_db
    path, fid = await seed_archive(
        factory,
        tmp_path,
        comicinfo=(
            "<ComicInfo><Series>Example</Series><Number>50-X</Number>"
            "<Year>2026</Year><Month>1</Month><Day>7</Day>"
            f"<Publisher>{publisher}</Publisher><Count>4</Count></ComicInfo>"
        ),
    )
    async with factory.begin() as s:
        iid = (await s.get_one(LibraryFile, fid)).issue_id
        issue = await s.get_one(Issue, iid)
        sid = issue.series_id
        (await s.get_one(Series, sid)).issue_count = 5
        row = download(
            issue,
            DownloadState.FAILED,
            downloaded_path="download",
            final_path=str(path),
            error_message="The download's embedded metadata disagrees with its library metadata.",
        )
        s.add(row)
        await s.flush()
        did = row.id
    await seed_provider_dates(factory, sid, iid)
    async with factory() as s:
        row = await s.get_one(DownloadHistory, did)
        assert row.state == DownloadState.FAILED and row.final_path
        preview = await preview_download_metadata(s, row, {})
        expected = {"series.issue_count"}
        if publisher != "DC":
            expected.add("series.publisher")
        assert {c.key for c in preview.conflicts} == expected
        if publisher == "DC":
            choices = {"series.issue_count": "library"}
            approved = await preview_download_metadata(s, row, choices)
            assert approved.ready
            await queue_download_metadata_review(
                s,
                row,
                DownloadMetadataApproval(
                    review_key=approved.review_key,
                    choices=choices,
                    expanded_bytes=approved.expanded_bytes,
                    limit_bytes=approved.limit_bytes,
                ),
            )
            await s.commit()
    if publisher == "DC":
        await drain(factory)
        async with factory() as s:
            row = await s.get_one(DownloadHistory, did)
            assert row.imported_at, row.error_message
            with ZipFile(row.final_path) as comic:
                assert b"<Publisher>DC Comics</Publisher>" in comic.read("ComicInfo.xml")
