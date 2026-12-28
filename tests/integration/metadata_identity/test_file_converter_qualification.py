"""Exercise File Converter selections through the real queue and rollback executors."""

import json
from zipfile import ZipFile

import pytest
from defusedxml import ElementTree
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile
from pullbox.ui.metadata_job_details import metadata_exceptions
from pullbox.utilities.executors.file_converter import FileConverterExecutor
from pullbox.utilities.file_convert_plan import plan_file_convert
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from tests.integration.metadata_identity.test_file_converter_restart import queue
from tests.integration.metadata_identity.test_library_paired_conversion import (
    paired_conversion_setting,  # noqa: F401
)
from tests.integration.metadata_identity.test_mass_cbz_repack import _file_snapshot
from tests.integration.metadata_identity.test_mass_convert_qualification import NESTED, _add_copy
from tests.integration.metadata_identity.test_utility_rollback_protection import (
    _check_copy,
    _legacy,
    _undo,
)


async def _select(factory, trash, *paths, **options):
    config = dict(
        file_paths=list(map(str, paths)),
        scope="manual",
        source_format=paths[0].suffix[1:],
        target_format="cbz",
        trash_folder=str(trash),
        **options,
    )
    async with factory.begin() as db:
        preview = (await plan_file_convert(db, config)).preview
        assert preview.preview_key and not preview.blocked
        assert preview.total_count == len(set(paths))
        return await queue(factory).create_job(
            db,
            JobType.FILE_CONVERT,
            "Selected files",
            dict(config, preview_key=preview.preview_key),
        )


@pytest.mark.usefixtures("paired_conversion_setting")
@pytest.mark.parametrize("action", ["resume", "cancel", "replace"])
async def test_manual_batch_checkpoint_and_undo(identity_probe_db, tmp_path, action):
    _, factory, _ = identity_probe_db
    source, fid, iid, choice = await _legacy(factory, tmp_path)
    other = source.with_name("unregistered.cb7")
    original = source.read_bytes()
    other.write_bytes(original)
    job = await _select(factory, tmp_path / "trash", source, other, source)
    manager = queue(factory)

    class PauseAfterFirst(FileConverterExecutor):
        async def process_item_async(self, *args, **kwargs):
            result = await super().process_item_async(*args, **kwargs)
            async with factory.begin() as db:
                await manager.pause_job(db, job.id)
            return result

    manager.register_executor(JobType.FILE_CONVERT, PauseAfterFirst)
    await manager.dispatch_next()
    output = source.with_suffix(".cbz")
    second = other.with_suffix(".cbz")
    stamp = _file_snapshot(output)
    with ZipFile(output) as archive:
        assert archive.read("page.jpg") == b"page bytes"
        assert "MetronInfo.xml" not in archive.namelist()
    await _check_copy(factory, fid, iid, output, choice)
    if action == "replace":
        # Even a byte-identical replacement is not the file approved in preview.
        replacement = other.with_suffix(".new")
        replacement.write_bytes(original)
        replacement.replace(other)
    pending = _file_snapshot(other)
    fresh = queue(factory)
    async with factory.begin() as db:
        paused = await db.get(UtilityJob, job.id)
        assert paused.state == JobState.PAUSED and paused.completed_items == 1
        if action == "cancel":
            await fresh.cancel_job(db, job.id)
        else:
            await fresh.resume_job(db, job.id)
    await fresh.dispatch_next()
    assert _file_snapshot(output) == stamp
    async with factory() as db:
        result = await db.get(UtilityJob, job.id)
        assert result.state == (JobState.CANCELLED if action == "cancel" else JobState.COMPLETED)
        assert result.completed_items == (2 if action == "resume" else 1)
        assert result.skipped_items == int(action == "replace")
        assert not result.failed_items
        converted = (
            await db.scalars(
                select(UtilityJobItem).where(
                    UtilityJobItem.job_id == job.id, UtilityJobItem.state == ItemState.COMPLETED
                )
            )
        ).all()
        expected = [source, other] if action == "resume" else [source]
        assert {item.file_path for item in converted} == set(map(str, expected))
        assert all(json.loads(item.after_state)["metadata_embedded"] is False for item in converted)
        assert not await db.scalar(
            select(LibraryFile.id).where(LibraryFile.file_path.in_([str(other), str(second)]))
        )
    assert second.exists() == (action == "resume")
    undo, step = await _undo(factory, job)
    assert undo.state == JobState.COMPLETED, step.error_message
    assert undo.completed_items == result.completed_items
    assert source.read_bytes() == other.read_bytes() == original
    assert not output.exists() and not second.exists()
    if action != "resume":
        assert _file_snapshot(other) == pending
    await _check_copy(factory, fid, iid, source, choice)


