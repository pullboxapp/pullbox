"""One-off conversion must enforce the preview without silently editing either XML."""

import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from pullbox.core.exceptions import ValidationError
from pullbox.models import Issue, LibraryFile, LibraryRoot
from pullbox.models.library import LibraryFileStorageMode
from pullbox.ui.metadata_job_details import metadata_exceptions
from pullbox.utilities.executors.file_converter import FileConverterExecutor
from tests.integration.metadata_identity.test_library_paired_conversion import (
    paired_conversion_setting,  # noqa: F401
    registered_cb7,
)
from tests.integration.metadata_identity.test_utility_checksum_continuity import _run
from tests.integration.metadata_identity.test_utility_rollback_protection import _undo


async def _registered(factory, root):
    src, fid, _, _, rid = await registered_cb7(factory, root)
    async with factory.begin() as db:
        file = await db.get(LibraryFile, fid)
        file.file_hash = hashlib.sha256(src.read_bytes()).hexdigest()
        file.has_comicinfo = False
        file.original_metadata = {"ComicInfo.xml": "preserved"}
    return src, fid, rid


@pytest.mark.usefixtures("paired_conversion_setting")
@pytest.mark.parametrize("sync", [False, True])
async def test_converter_sync_is_explicit_and_registers_actual_xml(
    identity_probe_db, tmp_path, sync
):
    _, factory, _ = identity_probe_db
    src, fid, _ = await _registered(factory, tmp_path)
    original = src.read_bytes()
    options = {"sync_metadata": True} if sync else {}
    job, item = await _run(factory, "convert", src, tmp_path / "trash", **options)
    assert job.completed_items == 1, item.error_message or item.warning_message
    out = src.with_suffix(".cbz")
    with ZipFile(out) as archive:
        assert archive.read("page.jpg") == b"page bytes"
        assert ("MetronInfo.xml" in archive.namelist()) == sync
        assert "ComicInfo.xml" in archive.namelist()
    async with factory() as db:
        file = await db.get(LibraryFile, fid)
        assert file.has_comicinfo and file.page_count == 1
        assert file.file_hash == hashlib.sha256(out.read_bytes()).hexdigest()
    assert json.loads(item.after_state)["verified"]
    undone, step = await _undo(factory, job)
    assert undone.completed_items == 1, step.error_message
    assert src.read_bytes() == original and not out.exists()


@pytest.mark.parametrize("reason", ["root", "missing", "changed", "occupied", "referenced"])
async def test_preflight_and_execution_refuse_unsafe_input(identity_probe_db, tmp_path, reason):
    _, factory, _ = identity_probe_db
    src, fid, rid = await _registered(factory, tmp_path)
    out = src.with_suffix(".cbz")
    async with factory.begin() as db:
        file = await db.get(LibraryFile, fid)
        if reason == "root":
            (await db.get(LibraryRoot, rid)).allow_managed_writes = False
        elif reason == "missing":
            file.file_hash = None
        elif reason == "changed":
            file.file_hash = "a" * 64
        elif reason == "referenced":
            file.storage_mode = LibraryFileStorageMode.REFERENCED
        else:
            out.write_bytes(b"other")
    original = src.read_bytes()
    job, item = await _run(factory, "convert", src, tmp_path / "trash")
    assert not job.completed_items and (item.error_message or item.warning_message)
    assert src.read_bytes() == original
    assert (out.read_bytes() if out.exists() else None) == (
        b"other" if reason == "occupied" else None
    )
    from pullbox.utilities.file_convert_plan import plan_file_convert

    async with factory() as db:
        plan = await plan_file_convert(db, {"source_format": "cb7", "file_paths": [str(src)]})
    assert plan.preview.total_count == 0 and plan.preview.blocked[0].reason


@pytest.mark.parametrize("change", ["file", "sync"])
async def test_preview_is_bound_to_file_and_mode(identity_probe_db, tmp_path, change):
    from pullbox.utilities.file_convert_plan import plan_file_convert

    _, factory, _ = identity_probe_db
    src, _, _ = await _registered(factory, tmp_path)
    config = {"source_format": "cb7", "file_paths": [str(src)] * 2, "target_format": "cbz"}
    async with factory() as db:
        preview = (await plan_file_convert(db, config)).preview
    assert preview.total_count == 1 and preview.preview_key
    config["preview_key"] = preview.preview_key
    if change == "file":
        src.touch()
    else:
        config["sync_metadata"] = True
    executor = FileConverterExecutor()
    async with factory() as db:
        context = await executor.build_job_context(db, config)
        with pytest.raises(ValidationError, match="preview"):
            await executor.generate_items(config, context)


