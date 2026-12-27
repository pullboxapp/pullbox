"""Qualify the full reference -> Clean Library -> paired XML -> rollback workflow."""

import asyncio
import hashlib
import shutil
from base64 import b64decode
from pathlib import Path
from zipfile import ZipFile

import pytest
from defusedxml import ElementTree
from sqlalchemy import select
from sqlalchemy.orm import undefer

from pullbox.core.metroninfo_schema import validate_metroninfo_xml
from pullbox.models import Issue, IssueCoverListing, LibraryFile, LibraryRoot, Series, SystemConfig
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportJob,
    ImportJobAction,
    ImportJobActionStatus,
    ImportJobStatus,
    ImportSourceType,
)
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.user import User
from pullbox.services import file_variants as covers
from pullbox.services.import_catalog_hydration import run_pending_catalog_hydration
from pullbox.services.import_comicinfo_enrichment import comicinfo_enrichment_tasks
from pullbox.services.import_library_adoption import (
    create_clean_library_import,
    prepare_clean_library_import,
    preview_clean_library_import,
)
from pullbox.services.variant_registry import synchronize
from pullbox.ui.import_results_context import load_import_results_context
from tests.integration.metadata_identity.test_clean_library_continuity import change_bytes
from tests.integration.metadata_identity.test_import_paired_pipeline import run_pipeline_import


async def _choose_cover(db, file):
    issue = await db.get(Issue, file.issue_id)
    attrs = dict(
        identity_namespace="gcd", verification_state="verified", evidence_kind="user_selection"
    )
    link = IssueExternalIdentity(issue_id=issue.id, external_id="2001", **attrs)
    db.add_all(
        [link, SeriesExternalIdentity(series_id=issue.series_id, external_id="2000", **attrs)]
    )
    await db.flush()
    db.add(
        IssueCoverListing(
            identity_id=link.id,
            source="gcd_local",
            listing_key="2002",
            external_id="2002",
            name="Cover B",
            category="other",
        )
    )
    await db.flush()
    await synchronize(db, [issue.id])
    view = await covers.review(db, issue.id, file.id)
    option = next(o for o in view.options if o.name != "Cover A")
    selected = await covers.choose(db, issue.id, file.id, view.revision, str(option.id))
    assert selected.status == "manual"
    return option.id


def _reference(file):
    fields = (
        "id",
        "issue_id",
        "library_root_id",
        "file_path",
        "file_format",
        "file_hash",
        "source_signature",
        "original_metadata",
        "page_count",
    )
    return {field: getattr(file, field) for field in fields}


def _location(series):
    return series.path, series.library_root_id, series.preferred_library_root_id


async def _files(db):
    files = (
        await db.scalars(
            select(LibraryFile)
            .options(undefer(LibraryFile.original_metadata))
            .order_by(LibraryFile.id)
        )
    ).all()
    assert len(files) == 2
    return files


async def _clean(factory, service, job_id, dest, size):
    async with factory.begin() as db:
        target = await db.scalar(select(LibraryRoot.id).where(LibraryRoot.path == str(dest)))
        preview = await preview_clean_library_import(db, job_id, target_root_id=target, actor_id=73)
        assert preview.eligible_file_count == 2 and preview.eligible_series_count == 1
        assert preview.total_bytes == size and preview.source_preserved
        build = await create_clean_library_import(
            db, job_id, target_root_id=target, actor_id=73, preview_token=preview.preview_token
        )
    async with factory() as db:
        await prepare_clean_library_import(db, build.job_id)
        await db.commit()
    async with factory() as db:
        await service.run_import(db, build.job_id)
        await db.commit()
    async with factory() as db:
        job = await db.get(ImportJob, build.job_id)
        items = (
            await db.scalars(select(ImportedFile).where(ImportedFile.import_job_id == build.job_id))
        ).all()
        assert job.status == ImportJobStatus.COMPLETED, job.error_message
        assert len(items) == 2 and all(f.status == ImportedFileStatus.IMPORTED for f in items), [
            (f.status, f.error_message) for f in items
        ]
    await service.recover_pending_comicinfo_enrichment(factory)
    if comicinfo_enrichment_tasks:
        await asyncio.gather(*tuple(comicinfo_enrichment_tasks))
    return build.job_id


