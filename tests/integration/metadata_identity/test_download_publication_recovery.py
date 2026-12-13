"""Only a proven, already-written download can be finished without another write."""

import os
import shutil
from datetime import UTC, datetime
from uuid import NAMESPACE_URL, uuid5

import pytest
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication, PublicationState
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.services.archive_metadata_publication import (
    inspect_archive_publication,
    publish_archive_publication,
    reconcile_archive_publication,
    record_archive_publication,
)
from pullbox.services.library_mutation_coordination import require_no_archive_publication
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared


async def interrupted_download(factory, tmp_path):
    async with prepared(factory, tmp_path) as (path, _, plan):
        binding = plan.target.binding
        issue_id = binding.metadata.issues[0].local_id
        async with factory.begin() as session:
            download = DownloadHistory(
                issue_id=issue_id,
                title="Example",
                download_url="test://download",
                download_client=DownloadClientType.AIRDCPP,
                state=DownloadState.FAILED,
                completed_at=datetime.now(UTC),
                downloaded_path="/Downloads/missing.cbz",
                final_path=str(path),
                error_message="A previous file operation needs review.",
            )
            session.add(download)
            await session.flush()
            download_id = download.id
        op = uuid5(NAMESPACE_URL, f"pullbox:download-metadata:{download_id}")
        async with factory.begin() as session:
            await record_archive_publication(session, plan, op)
        async with factory.begin() as session:
            receipt = await publish_archive_publication(session, op)
        # Replaced inode, then a remounted directory. Exact bytes and mtime survive.
        other = shutil.copy2(path, tmp_path / "other.cbz")
        other.replace(path)
        inspection = await inspect_archive_publication(receipt)
        async with factory.begin() as session:
            review = await reconcile_archive_publication(session, receipt, inspection)
            assert review.state == PublicationState.REVIEW
    folder = path.parent
    folder.rename(tmp_path / "old")
    folder.mkdir()
    shutil.copy2(tmp_path / "old" / path.name, path)
    async with factory.begin() as session:
        issue = await session.get(Issue, issue_id)
        issue.status = IssueStatus.OWNED
        issue.title = "Newer title"
        (await session.get(Series, issue.series_id)).issue_count = 22
        session.add_all(
            [
                SeriesExternalIdentity(
                    series_id=issue.series_id,
                    identity_namespace="gcd",
                    external_id="222379",
                    verification_state="verified",
                    evidence_kind="provider_result",
                ),
                IssueExternalIdentity(
                    issue_id=issue_id,
                    identity_namespace="gcd",
                    external_id="2744094",
                    verification_state="verified",
                    evidence_kind="provider_result",
                ),
            ]
        )
    return download_id, path, plan


async def test_finish_recovers_original_download_only(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    download_id, path, plan = await interrupted_download(factory, tmp_path)
    before = path.read_bytes(), path.stat()
    from pullbox.services.download_publication_recovery import finish_download_publication

    async with factory() as session:
        await finish_download_publication(session, download_id)
        await session.rollback()
    async with factory.begin() as session:
        assert (await session.get(DownloadHistory, download_id)).state == DownloadState.FAILED
        assert (
            await session.scalar(select(ArchiveMetadataPublication))
        ).state == PublicationState.REVIEW
        await finish_download_publication(session, download_id)
    assert before == (path.read_bytes(), path.stat())
    async with factory() as session:
        download = await session.get(DownloadHistory, download_id)
        assert download.state == DownloadState.COMPLETED and download.imported_at
        assert download.error_message is None
        issue = await session.get(Issue, download.issue_id)
        assert issue.title == "Newer title"
        assert (await session.get(Series, issue.series_id)).issue_count == 22
        assert set(await session.scalars(select(IssueExternalIdentity.external_id))) == {
            "42",
            "2744094",
        }
        file = await session.get(LibraryFile, plan.target.binding.library_file_id)
        assert file.file_hash == plan.output_digest
        assert file.has_comicinfo and file.file_size == before[1].st_size
        assert file.file_modified_at == datetime.fromtimestamp(before[1].st_mtime, UTC)
        row = await session.scalar(select(ArchiveMetadataPublication))
        assert row.state == PublicationState.FINALIZED
        assert row.active_file_id is None and row.active_path_key is None
        await require_no_archive_publication(session, path.parent, include_descendants=True)


@pytest.mark.parametrize(
    "case",
    [
        "bytes",
        "link",
        "hardlink",
        "identity",
        "number",
        "path",
        "owner",
        "claimed",
        "direct",
        "reservation",
        "changed_during_commit",
    ],
)
async def test_unproven_copy_stays_reserved(identity_probe_db, tmp_path, case, monkeypatch):
    _, factory, _ = identity_probe_db
    download_id, path, plan = await interrupted_download(factory, tmp_path)
    from pullbox.services import download_publication_recovery as recovery

    async with factory.begin() as session:
        download = await session.get(DownloadHistory, download_id)
        if case == "bytes":
            stamp = path.stat().st_mtime_ns
            path.write_bytes(b"X" + path.read_bytes()[1:])
            os.utime(path, ns=(stamp, stamp))
        elif case == "link":
            path.symlink_to(path.rename(tmp_path / "linked.cbz"))
        elif case == "hardlink":
            os.link(path, tmp_path / "also.cbz")
        elif case == "identity":
            ref = await session.scalar(
                select(IssueExternalIdentity).where(IssueExternalIdentity.external_id == "42")
            )
            ref.external_id = "43"
        elif case == "number":
            (await session.get(Issue, download.issue_id)).issue_number_text = "50-Y"
        elif case == "path":
            download.final_path = str(tmp_path / "elsewhere.cbz")
        elif case == "owner":
            (await session.get(Issue, download.issue_id)).status = IssueStatus.WANTED
        elif case == "claimed":
            download.post_processing_claimed_at = datetime.now(UTC)
        elif case == "direct":
            download.download_client = DownloadClientType.DIRECT
        elif case == "reservation":
            (await session.scalar(select(ArchiveMetadataPublication))).active_path_key = "0" * 64
        elif case == "changed_during_commit":
            original = recovery.project_post_processing_operation_progress

            async def change(*args):
                await original(*args)
                shutil.copy2(path, tmp_path / "replacement").replace(path)

            monkeypatch.setattr(recovery, "project_post_processing_operation_progress", change)
    before = path.read_bytes()
    async with factory.begin() as session:
        with pytest.raises(ValueError):
            await recovery.finish_download_publication(session, download_id)
    assert path.read_bytes() == before
    async with factory() as session:
        assert (await session.get(DownloadHistory, download_id)).state == DownloadState.FAILED
        row = await session.scalar(select(ArchiveMetadataPublication))
        assert row.active_file_id and row.state == PublicationState.REVIEW
        assert (
            await session.get(LibraryFile, row.active_file_id)
        ).file_size == plan.target.binding.file_size
