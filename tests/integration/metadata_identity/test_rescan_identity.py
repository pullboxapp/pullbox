"""Folder discovery verifies local evidence, never mutating the source or provider links."""

import hashlib
import os
import time
from datetime import UTC, date, datetime
from zipfile import ZipFile

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models.issue import IssueStatus, IssueType
from pullbox.models.issue_edition import IssueEdition, IssueEditionIdentifier
from pullbox.models.library import FileFormat, LibraryFile, LibraryFileStorageMode
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.publisher import Imprint, Publisher
from pullbox.services.series_rescan_registration import apply_rescan_match
from pullbox.utilities.executors.series_rescan import SeriesRescanExecutor
from tests.integration.test_metron_folder_import import _setup


async def _catalog(session, tmp_path, namespace=IdentityNamespace.METRON):
    root, series, issue = await _setup(session, tmp_path, namespace=namespace)
    folder = tmp_path / "library" / "Harbor Lights"
    folder.mkdir()
    series.path = str(folder)
    issue.release_date = date(2026, 1, 1)
    return root, series, issue, folder


def _comic(folder, name, *, ci="", mi=""):
    path = folder / name
    with ZipFile(path, "w") as cbz:
        cbz.writestr("1.jpg", b"cover")
        cbz.writestr("2.jpg", b"interior")
        if ci:
            cbz.writestr("ComicInfo.xml", f"<ComicInfo>{ci}</ComicInfo>")
        if mi:
            cbz.writestr("MetronInfo.xml", f"<MetronInfo>{mi}</MetronInfo>")
    os.utime(path, (time.time() - 120,) * 2)
    return path


def _owned(root, issue, path):
    issue.status = IssueStatus.OWNED
    return LibraryFile(
        issue_id=issue.id,
        library_root_id=root.id,
        file_path=str(path),
        file_name=path.name,
        file_size=path.stat().st_size,
        file_format=FileFormat.CBZ,
        storage_mode=LibraryFileStorageMode.MANAGED,
        file_modified_at=datetime.now(UTC),
        naming_snapshot={"target_file_name": path.name},
        file_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
        source_signature={"content_digest": "1" * 64},
    )


async def _plan(session, series):
    await session.flush()
    executor = SeriesRescanExecutor()
    config = {"series_id": series.id}
    context = await executor.build_job_context(session, config)
    (item,) = await executor.generate_items(config, context)
    return item


@pytest.mark.parametrize("namespace", list(IdentityNamespace))
async def test_provider_id_without_filename_number(identity_probe_db, tmp_path, namespace):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, series, issue, folder = await _catalog(session, tmp_path, namespace)
        _comic(folder, "unknown.cbz", mi=f'<IDS><ID source="{namespace.value}">101</ID></IDS>')
        item = await _plan(session, series)
        assert item["outcome"] == "register" and item["issue_id"] == issue.id, item
        link = await session.scalar(select(IssueExternalIdentity))
        link.external_id = "102"
        await session.flush()
        assert (await apply_rescan_match(session, series.id, item))[0] == "review"
        assert issue.status != IssueStatus.OWNED