def _check_archive(path, file):
    assert file.file_hash == hashlib.sha256(path.read_bytes()).hexdigest()
    assert file.page_count == 2
    original = ElementTree.fromstring(b64decode(file.original_metadata["ComicInfo.xml"]))
    with ZipFile(path) as comic:
        assert comic.testzip() is None
        assert [comic.read(n) for n in ("001.jpg", "002.jpg")] == [
            b"first page",
            b"second page",
        ]
        ci = ElementTree.fromstring(comic.read("ComicInfo.xml"))
        mi_bytes = comic.read("MetronInfo.xml")
        validate_metroninfo_xml(mi_bytes)
        mi = ElementTree.fromstring(mi_bytes)
        assert ci.findtext("Number") == mi.findtext("Number") == original.findtext("Number")
        assert ci.findtext("Title") == mi.findtext("Stories/Story") == original.findtext("Title")
        assert ci.findtext("Summary") == mi.findtext("Summary") == "The missing provider summary"
        assert ci.findtext("PageCount") == mi.findtext("PageCount") == "2"


async def _check_recovery(db, job, destination):
    assert job.status is ImportJobStatus.FAILED
    failed = (
        await db.scalars(
            select(ImportJobAction).where(
                ImportJobAction.import_job_id == job.id,
                ImportJobAction.status == ImportJobActionStatus.ROLLBACK_FAILED,
            )
        )
    ).all()
    assert job.progress_snapshot["rollback_manual_recovery_count"] == 1
    assert job.progress_snapshot["rollback_manual_recovery_action_count"] == len(failed) == 2
    assert job.progress_snapshot["rollback_action_count"] == 4
    assert job.progress_snapshot["rollback_actions_rolled_back"] == 2
    assert "1 file requires manual recovery" in job.error_message
    assert job.progress_snapshot["message"] == job.error_message
    context = await load_import_results_context(db, job)
    assert context["rollback_incomplete"] and not context["can_rollback"]
    assert context["rollback_manual_recovery_count"] == 1
    assert context["rollback_recovery_files"] == [str(destination)]
    assert {a.action_type for a in failed} == {
        "library_file_placement_started",
        "library_file_registered",
    }
    assert {a.payload["destination_path"] for a in failed} == {str(destination)}


