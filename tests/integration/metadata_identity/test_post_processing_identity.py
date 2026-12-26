"""Admission of the actual downloaded comic before registration or XML changes."""

from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.config import get_settings
from pullbox.models import Issue, LibraryFile
from pullbox.models.direct_acquisition import DirectAcquisitionState
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.issue import IssueStatus, IssueType
from pullbox.models.pending_match import PendingMatch
from tests.integration.metadata_identity.test_direct_paired_metadata import (
    direct_artifact,
    execute,
)
from tests.integration.metadata_identity.test_direct_paired_metadata import (
    no_global_sync as no_global_sync,
)
from tests.integration.metadata_identity.test_download_paired_metadata import (
    completed_download,
    drain,
    paired_download_setting,
)

pytestmark = pytest.mark.usefixtures(paired_download_setting.__name__)


def write_comic(source, *, ci="", mi=""):
    with ZipFile(source, "w") as archive:
        archive.writestr("page.jpg", b"original")
        if ci:
            archive.writestr("ComicInfo.xml", f"<ComicInfo>{ci}</ComicInfo>")
        if mi:
            archive.writestr("MetronInfo.xml", f"<MetronInfo>{mi}</MetronInfo>")


@pytest.mark.parametrize(
    "name,ci,mi,reason",
    [
        ("Canonical series 051.cbz", "", "", "number"),
        ("Other series 050-X.cbz", "", "", "series"),
        ("Canonical series Annual 050-X.cbz", "", "", "designation"),
        ("Canonical series 050-X.cbz", "<Number>51</Number>", "", "number"),
        ("Canonical series 050-X.cbz", "<Series>Other</Series>", "", "series"),
        (
            "Canonical series 050-X.cbz",
            "<Number>50-X</Number>",
            "<Series><Name>Canonical series</Name></Series><Number>51</Number>",
            "number",
        ),
        (
            "Canonical series 050-X.cbz",
            "",
            '<IDS><ID source="Metron" primary="true">999</ID></IDS>',
            "Metron",
        ),
        ("unknown.cbz", "", "", "verify"),
    ],
)
async def test_wrong_or_unproven_file_never_registered(
    identity_probe_db, tmp_path, name, ci, mi, reason
):
    _, factory, _ = identity_probe_db
    did, iid, source = await completed_download(factory, tmp_path, method="move")
    source = source.rename(source.with_name(name))
    write_comic(source, ci=ci, mi=mi)
    before = source.read_bytes()
    async with factory.begin() as session:
        dl = await session.get(DownloadHistory, did)
        dl.downloaded_path = str(source)
        dl.download_client = DownloadClientType.SABNZBD
    await drain(factory)
    async with factory() as session:
        dl = await session.get(DownloadHistory, did)
        assert dl.state == DownloadState.FAILED and not dl.imported_at
        assert not dl.final_path and await session.scalar(select(LibraryFile)) is None
        assert (await session.get(Issue, iid)).status != IssueStatus.OWNED
        assert reason.casefold() in dl.error_message.casefold()
        review = await session.scalar(select(PendingMatch))
        assert review.match_details["failure_class"] == "file_identity"
    assert source.read_bytes() == before
    assert not list((tmp_path / "comics").rglob("*.cbz"))


