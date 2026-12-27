"""Historical files with no known digest cannot gain a baseline from a routine scan."""

import hashlib
import os
from datetime import UTC, datetime

import pytest

from pullbox.core.library_file_ownership import build_file_identity_signature
from pullbox.models.airdcpp import AirDcppAcquisition
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.services import checksum_reconciliation as checks
from tests.integration.metadata_identity.test_rescan_identity import _catalog, _owned
from tests.integration.metadata_identity.test_utility_checksum_continuity import _book


async def _old_file(session, tmp_path, *, transfer=False):
    root, series, issue, folder = await _catalog(session, tmp_path)
    series.library_root_id = root.id
    path = folder / "Harbor Lights 003 (2024).cbz"
    _book(path, ["black", "white"])
    # Keep the filesystem nanoseconds: rounding a whole Unix timestamp through
    # float before dividing can shift the stored datetime by one microsecond.
    mtime = 1_790_893_859_625_474_672
    os.utime(path, ns=(mtime, mtime))
    file = _owned(root, issue, path)
    file.file_hash = None
    file.source_signature = build_file_identity_signature(path)
    file.page_count = 2
    file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    file.naming_snapshot = {
        "issue": {"id": issue.id},
        "series": {"id": series.id},
        "target_file_name": path.name,
    }
    session.add(file)
    if transfer:
        download = DownloadHistory(
            issue_id=issue.id,
            title=path.name,
            final_path=str(path),
            download_client=DownloadClientType.AIRDCPP,
            download_url="dc:test",
            state=DownloadState.FAILED,
            file_size=file.file_size,
        )
        session.add(download)
        await session.flush()
        session.add(
            AirDcppAcquisition(
                download_history_id=download.id,
                request_key="transfer",
                client_identity="client",
                tth="A" * 39,
                size_bytes=file.file_size,
                original_name=path.name,
                client_state="completed",
            )
        )
    await session.flush()
    return file, path


async def test_manual_review_requires_separate_confirmation(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        file, path = await _old_file(session, tmp_path)
        before = path.read_bytes()
        assert not await checks.preview(session)
        (row,) = await checks.preview(session, manual=True)
        assert file.file_hash is None
        token = row.confirmation(7)
        with pytest.raises(ValueError):
            await checks.apply(session, 7, [token])
        assert await checks.apply(session, 7, [token], manual=True) == 1
        assert file.file_hash == hashlib.sha256(before).hexdigest()
        assert path.read_bytes() == before
        assert not await checks.preview(session, manual=True)


@pytest.mark.parametrize(
    "change", ["pages", "issue", "mtime", "checksum", "prior_proof", "hardlink"]
)
async def test_manual_review_cannot_overwrite_evidence(identity_probe_db, tmp_path, change):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        file, path = await _old_file(session, tmp_path)
        (row,) = await checks.preview(session, manual=True)
        if change == "pages":
            file.page_count += 1
        elif change == "issue":
            file.naming_snapshot = {**file.naming_snapshot, "issue": {"id": 0}}
        elif change == "mtime":
            os.utime(path)
        elif change == "checksum":
            file.file_hash = "b" * 64
        elif change == "hardlink":
            os.link(path, tmp_path / "shared.cbz")
        else:
            file.source_signature = {**file.source_signature, "content_digest": "b" * 64}
        await session.flush()
        with pytest.raises(ValueError):
            await checks.apply(session, 7, [row.confirmation(7)], manual=True)
        assert not await checks.preview(session, manual=True)


async def test_transfer_requires_both_digests_and_recheck(identity_probe_db, tmp_path, monkeypatch):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        file, path = await _old_file(session, tmp_path, transfer=True)
        sha = hashlib.sha256(path.read_bytes()).hexdigest()
        assert not await checks.preview(session, manual=True)

        def hashes(tth, digest):
            monkeypatch.setattr(
                "pullbox.services.checksum_baselines.transfer_hashes", lambda _: (tth, digest)
            )

        hashes("A" * 39, sha)
        (row,) = await checks.preview(session)
        token = row.confirmation(7)
        for tth, digest in [("B" * 39, sha), ("A" * 39, "b" * 64)]:
            hashes(tth, digest)
            assert not await checks.preview(session)
            assert not await checks.preview(session, manual=True)
            with pytest.raises(ValueError):
                await checks.apply(session, 7, [token])
        hashes("A" * 39, sha)
        assert await checks.apply(session, 7, [token]) == 1
        assert file.file_hash == sha