@pytest.mark.usefixtures("paired_import_writer_setting")
@pytest.mark.parametrize("source_type", [ImportSourceType.MYLAR3, ImportSourceType.FILESYSTEM])
@pytest.mark.parametrize(
    "fmt",
    [
        "cbz",
        pytest.param(
            "cbr",
            marks=pytest.mark.skipif(
                not shutil.which("unrar"), reason="Native UnRAR required in Docker"
            ),
        ),
    ],
)
@pytest.mark.parametrize(
    "case", ["rollback", "plain-copy", "changed-source", "changed-destination"]
)
async def test_clean_library_round_trip(
    identity_probe_db, tmp_path, monkeypatch, source_type, fmt, case
):
    _, factory, _ = identity_probe_db
    job_id, originals, dest, service, _, _ = await run_pipeline_import(
        factory, tmp_path, monkeypatch, source_type=source_type, in_place=True, source_format=fmt
    )
    assert await run_pending_catalog_hydration(factory, series_service=service._series_service) == 1
    async with factory.begin() as db:
        db.add(User(id=73, username="organizer", password_hash="unused"))
        if case == "plain-copy":
            for key in (
                "convert_to_preferred_format_on_import",
                "update_embedded_comicinfo_from_match_on_import",
            ):
                (await db.get(SystemConfig, key)).value = "false"
        before = await _files(db)
        assert all(f.storage_mode is LibraryFileStorageMode.REFERENCED for f in before)
        assert all(f.file_format.value == fmt for f in before)
        refs = {f.id: _reference(f) for f in before}
        # Both fixture formats store the original XML without compression.
        for file in before:
            document = b64decode(file.original_metadata["ComicInfo.xml"], validate=True)
            assert document in originals[Path(file.file_path)]
            assert b"My local title" in document
        original_folder = _location(await db.scalar(select(Series)))
        selected = await _choose_cover(db, before[0])
    sidecars = [next((tmp_path / "source").rglob("series.json"))]
    if source_type is ImportSourceType.MYLAR3:
        sidecars.append(tmp_path / "mylar.db")
    source_data = {p: p.read_bytes() for p in sidecars}
    assert all(p.read_bytes() == data for p, data in originals.items())
    clean_id = await _clean(factory, service, job_id, dest, sum(map(len, originals.values())))
    async with factory() as db:
        files = await _files(db)
        destinations = {f.id: Path(f.file_path) for f in files}
        first, second = files
        managed = {file.id: _reference(file) for file in files}
        assert Path((await db.scalar(select(Series))).path) == destinations[first.id].parent
        for file, original in zip(files, before, strict=True):
            assert file.id == original.id and file.issue_id == original.issue_id
            assert file.storage_mode is LibraryFileStorageMode.MANAGED
            assert file.original_metadata == refs[file.id]["original_metadata"]
            assert (await db.get(Issue, file.issue_id)).status is IssueStatus.OWNED
            archive = destinations[file.id]
            assert archive.is_relative_to(dest)
            if case == "plain-copy":
                data = originals[Path(original.file_path)]
                assert archive.suffix == f".{fmt}" and archive.read_bytes() == data
                assert file.file_hash == hashlib.sha256(data).hexdigest()
                assert file.page_count == 2
            else:
                assert archive.suffix == ".cbz"
                _check_archive(archive, file)
        assert (await covers.review(db, first.issue_id, first.id)).variant_id == selected
    assert all(p.read_bytes() == data for p, data in originals.items())
    assert all(p.read_bytes() == data for p, data in source_data.items())
    assert await service.recover_pending_comicinfo_enrichment(factory) == 0
    # Exercise both positions in the rollback journal, keeping size and mtime intact.
    preserve = None
    if case == "changed-source":
        preserve = first.id
        change_bytes(Path(before[0].file_path))
    elif case == "changed-destination":
        preserve = second.id
        change_bytes(destinations[second.id])
    expected_sources = {p: p.read_bytes() for p in originals}
    expected_copy = destinations[preserve].read_bytes() if preserve is not None else None
    async with factory() as db:
        assert await service.rollback_import(db, clean_id)
        await db.commit()
    async with factory() as db:
        job = await db.get(ImportJob, clean_id)
        after = await _files(db)
        for file in after:
            if file.id == preserve:
                assert file.storage_mode is LibraryFileStorageMode.MANAGED
                assert _reference(file) == managed[file.id]
                assert destinations[file.id].read_bytes() == expected_copy
            else:
                assert file.storage_mode is LibraryFileStorageMode.REFERENCED
                assert _reference(file) == refs[file.id]
                assert not destinations[file.id].exists()
        assert all(p.read_bytes() == data for p, data in expected_sources.items())
        assert all(p.read_bytes() == data for p, data in source_data.items())
        assert all(i.status is IssueStatus.OWNED for i in await db.scalars(select(Issue)))
        links = await db.execute(
            select(ImportedFile.library_file_id, ImportedFile.matched_issue_id).where(
                ImportedFile.import_job_id == job_id
            )
        )
        assert set(links) == {(f.id, f.issue_id) for f in before}
        if preserve is not None:
            await _check_recovery(db, job, destinations[preserve])
        else:
            assert job.status is ImportJobStatus.ROLLED_BACK, job.error_message
            assert _location(await db.scalar(select(Series))) == original_folder
            assert not any(p.suffix in {".cbz", ".cbr"} for p in dest.rglob("*"))
        assert (await covers.review(db, first.issue_id, first.id)).variant_id == selected