async def test_nested_xml_cannot_override_verified_root(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    did, _, source = await completed_download(factory, tmp_path, torrent=True)
    nested = b"<ComicInfo><Number>51</Number></ComicInfo>"
    with ZipFile(source, "a") as archive:
        archive.writestr("extras/ComicInfo.xml", nested)
    await drain(factory)
    async with factory() as session:
        dl = await session.get(DownloadHistory, did)
        assert dl.imported_at, dl.error_message
        with ZipFile(dl.final_path) as archive:
            assert archive.read("extras/ComicInfo.xml") == nested


@pytest.mark.parametrize("paired", [True, False])
async def test_wrong_binding_never_registered(identity_probe_db, tmp_path, paired, monkeypatch):
    _, factory, _ = identity_probe_db
    did, iid, source = await completed_download(factory, tmp_path)
    monkeypatch.setenv("PULLBOX_METADATA_PAIRED_DOWNLOAD_WRITER_ENABLED", str(paired))
    get_settings.cache_clear()
    write_comic(source, ci="<Series>Canonical series</Series><Format>Trade Paperback</Format>")
    async with factory.begin() as session:
        (await session.get(Issue, iid)).issue_type = IssueType.HC
    await drain(factory)
    async with factory() as session:
        dl = await session.get(DownloadHistory, did)
        assert await session.scalar(select(LibraryFile)) is None
        assert "binding" in dl.error_message.casefold()


@pytest.mark.parametrize("opaque", [True, False])
async def test_file_evidence_without_required_xml_or_original_name(
    identity_probe_db, tmp_path, opaque
):
    _, factory, _ = identity_probe_db
    did, _, source = await completed_download(factory, tmp_path)
    if opaque:
        source = source.rename(source.with_name("unknown.cbz"))
        async with factory.begin() as session:
            (await session.get(DownloadHistory, did)).downloaded_path = str(source)
    else:
        write_comic(source)
    await drain(factory)
    async with factory() as session:
        dl = await session.get(DownloadHistory, did)
        assert dl.imported_at and dl.final_path, dl.error_message


async def test_direct_identity_conflict_retained_before_registration(identity_probe_db, tmp_path):
    from pullbox.services.direct_artifact_quarantine import DirectArtifactValidationError
    from pullbox.services.intervention_service import InterventionService
    from pullbox.ui.intervention_filter_helpers import build_intervention_item_meta

    _, factory, _ = identity_probe_db
    attempt, artifact, iid, source = await direct_artifact(factory, tmp_path)
    write_comic(source, ci="<Series>Canonical series</Series><Number>51</Number>")
    before = source.read_bytes()
    result = await execute(factory, tmp_path, attempt, artifact)
    assert result.state == DirectAcquisitionState.INTERVENTION
    async with factory() as session:
        assert await session.scalar(select(LibraryFile)) is None
        assert (await session.get(Issue, iid)).status != IssueStatus.OWNED
        assert "number" in (await session.scalar(select(DownloadHistory))).error_message.lower()
        assert source.read_bytes() == before
        pending = await session.scalar(select(PendingMatch))
        meta = build_intervention_item_meta(pending)
        assert meta["identity_recovery"] and "number" in meta["recovery_summary"]
        service = InterventionService()
        with pytest.raises(ValueError, match="retained"):
            await service.retry_direct_recovery(session, pending.id)
        source.unlink()
        with pytest.raises(DirectArtifactValidationError, match="missing"):
            await service.approve_match(session, pending.id)


async def test_unverified_replacement_preserves_owned_file(identity_probe_db, tmp_path):
    from tests.integration.metadata_identity.test_archive_metadata_binding import seed

    _, factory, _ = identity_probe_db
    fid, iid, _, _, owned = await seed(factory, tmp_path)
    incoming = tmp_path / "Canonical series 052.cbz"
    write_comic(incoming)
    before = owned.read_bytes()
    async with factory.begin() as session:
        (await session.get(Issue, iid)).status = IssueStatus.OWNED
        session.add(
            DownloadHistory(
                issue_id=iid,
                title="Canonical series 050-X",
                downloaded_path=str(incoming),
                download_url="test://replacement",
                download_client=DownloadClientType.SABNZBD,
                state=DownloadState.COMPLETED,
                replace_existing_file=True,
            )
        )
    await drain(factory)
    async with factory() as session:
        assert "number" in (await session.scalar(select(DownloadHistory))).error_message.lower()
        assert (await session.get(LibraryFile, fid)).file_path == str(owned)
    assert owned.read_bytes() == before and incoming.is_file()


@pytest.mark.parametrize("wrong", [True, False])
async def test_direct_quarantine_checks_original_filename(identity_probe_db, tmp_path, wrong):
    from pullbox.models.direct_acquisition import DirectAcquisitionAttempt
    from pullbox.models.library import MatchConfidence

    _, factory, _ = identity_probe_db
    aid, artifact_id, _, source = await direct_artifact(factory, tmp_path)
    write_comic(source)
    async with factory.begin() as session:
        attempt = await session.get(DirectAcquisitionAttempt, aid)
        if wrong:
            attempt.plan_snapshot = {
                **attempt.plan_snapshot,
                "comic_basename": {"artifact_id": artifact_id, "name": "Canonical series 051.cbz"},
            }
    result = await execute(factory, tmp_path, aid, artifact_id)
    async with factory() as session:
        owned = await session.scalar(select(LibraryFile))
        if wrong:
            assert result.state == DirectAcquisitionState.INTERVENTION
            assert owned is None and source.is_file()
        else:
            assert result.state == DirectAcquisitionState.COMPLETED
            assert owned.match_confidence == MatchConfidence.MEDIUM


async def test_changed_file_rejected_before_transfer(identity_probe_db, tmp_path, monkeypatch):
    from pullbox.tasks import download_task

    _, factory, _ = identity_probe_db
    did, _, source = await completed_download(factory, tmp_path)
    transfer = download_task.transfer_and_register_library_file

    async def replace_before_transfer(**kwargs):
        write_comic(source, ci="<Number>51</Number>")
        return await transfer(**kwargs)

    monkeypatch.setattr(
        download_task, "transfer_and_register_library_file", replace_before_transfer
    )
    await drain(factory)
    async with factory() as session:
        assert not await session.scalar(select(LibraryFile))
        assert "changed" in (await session.get(DownloadHistory, did)).error_message


async def test_opaque_single_folder_member_uses_verified_xml(
    identity_probe_db, tmp_path, monkeypatch
):
    from pullbox.tasks import download_post_processing_sources as sources

    monkeypatch.setattr(sources, "_POST_PROCESSING_SOURCE_RETRY_DELAYS", (0.0,))
    _, factory, _ = identity_probe_db
    did, _, source = await completed_download(factory, tmp_path, torrent=True)
    source = source.rename(source.with_name("unknown.cbz"))
    async with factory.begin() as session:
        (await session.get(DownloadHistory, did)).downloaded_path = str(source.parent)
    await drain(factory)
    async with factory() as session:
        dl = await session.get(DownloadHistory, did)
        assert dl.imported_at, dl.error_message


@pytest.mark.parametrize("wrong", [False, True])
async def test_direct_pack_verifies_each_original_member_before_legacy_import(
    identity_probe_db, tmp_path, monkeypatch, wrong
):
    from pullbox.models.library import MatchConfidence
    from tests.integration.metadata_identity.test_direct_pack_writer_boundary import (
        seed_two_member_pack,
    )

    _, factory, _ = identity_probe_db
    aid, artifact, _, source = await seed_two_member_pack(factory, tmp_path)
    monkeypatch.setenv("PULLBOX_METADATA_PAIRED_DIRECT_WRITER_ENABLED", "false")
    get_settings.cache_clear()
    with ZipFile(source) as pack:
        first, second = (pack.read(name) for name in pack.namelist())
    with ZipFile(source, "w") as pack:
        pack.writestr("Canonical series #5.cbz", first)
        pack.writestr("Canonical series #6.cbz", first if wrong else second)
    result = await execute(factory, tmp_path, aid, artifact)
    async with factory() as session:
        files = list(await session.scalars(select(LibraryFile)))
        if wrong:
            assert result.state == DirectAcquisitionState.INTERVENTION
            assert not files and source.exists()
            assert not list((tmp_path / "comics").rglob("*.cbz"))
        else:
            assert result.state == DirectAcquisitionState.COMPLETED
            assert len(files) == 2 and all(
                f.match_confidence == MatchConfidence.HIGH for f in files
            )


async def test_early_unrelated_member_does_not_shortcut_visibility_wait(
    identity_probe_db, tmp_path, monkeypatch
):
    from pullbox.tasks import download_post_processing_sources as sources
    from pullbox.tasks.download_discovery import probe_job

    _, factory, _ = identity_probe_db
    did, _, source = await completed_download(factory, tmp_path, torrent=True)
    other = source.parent / "Canonical series 051.cbz"
    write_comic(other)
    scans = iter([[other], [other, source]])
    monkeypatch.setattr(sources, "comic_files", lambda *_: next(scans))
    monkeypatch.setattr(sources, "_POST_PROCESSING_SOURCE_RETRY_DELAYS", (0.0, 0.0))
    async with factory() as session:
        dl = await session.get(DownloadHistory, did)
        result = await probe_job(session, dl, source.parent, {".cbz"})
        assert result.comic_file == source and result.attempts == 2
