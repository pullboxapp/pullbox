"""Exercise Clean Library with a real archive, managed placement and rollback."""

import hashlib
import os
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.core.library_file_ownership import (
    build_file_identity_signature,
    build_managed_placement_signature,
)
from pullbox.models import Issue, IssueVariant, LibraryFile, LibraryFileVariant, Series
from pullbox.models.import_job import ImportedFile, ImportJobAction, ImportJobActionStatus
from pullbox.models.issue import IssueStatus
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.services import file_variants as covers
from pullbox.services import import_service
from pullbox.services.import_library_adoption import (
    create_clean_library_import,
    prepare_clean_library_import,
    preview_clean_library_import,
)
from tests.integration.metadata_identity.test_file_variants import _book
from tests.unit.test_import_file_execution import _make_service
from tests.unit.test_import_library_adoption import _seed_referenced_import


def change_bytes(path):
    stat = path.stat()
    data = bytearray(path.read_bytes())
    data[48] ^= 1
    path.write_bytes(data)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))


@pytest.fixture
async def organizer(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as db:
        job, item, file, root, target = await _seed_referenced_import(db)
        root.path, target.path = str(tmp_path / "legacy"), str(tmp_path / "clean")
        source = Path(root.path) / "Action Comics" / "Action Comics 1002.cbz"
        source.parent.mkdir(parents=True)
        Path(target.path).mkdir()
        data = _book(source)
        issue = await db.get(Issue, file.issue_id)
        issue.status = IssueStatus.OWNED
        series = await db.get(Series, issue.series_id)
        series.path = str(source.parent)
        series.preferred_library_root_id = root.id
        for row in (file, item):
            row.file_path, row.file_name = str(source), source.name
            row.file_size = len(data)
            row.source_signature = build_file_identity_signature(source)
        item.file_format = "cbz"
        file.file_format = FileFormat.CBZ
        file.page_count = None
        file.original_metadata = {"ComicInfo.xml": "b3JpZ2luYWw="}
        await db.flush()
        variant = await db.scalar(select(IssueVariant).where(IssueVariant.issue_id == issue.id))
        choice = LibraryFileVariant(
            library_file_id=file.id,
            variant_id=variant.id,
            placement=covers.placement(file),
            evidence=covers._digest(variant.variant_key),
            revision="a" * 32,
        )
        db.add(choice)
        await db.commit()
        preview = await preview_clean_library_import(
            db, job.id, target_root_id=target.id, actor_id=73
        )
        result = await create_clean_library_import(
            db, job.id, target_root_id=target.id, actor_id=73, preview_token=preview.preview_token
        )
        await prepare_clean_library_import(db, result.job_id)
        await db.commit()
        yield db, result.job_id, source, file.id, choice.id


async def run_build(db, job_id):
    await _make_service().run_import(db, job_id)
    return await db.scalar(
        select(ImportJobAction).where(
            ImportJobAction.import_job_id == job_id,
            ImportJobAction.action_type == "library_file_registered",
        )
    )


@pytest.mark.parametrize("proof", ["file", "previous_attempt"])
async def test_saved_checksum_blocks_changed_source_before_copy(organizer, proof):
    db, job_id, source, fid, _ = organizer
    file = await db.get(LibraryFile, fid)
    checksum = hashlib.sha256(source.read_bytes()).hexdigest()
    if proof == "file":
        file.file_hash = checksum
    else:
        item = await db.scalar(select(ImportedFile).where(ImportedFile.import_job_id == job_id))
        item.content_hash = checksum
    await db.commit()
    change_bytes(source)
    assert await run_build(db, job_id) is None
    assert (await db.get(LibraryFile, fid)).storage_mode is LibraryFileStorageMode.REFERENCED
    assert not list((source.parents[2] / "clean").rglob("*.cbz"))


@pytest.mark.parametrize("changed", ["source", "plain_copy"])
async def test_change_during_transfer_preserves_both_files(organizer, monkeypatch, changed):
    db, job_id, source, fid, cid = organizer
    data = source.read_bytes()
    register = import_service.register_library_file

    async def change_after_copy(*args, **kwargs):
        result = await register(*args, **kwargs)
        if changed == "source":
            change_bytes(source)
        else:
            installed = getattr(result, "library_file", result)
            output = Path(installed.file_path)
            change_bytes(output)
            installed.source_signature = build_managed_placement_signature(output)
            installed.file_hash = installed.source_signature["content_digest"]
        return result

    monkeypatch.setattr(import_service, "register_library_file", change_after_copy)
    assert await run_build(db, job_id) is None
    file = await db.get(LibraryFile, fid, populate_existing=True)
    assert file.storage_mode is LibraryFileStorageMode.REFERENCED
    assert file.file_path == str(source)
    assert (source.read_bytes() != data) == (changed == "source")
    assert (await db.get(LibraryFileVariant, cid)).placement == covers.placement(file)
    (copy,) = (source.parents[2] / "clean").rglob("*.cbz")
    assert (copy.read_bytes() != data) == (changed == "plain_copy")
    recorded = await db.scalar(
        select(ImportedFile.content_hash).where(ImportedFile.import_job_id == job_id)
    )
    assert recorded == hashlib.sha256(data).hexdigest()
    await _make_service().rollback_import(db, job_id)
    assert source.exists() and copy.exists()


@pytest.mark.parametrize(
    "case",
    [
        "carry",
        "later",
        "clear",
        "stale",
        "changed",
        "owner",
        "missing_originals",
        "new_originals_changed",
        "metadata_changed",
        "owner_unlinked",
        "lost_destination",
        "changed_destination",
    ],
)
async def test_adoption_and_rollback(organizer, case):
    db, job_id, source, fid, cid = organizer
    source_bytes = source.read_bytes()
    choice = await db.get(LibraryFileVariant, cid)
    if case in {"missing_originals", "new_originals_changed"}:
        file = await db.get(LibraryFile, fid)
        file.original_metadata = None
        file.page_count = 7
        file.file_hash = hashlib.sha256(source_bytes).hexdigest()
        await db.commit()
    if case == "stale":
        choice.placement = "0" * 64
        await db.commit()
    action = await run_build(db, job_id)
    assert action
    file = await db.get(LibraryFile, fid, populate_existing=True)
    dest = Path(file.file_path)
    assert dest != source and file.storage_mode is LibraryFileStorageMode.MANAGED
    assert file.file_hash == hashlib.sha256(dest.read_bytes()).hexdigest()
    assert source.read_bytes() == source_bytes
    assert file.page_count == 1
    assert "b3JpZ2luYWw=" not in str(action.payload)
    assert (
        action.payload["adopted_reference"]["source_checksum"]
        == hashlib.sha256(source_bytes).hexdigest()
    )
    await db.refresh(choice)
    if case == "carry":
        assert choice.placement == covers.placement(file)
        assert choice.revision != "a" * 32
        await db.refresh(file, ["original_metadata"])
        assert file.original_metadata == {"ComicInfo.xml": "b3JpZ2luYWw="}
    if case == "later":
        replacement = IssueVariant(
            issue_id=file.issue_id,
            variant_key="b",
            name="Cover B",
            category="variant",
            is_reprint=False,
        )
        db.add(replacement)
        await db.flush()
        choice.variant_id = replacement.id
        choice.evidence = covers._digest(replacement.variant_key)
        choice.placement = covers.placement(file)
        choice.revision = "b" * 32
    if case == "clear":
        await db.delete(choice)
    if case == "changed":
        change_bytes(source)
    if case == "owner":
        file.storage_mode = LibraryFileStorageMode.REFERENCED
    if case == "owner_unlinked":
        (await db.get(Issue, file.issue_id)).status = IssueStatus.WANTED
    if case in {"metadata_changed", "new_originals_changed"}:
        file.original_metadata = {"ComicInfo.xml": "bmV3"}
    if case == "changed_destination":
        change_bytes(dest)
    if case == "lost_destination":
        dest.rename(dest.with_suffix(".moved"))
        file.file_path = str(dest.with_suffix(".moved"))
        dest = Path(file.file_path)
    await db.commit()
    await _make_service().rollback_import(db, job_id)
    await db.refresh(action)
    await db.refresh(file, ["file_path", "storage_mode", "page_count", "original_metadata"])
    if case in {
        "changed",
        "owner",
        "owner_unlinked",
        "metadata_changed",
        "new_originals_changed",
        "lost_destination",
        "changed_destination",
    }:
        assert action.status is ImportJobActionStatus.ROLLBACK_FAILED
        assert dest.exists() and source.exists() and file.file_path == str(dest)
        return
    assert action.status is ImportJobActionStatus.ROLLED_BACK
    assert (
        file.file_path == str(source) and not dest.exists() and source.read_bytes() == source_bytes
    )
    assert file.storage_mode is LibraryFileStorageMode.REFERENCED
    assert (await db.get(Issue, file.issue_id, populate_existing=True)).status is IssueStatus.OWNED
    restored = await db.get(LibraryFileVariant, cid, populate_existing=True)
    if case == "clear":
        assert restored is None
    elif case == "stale":
        assert restored.placement == "0" * 64
    else:
        assert restored.placement == covers.placement(file)
    if case == "later":
        assert restored.variant_id == replacement.id
        assert restored.evidence == covers._digest("b")
    if case == "missing_originals":
        assert file.page_count == 7 and file.original_metadata is None
        assert file.file_hash == hashlib.sha256(source_bytes).hexdigest()
    else:
        assert file.page_count is None
        assert file.original_metadata == {"ComicInfo.xml": "b3JpZ2luYWw="}