async def test_plain_repack_reads_actual_xml_and_undo_restores_prior_flag(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    source, fid, _, _ = await _legacy(factory, tmp_path)
    repack = source.with_name("existing.cbz")
    async with factory.begin() as db:
        await _add_copy(db, repack, await db.get(LibraryFile, fid), "Existing file summary")
        await db.flush()
        copy = await db.scalar(select(LibraryFile).where(LibraryFile.file_path == str(repack)))
        copy.has_comicinfo = False
        copy_id = copy.id
    before = repack.read_bytes()
    with ZipFile(repack) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    job = await _select(factory, tmp_path / "trash", repack)
    await queue(factory).dispatch_next()
    async with factory() as db:
        assert (await db.get(UtilityJob, job.id)).completed_items == 1
        assert (await db.get(LibraryFile, copy_id)).has_comicinfo is True
    with ZipFile(repack) as archive:
        assert {name: archive.read(name) for name in archive.namelist()} == entries
    undo, step = await _undo(factory, job)
    assert undo.state == JobState.COMPLETED, step.error_message
    assert repack.read_bytes() == before
    async with factory() as db:
        assert (await db.get(LibraryFile, copy_id)).has_comicinfo is False


async def test_opt_in_repack_isolates_conflicts_and_preserves_nested_xml(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    source, fid, iid, choice = await _legacy(factory, tmp_path)
    clean = source.with_name("clean.cbz")
    conflict = source.with_name("conflict.cbz")
    sidecar = source.with_name("series.json")
    sidecar.write_bytes(b'{"name":"Original"}')
    async with factory.begin() as db:
        original = await db.get(LibraryFile, fid)
        (await db.get(Issue, iid)).description = "My local summary"
        await _add_copy(db, clean, original, "My local summary")
        await _add_copy(db, conflict, original, "Different file summary")
    before = clean.read_bytes()
    untouched = {p: _file_snapshot(p) for p in (source, conflict, sidecar)}
    job = await _select(factory, tmp_path / "trash", conflict, clean, sync_metadata=True)
    await queue(factory).dispatch_next()
    async with factory() as db:
        result = await db.get(UtilityJob, job.id)
        assert result.state == JobState.COMPLETED
        assert (result.completed_items, result.skipped_items, result.failed_items) == (1, 1, 0)
        panel = await metadata_exceptions(db, result)
        assert [(r["issue_id"], r["fields"]) for r in panel["rows"]] == [(iid, ["Summary"])]
    with ZipFile(clean) as archive:
        assert archive.read("page.jpg") == b"page bytes"
        assert archive.read("pages/ComicInfo.xml") == NESTED
        for name in ("ComicInfo.xml", "MetronInfo.xml"):
            doc = ElementTree.fromstring(archive.read(name))
            assert doc.findtext("Number") == "50-X" and doc.findtext("PageCount") == "1"
    undo, step = await _undo(factory, job)
    assert undo.state == JobState.COMPLETED, step.error_message
    assert undo.completed_items == 1
    assert clean.read_bytes() == before
    assert all(_file_snapshot(path) == stamp for path, stamp in untouched.items())
    await _check_copy(factory, fid, iid, source, choice)


async def test_destination_created_after_preview_invalidates_whole_selection(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    source, fid, iid, choice = await _legacy(factory, tmp_path)
    other = source.with_name("other.cb7")
    other.write_bytes(source.read_bytes())
    job = await _select(factory, tmp_path / "trash", source, other)
    occupied = other.with_suffix(".cbz")
    occupied.write_bytes(b"another download")
    untouched = {p: _file_snapshot(p) for p in (source, other, occupied)}
    await queue(factory).dispatch_next()
    async with factory() as db:
        failed = await db.get(UtilityJob, job.id)
        assert failed.state == JobState.FAILED and not failed.completed_items
        assert "preview" in failed.error_message.lower()
    assert not source.with_suffix(".cbz").exists()
    assert all(_file_snapshot(path) == stamp for path, stamp in untouched.items())
    await _check_copy(factory, fid, iid, source, choice)