async def test_only_verified_current_digest_proves_existing_file(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _catalog(session, tmp_path)
        path = _comic(folder, "Old title (2024) 003.cbz", ci="<Series>Old title</Series>")
        record = _owned(root, issue, path)
        session.add(record)
        item = await _plan(session, series)
        assert item["outcome"] == "register" and item["registered_id"] == record.id, item
        before = path.read_bytes(), path.stat().st_mtime_ns
        assert (await apply_rescan_match(session, series.id, item))[0] == "unchanged"
        assert before == (path.read_bytes(), path.stat().st_mtime_ns)
        record.file_hash = "0" * 64
        await session.flush()
        assert (await apply_rescan_match(session, series.id, item))[0] == "review"
        changed = await _plan(session, series)
        assert changed["outcome"] == "review" and "checksum" in changed["reason"].lower()
        assert issue.status == IssueStatus.OWNED and record.file_hash == "0" * 64


@pytest.mark.parametrize(
    "ci,mi,reason",
    [
        ("", '<IDS><ID source="Metron">102</ID></IDS>', "Metron"),
        ("", '<IDS><ID source="Metron" primary="true">101</ID></IDS><Series id="22"/>', "series"),
        ("<Format>Trade Paperback</Format>", "", "binding"),
        ("<Number>4</Number>", "", "number"),
        ("<Format>Annual</Format>", "", "designation"),
        ("<GTIN>9780140328721</GTIN>", "", "ISBN"),
        ("", "<GTIN><UPC>01234567890500211</UPC></GTIN>", "UPC"),
    ],
)
async def test_checksum_never_overrules_identity_conflicts(
    identity_probe_db, tmp_path, ci, mi, reason
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _catalog(session, tmp_path)
        if "Paperback" in ci:
            issue.issue_type = IssueType.HC
        if reason in {"UPC", "ISBN"}:
            edition = IssueEdition(issue_id=issue.id, edition_key="library")
            session.add(edition)
            await session.flush()
            code = "9780306406157" if reason == "ISBN" else "01234567890500111"
            session.add(
                IssueEditionIdentifier(
                    issue_edition_id=edition.id,
                    scheme=reason.lower(),
                    literal=code,
                    normalized=code,
                )
            )
        path = _comic(folder, "Harbor Lights 003 (2024).cbz", ci=ci, mi=mi)
        session.add(_owned(root, issue, path))
        item = await _plan(session, series)
        assert item["outcome"] == "review" and reason.lower() in item["reason"].lower(), item


@pytest.mark.parametrize(
    "year,expected", [(2024, "register"), (2026, "register"), (2014, "review")]
)
async def test_series_or_issue_year_not_an_unrelated_run(
    identity_probe_db, tmp_path, year, expected
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, series, _, folder = await _catalog(session, tmp_path)
        _comic(folder, f"Harbor Lights 003 ({year}).cbz")
        item = await _plan(session, series)
        assert item["outcome"] == expected, item


async def test_imprint_is_only_equivalent_under_its_saved_parent(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, series, _, folder = await _catalog(session, tmp_path)
        publisher = Publisher(name="IDW Publishing")
        session.add(publisher)
        await session.flush()
        series.publisher_id = publisher.id
        imprint = Imprint(publisher_id=publisher.id, name="Top Shelf Productions")
        session.add(imprint)
        await session.flush()
        _comic(folder, "Harbor Lights 003 (2024).cbz", ci="<Publisher>Top Shelf</Publisher>")
        assert (await _plan(session, series))["outcome"] == "review"
        series.imprint_id = imprint.id
        assert (await _plan(session, series))["outcome"] == "register"


async def test_unverified_locg_release_cannot_identify_an_issue(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, series, _, folder = await _catalog(session, tmp_path, IdentityNamespace.LOCG)
        _comic(folder, "unknown.cbz", mi='<IDS><ID source="LOCG">102</ID></IDS>')
        assert (await _plan(session, series))["outcome"] == "review"


async def test_verified_owner_outside_the_scanned_series_stops_registration(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, series, issue, folder = await _catalog(session, tmp_path)
        _comic(
            folder,
            "Harbor Lights 003 (2024).cbz",
            mi='<IDS><ID source="Metron">101</ID><ID source="GCD">202</ID></IDS>',
        )
        item = await _plan(session, series)
        assert item["outcome"] == "register"
        other = tmp_path / "elsewhere"
        other.mkdir()
        await _setup(
            session,
            other,
            namespace=IdentityNamespace.GCD,
            issue_external_id="202",
            default_destination=False,
        )
        outcome, reason = await apply_rescan_match(session, series.id, item)
        assert outcome == "review" and "GCD" in reason
        assert issue.status != IssueStatus.OWNED
        assert await session.scalar(select(LibraryFile)) is None


async def test_matching_checksum_does_not_skip_archive_checks(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _catalog(session, tmp_path)
        path = _comic(folder, "Harbor Lights 003 (2024).cbz")
        session.add(_owned(root, issue, path))
        await session.flush()
        executor = SeriesRescanExecutor()
        config = {"series_id": series.id}
        context = await executor.build_job_context(session, config)
        context["max_archive_size"] = 1
        (item,) = await executor.generate_items(config, context)
        assert item["outcome"] == "review" and "size" in item["reason"].lower()


@pytest.mark.parametrize(
    "namespace,tag",
    [
        (IdentityNamespace.COMICVINE, "cv"),
        (IdentityNamespace.METRON, "met"),
        (IdentityNamespace.GCD, "gcd"),
        (IdentityNamespace.LOCG, "locg"),
    ],
)
async def test_name_tags_never_grant_managed_ownership_and_are_rechecked(
    identity_probe_db, tmp_path, namespace, tag
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, series, issue, folder = await _catalog(session, tmp_path, namespace)
        _comic(folder, f"Harbor Lights 003 (2024) [{tag}-21] [{tag}-101].cbz")
        item = await _plan(session, series)
        assert item["outcome"] == "register" and item["issue_id"] == issue.id
        assert not item.get("managed_folder") and not item.get("verified_issue")
        link = await session.scalar(select(IssueExternalIdentity))
        await session.delete(link)
        await session.flush()
        assert (await apply_rescan_match(session, series.id, item))[0] == "review"
        assert await session.scalar(select(LibraryFile)) is None
