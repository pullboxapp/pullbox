"""Completed job boundaries and same-series, explicitly declared coverage."""

from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, LibraryFile
from pullbox.models.client import DownloadClientConfig
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import IssueStatus
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
from pullbox.tasks import download_post_processing_sources as sources
from tests.integration.metadata_identity.test_download_paired_metadata import (
    completed_download,
    drain,
    paired_download_setting,
)

pytestmark = pytest.mark.usefixtures(paired_download_setting.__name__)


def comic(path, data=b"page"):
    with ZipFile(path, "w") as archive:
        archive.writestr("page.jpg", data)


async def job(factory, tmp_path, *, title="Canonical series #7-10 (1992)"):
    did, iid, source = await completed_download(factory, tmp_path)
    folder = source.parent / "release"
    folder.mkdir()
    for number in range(7, 11):
        comic(folder / f"Canonical series {number:03} (1992).cbz", str(number).encode())
    async with factory.begin() as session:
        issue = await session.get(Issue, iid)
        issue.issue_number = 8
        issue.issue_number_text = "8"
        for number in (7, 9, 10):
            sibling = Issue(
                series_id=issue.series_id,
                issue_number=number,
                status=IssueStatus.SKIPPED if number == 10 else IssueStatus.WANTED,
            )
            session.add(sibling)
            await session.flush()
            session.add(
                IssueExternalIdentity(
                    issue_id=sibling.id,
                    identity_namespace=IdentityNamespace.METRON,
                    external_id=str(100 + number),
                    verification_state=IdentityVerificationState.VERIFIED,
                    evidence_kind="provider_result",
                )
            )
        download = await session.get(DownloadHistory, did)
        download.download_client = DownloadClientType.SABNZBD
        download.downloaded_path = str(folder)
        download.title = title
    return did, folder


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("Canonical series #7-10 (1992)", {7, 8, 9}),
        ("Canonical series 007-010 (1992)", {7, 8, 9}),
        ("Canonical series 008 (1992)", {8}),
        ("Different series #7-10 (1992)", {8}),
        ("Canonical series #8-9 (1992)", {8, 9}),
    ],
)
async def test_import_only_explicit_wanted_members(identity_probe_db, tmp_path, title, expected):
    _, factory, _ = identity_probe_db
    did, folder = await job(factory, tmp_path, title=title)
    originals = {path: path.read_bytes() for path in folder.iterdir()}
    await drain(factory)
    await drain(factory)
    async with factory() as session:
        dl = await session.get(DownloadHistory, did)
        assert dl.imported_at and dl.state == DownloadState.COMPLETED, dl.error_message
        files = dict(
            (
                await session.execute(
                    select(Issue.issue_number, LibraryFile.file_path).join(
                        LibraryFile, LibraryFile.issue_id == Issue.id
                    )
                )
            ).all()
        )
        assert set(files) == expected
        assert files[8] == dl.final_path
        for number, path in files.items():
            with ZipFile(path) as archive:
                assert archive.read("page.jpg") == str(int(number)).encode()
                assert {"ComicInfo.xml", "MetronInfo.xml"} <= set(archive.namelist())
    assert all(path.read_bytes() == data for path, data in originals.items())


@pytest.mark.parametrize(
    "scenario", ["duplicate", "missing", "missing-dotted", "foreign", "symlink"]
)
async def test_never_guess_a_member(identity_probe_db, tmp_path, scenario, monkeypatch):
    _, factory, _ = identity_probe_db
    did, folder = await job(factory, tmp_path)
    monkeypatch.setattr(sources, "_POST_PROCESSING_SOURCE_RETRY_DELAYS", (0.0, 0.0))
    target = folder / "Canonical series 008 (1992).cbz"
    if scenario == "duplicate":
        comic(folder / "Canonical series 008 (1992) (Digital).cbz")
    else:
        target.unlink()
        if scenario == "foreign":
            comic(folder / "Another title 008.cbz")
        if scenario == "symlink":
            target.symlink_to(folder / "Canonical series 007 (1992).cbz")
        if scenario.startswith("missing"):
            async with factory.begin() as session:
                dl = await session.get(DownloadHistory, did)
                dl.downloaded_path = str(
                    target if scenario == "missing" else folder / "missing.job"
                )
    await drain(factory)
    async with factory() as session:
        dl = await session.get(DownloadHistory, did)
        assert dl.imported_at is None and dl.state == DownloadState.FAILED
        assert await session.scalar(select(LibraryFile.id)) is None
        assert dl.error_message