async def test_file_changed_during_hash_blocks_only_that_selection(
    identity_probe_db, tmp_path, monkeypatch
):
    from pullbox.services.archive_metadata_publication import ArchivePublicationError
    from pullbox.utilities import file_convert_plan

    _, factory, _ = identity_probe_db
    src, _, _ = await _registered(factory, tmp_path)
    other = src.with_name("other.cb7")
    other.write_bytes(src.read_bytes())

    def changed(*args):
        raise ArchivePublicationError("file_changed")

    monkeypatch.setattr(file_convert_plan, "verify_conversion_source", changed)
    async with factory() as db:
        plan = await file_convert_plan.plan_file_convert(
            db, {"source_format": "cb7", "file_paths": [str(src), str(other)]}
        )
    assert [f.path for f in plan.preview.files] == [str(other)]
    assert plan.preview.blocked[0].path == str(src)
    assert "changed" in plan.preview.blocked[0].reason
    assert not plan.preview.preview_key


async def test_duplicate_archive_paths_are_not_collapsed(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    src, _, _ = await _registered(factory, tmp_path)
    book = src.with_name("ambiguous.CBZ")
    with ZipFile(book, "w") as archive:
        archive.writestr("page.jpg", b"first")
        with pytest.warns(UserWarning, match="Duplicate"):
            archive.writestr("page.jpg", b"second")
    before = book.read_bytes()
    job, item = await _run(factory, "convert", book, tmp_path / "trash")
    assert (
        not job.completed_items
        and "duplicate" in (item.warning_message or item.error_message).lower()
    )
    assert book.read_bytes() == before
    assert [p.name for p in book.parent.iterdir() if p.stem == "ambiguous"] == [book.name]


async def test_unregistered_files_only_support_plain_conversion(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    src, _, _ = await _registered(factory, tmp_path)
    copy = src.with_name("other.cb7")
    copy.write_bytes(src.read_bytes())
    held, item = await _run(factory, "convert", copy, tmp_path / "trash", sync_metadata=True)
    assert not held.completed_items and item.warning_message
    assert copy.exists()
    job, item = await _run(factory, "convert", copy, tmp_path / "trash")
    assert job.completed_items == 1, item.error_message
    assert Path(json.loads(item.after_state)["original_path"]).read_bytes() == src.read_bytes()
    undone, step = await _undo(factory, job)
    assert undone.completed_items == 1, step.error_message
    assert copy.read_bytes() == src.read_bytes()


async def test_sync_conflict_is_reviewable_and_does_not_convert(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    src, fid, _ = await _registered(factory, tmp_path)
    original = src.read_bytes()
    async with factory.begin() as db:
        file = await db.get(LibraryFile, fid)
        iid = file.issue_id
        (await db.get(Issue, iid)).description = "Different library summary"
    job, item = await _run(factory, "convert", src, tmp_path / "trash", sync_metadata=True)
    assert job.skipped_items == 1 and not job.failed_items, item.error_message
    async with factory() as db:
        details = await metadata_exceptions(db, job)
    assert details and details["rows"][0]["fields"] == ["Summary"]
    assert details["rows"][0]["issue_id"] == iid
    assert src.read_bytes() == original and not src.with_suffix(".cbz").exists()


@pytest.mark.parametrize("approved", [True, False])
async def test_repack_requires_the_matching_size_approval(identity_probe_db, tmp_path, approved):
    from pullbox.utilities.models import UtilityJob
    from tests.integration.metadata_identity.test_mass_convert_reviews import oversized

    _, factory, _ = identity_probe_db
    _, _, _, _, src, _, job_id, _ = await oversized(
        factory, tmp_path, "sync" if approved else "stale"
    )
    async with factory.begin() as db:
        await db.delete(await db.get(UtilityJob, job_id))
    original = src.read_bytes()
    job, item = await _run(factory, "convert", src, tmp_path / "trash", sync_metadata=True)
    if approved:
        assert job.completed_items == 1, item.warning_message or item.error_message
        assert json.loads(item.after_state)["size_exemption_used"] is True
    else:
        assert job.skipped_items == 1 and src.read_bytes() == original