async def test_mapping_and_cleanup_use_exact_client(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory.begin() as session:
        for name in ("wrong", "right"):
            client = DownloadClientConfig(
                name=name,
                client_type=DownloadClientType.NZBGET,
                enabled=True,
                url="http://test.invalid",
                download_dir=str(tmp_path / name),
                remote_path="/data",
            )
            session.add(client)
            await session.flush()
        dl = DownloadHistory(
            download_client=DownloadClientType.NZBGET,
            download_client_config_id=client.id,
            downloaded_path="/data/example.cbz",
        )
        assert await sources._resolve_local_path(session, dl) == str(tmp_path / "right/example.cbz")
        assert await sources._resolve_local_download_root(session, dl) == tmp_path / "right"
        dl.download_client_config_id = None
        with pytest.raises(ValueError, match="client"):
            await sources._resolve_local_path(session, dl)
        dl.download_client_config_id = client.id + 99
        with pytest.raises(ValueError, match="client"):
            await sources._resolve_local_path(session, dl)


async def test_recover_without_resubmitting(identity_probe_db, tmp_path, monkeypatch):
    from pullbox.services.intervention_service import InterventionService
    from pullbox.ui.intervention_filter_helpers import (
        build_intervention_item_meta,
        intervention_lane_clause,
    )

    _, factory, _ = identity_probe_db
    did, folder = await job(factory, tmp_path, title="Canonical series 008 (1992)")
    monkeypatch.setattr(sources, "_POST_PROCESSING_SOURCE_RETRY_DELAYS", (0.0,))
    duplicate = folder / "Canonical series #008.cbz"
    comic(duplicate)
    await drain(factory)
    async with factory.begin() as session:
        review = await session.scalar(
            select(PendingMatch).where(intervention_lane_clause("recovery"))
        )
        assert review and review.status == PendingMatchStatus.PENDING
        meta = build_intervention_item_meta(review)
        assert meta["lane"] == "recovery" and "matching files" in meta["recovery_summary"]
        with pytest.raises(ValueError, match="post-processing"):
            await InterventionService().approve_match(session, review.id)
        dl = await session.get(DownloadHistory, did)
        dl.state = DownloadState.COMPLETED
    duplicate.unlink()
    await drain(factory)
    async with factory() as session:
        assert (await session.get(PendingMatch, review.id)).status != PendingMatchStatus.PENDING
        assert (await session.get(DownloadHistory, did)).imported_at
        assert list(await session.scalars(select(DownloadHistory.id))) == [did]


async def test_owned_and_active_siblings_are_not_claimed(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    did, folder = await job(factory, tmp_path)
    async with factory.begin() as session:
        owned = await session.scalar(select(Issue).where(Issue.issue_number == 7))
        owned.status = IssueStatus.OWNED
        active = await session.scalar(select(Issue).where(Issue.issue_number == 9))
        session.add(
            DownloadHistory(
                issue_id=active.id,
                state=DownloadState.SENT,
                title="Other job",
                download_client=DownloadClientType.QBITTORRENT,
                download_url="test://other",
            )
        )
    await drain(factory)
    async with factory() as session:
        dl = await session.get(DownloadHistory, did)
        assert dl.imported_at, dl.error_message
        assert list(await session.scalars(select(LibraryFile.issue_id))) == [dl.issue_id]
    assert len(list(folder.iterdir())) == 4


async def test_renamed_member_only_after_wait_in_dedicated_folder(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    did, folder = await job(factory, tmp_path, title="Canonical series 008 (1992)")
    folder = folder.rename(folder.parent / "Canonical series 008 (1992)")
    monkeypatch.setattr(sources, "_POST_PROCESSING_SOURCE_RETRY_DELAYS", (0.0, 0.0))
    async with factory.begin() as session:
        client = DownloadClientConfig(
            name="sab",
            client_type=DownloadClientType.SABNZBD,
            enabled=True,
            url="http://test.invalid",
            download_dir=str(folder.parent),
            remote_path="/data",
        )
        session.add(client)
        await session.flush()
        dl = await session.get(DownloadHistory, did)
        dl.download_client_config_id = client.id
        dl.downloaded_path = f"/data/{folder.name}/renamed.cbz"
    await drain(factory)
    async with factory() as session:
        dl = await session.get(DownloadHistory, did)
        assert dl.imported_at, dl.error_message
        with ZipFile(dl.final_path) as archive:
            assert archive.read("page.jpg") == b"8"


async def test_pack_metadata_conflict_preserves_all_inputs(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    did, folder = await job(factory, tmp_path)
    with ZipFile(folder / "Canonical series 009 (1992).cbz", "a") as archive:
        archive.writestr("ComicInfo.xml", "<ComicInfo><Number>444</Number></ComicInfo>")
    before = {path: path.read_bytes() for path in folder.iterdir()}
    await drain(factory)
    async with factory() as session:
        assert not (await session.get(DownloadHistory, did)).imported_at
        assert not await session.scalar(select(LibraryFile.id))
    assert all(path.read_bytes() == value for path, value in before.items())
    assert not list((tmp_path / "comics").rglob("*.cbz"))


@pytest.mark.parametrize("paired", [True, False])
async def test_pack_rollback_on_second_registration(
    identity_probe_db, tmp_path, monkeypatch, paired
):
    from pullbox.config import get_settings
    from pullbox.tasks import download_pack

    _, factory, _ = identity_probe_db
    did, folder = await job(factory, tmp_path)
    monkeypatch.setenv("PULLBOX_METADATA_PAIRED_DOWNLOAD_WRITER_ENABLED", str(paired))
    get_settings.cache_clear()
    original = download_pack.execute_manual_issue_import
    imported = []

    async def fail_second(*args, **kwargs):
        if imported:
            raise RuntimeError("fixture second registration failed")
        result = await original(*args, **kwargs)
        imported.append(result.library_file.file_path)
        return result

    monkeypatch.setattr(download_pack, "execute_manual_issue_import", fail_second)
    await drain(factory)
    async with factory() as session:
        dl = await session.get(DownloadHistory, did)
        assert dl.error_message == "fixture second registration failed"
        assert len(imported) == 1 and dl.imported_at is None
        assert not await session.scalar(select(LibraryFile.id))
    assert len(list(folder.iterdir())) == 4
    assert not list((tmp_path / "comics").rglob("*.cbz"))


async def test_late_exact_file_wins_over_neighbor(identity_probe_db, tmp_path, monkeypatch):
    from pathlib import Path

    from pullbox.tasks.download_discovery import probe_job

    _, factory, _ = identity_probe_db
    did, folder = await job(factory, tmp_path)
    target = folder / "Canonical series 008 (1992).cbz"
    original = Path.exists
    visibility = iter([False, True])

    def delayed(path):
        return next(visibility) if path == target else original(path)

    monkeypatch.setattr(Path, "exists", delayed)
    monkeypatch.setattr(sources, "_POST_PROCESSING_SOURCE_RETRY_DELAYS", (0.0, 0.0))
    async with factory() as session:
        dl = await session.get(DownloadHistory, did)
        probe = await probe_job(session, dl, target, {".cbz"})
        assert probe.attempts == 2 and probe.comic_file == target
        assert not probe.members
