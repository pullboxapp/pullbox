"""Exercise a mixed library through preview, queue checkpoints and rollback."""

import hashlib
from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml import ElementTree
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile
from pullbox.models.library import FileFormat, LibraryFileStorageMode
from pullbox.ui.metadata_job_details import metadata_exceptions
from pullbox.utilities.base_executor import ItemResult
from pullbox.utilities.executors.mass_convert_pipeline import MassConvertPipelineExecutor
from pullbox.utilities.models import ItemState, JobState, JobType, UtilityJob, UtilityJobItem
from pullbox.utilities.preview_builders import build_mass_convert_preview
from pullbox.utilities.schemas import MassConvertPreviewRequest
from tests.integration.metadata_identity.test_acquisition_metadata_sync import inherit
from tests.integration.metadata_identity.test_mass_cbz_repack import _file_snapshot
from tests.integration.metadata_identity.test_mass_convert_reviews import queue
from tests.integration.metadata_identity.test_mass_paired_conversion import execute, prepare_mass
from tests.integration.metadata_identity.test_utility_rollback_protection import (
    _check_copy,
    _legacy,
)

NESTED = b"<ComicInfo><Number>999</Number></ComicInfo>"


async def _add_copy(db, path, original, summary, *, referenced=False):
    with ZipFile(path, "w") as archive:
        archive.writestr("page.jpg", b"page bytes")
        archive.writestr("pages/ComicInfo.xml", NESTED)
        archive.writestr(
            "ComicInfo.xml",
            f"<ComicInfo><Number>50-x</Number><Summary>{summary}</Summary></ComicInfo>",
        )
    file = LibraryFile(
        file_path=str(path),
        file_name=path.name,
        file_format=FileFormat.CBZ,
        file_size=path.stat().st_size,
        file_modified_at=datetime.fromtimestamp(path.stat().st_mtime, UTC),
        file_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
        library_root_id=original.library_root_id,
        issue_id=original.issue_id,
        has_comicinfo=True,
        page_count=1,
    )
    if referenced:
        file.storage_mode = LibraryFileStorageMode.REFERENCED
    db.add(file)


async def test_mass_convert_mixed_library_checkpoints_and_undo(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    source, fid, iid, choice = await _legacy(factory, tmp_path)
    repack = source.with_name("v-archive.cbz")
    conflict = source.with_name("w-conflict.cbz")
    reference = source.with_name("x-reference.cbz")
    sidecar = source.with_name("series.json")
    sidecar.write_bytes(b'{"name":"Original"}')
    async with factory.begin() as db:
        original = await db.get(LibraryFile, fid)
        (await db.get(Issue, iid)).description = "My local summary"
        await _add_copy(db, repack, original, "My local summary")
        await _add_copy(db, conflict, original, "Different file summary")
        await _add_copy(db, reference, original, "My local summary", referenced=True)
    originals = {p: p.read_bytes() for p in (source, repack)}
    untouched = {p: _file_snapshot(p) for p in (conflict, reference, sidecar)}
    manager = queue(factory)

    class PauseAfterFirst(MassConvertPipelineExecutor):
        async def process_item_async(self, *args, **kwargs):
            result = await super().process_item_async(*args, **kwargs)
            async with factory.begin() as db:
                await manager.pause_job(db, job.id)
            return result

    manager.register_executor(JobType.MASS_CONVERT_PIPELINE, PauseAfterFirst)
    async with factory.begin() as db:
        options = {"scope": "library", "trash_folder": str(tmp_path / "trash")}
        for advanced in (False, True):
            plan = await build_mass_convert_preview(
                MassConvertPreviewRequest(**options, embed_metadata=True, repack_cbz=advanced),
                session=db,
                load_trash_context=None,
            )
            assert plan.convert_count == 1
            assert plan.repack_count == (2 if advanced else 0)
            assert plan.excluded_cbz_count == (0 if advanced else 2)
        job = await manager.create_job(
            db,
            JobType.MASS_CONVERT_PIPELINE,
            "Mixed batch",
            dict(options, steps=[1, 2, 4], repack_cbz=True, preview_key=plan.preview_key),
        )
    await manager.dispatch_next()
    output = source.with_suffix(".cbz")
    manager = queue(factory)
    async with factory.begin() as db:
        paused = await db.get(UtilityJob, job.id)
        assert paused.state == JobState.PAUSED and paused.completed_items == 1
        await manager.resume_job(db, job.id)
    stamp = _file_snapshot(output)
    await manager.dispatch_next()
    assert _file_snapshot(output) == stamp
    await _check_copy(factory, fid, iid, output, choice)
    async with factory.begin() as db:
        result = await db.get(UtilityJob, job.id)
        assert result.state == JobState.COMPLETED
        assert (result.completed_items, result.skipped_items, result.failed_items) == (2, 1, 0)
        items = (
            await db.scalars(select(UtilityJobItem).where(UtilityJobItem.job_id == job.id))
        ).all()
        assert {i.file_path for i in items if i.state == ItemState.COMPLETED} == {
            str(source),
            str(repack),
        }
        panel = await metadata_exceptions(db, result)
        assert len(panel["rows"]) == 1 and panel["rows"][0]["issue_id"] == iid
        assert panel["rows"][0]["fields"] == ["Summary"]
        await manager.queue_rollback_job(db, job.id)
    for path in (output, repack):
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            if path == repack:
                assert archive.read("pages/ComicInfo.xml") == NESTED
            for name in ("ComicInfo.xml", "MetronInfo.xml"):
                doc = ElementTree.fromstring(archive.read(name))
                assert doc.findtext("Number") == "50-X" and doc.findtext("PageCount") == "1"
    await queue(factory).dispatch_next()
    async with factory() as db:
        assert (await db.get(UtilityJob, job.id)).state == JobState.ROLLED_BACK
        stored = await db.scalar(select(LibraryFile.original_metadata).where(LibraryFile.id == fid))
        assert stored == {"ComicInfo.xml": "preserved"}
    assert not output.exists()
    assert all(_file_snapshot(p) == snapshot for p, snapshot in untouched.items())
    assert all(p.read_bytes() == before for p, before in originals.items())
    await _check_copy(factory, fid, iid, source, choice)


@pytest.mark.parametrize("case", ["convert", "repack", "previous", "changed"])
async def test_mass_rollback_inheritance_after_restart(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    fmt = FileFormat.CB7 if case == "convert" else FileFormat.CBZ
    executor, config, context, item, path, fid, jid, _ = await prepare_mass(factory, tmp_path, fmt)
    async with factory() as db:
        iid = (await db.get(LibraryFile, fid)).issue_id
    await inherit(factory, iid)
    if case == "previous":
        # Establish real, digest-bound genre and arc evidence before the second repack.
        async with factory.begin() as db:
            await db.delete(await db.get(UtilityJob, jid))
            first = await queue(factory).create_job(
                db, JobType.MASS_CONVERT_PIPELINE, "First", config
            )
        await queue(factory).dispatch_next()
        async with factory.begin() as db:
            assert (await db.get(UtilityJob, first.id)).completed_items == 1
            job = await queue(factory).create_job(
                db, JobType.MASS_CONVERT_PIPELINE, "Again", config
            )
        jid = job.id
    async with factory() as db:
        before = (await db.get(LibraryFile, fid)).naming_snapshot
        assert ("initial_projection" in before) == (case == "previous")
    original = path.read_bytes()
    if case == "previous":
        await queue(factory).dispatch_next()
    else:
        result = await execute(executor, config, context, item)
        assert result.result is ItemResult.COMPLETED
        await queue(factory).recover_and_dispatch()
    output = path.with_suffix(".cbz")
    converted = output.read_bytes()
    async with factory.begin() as db:
        file = await db.get(LibraryFile, fid)
        projection = file.naming_snapshot["initial_projection"]
        assert projection["genre_projection"] and projection["arc_projection"]
        assert projection["output_digest"] == hashlib.sha256(converted).hexdigest()
        assert projection != before.get("initial_projection")
        file.naming_snapshot = {**file.naming_snapshot, "unrelated": "keep"}
        if case == "changed":
            file.naming_snapshot = {**file.naming_snapshot, "initial_projection": None}
        undo = await queue(factory).queue_rollback_job(db, jid)
    await queue(factory).dispatch_next()
    async with factory() as db:
        file = await db.get(LibraryFile, fid)
        rollback = await db.get(UtilityJob, undo.id)
        if case == "changed":
            assert rollback.failed_items == 1
            assert (
                output.read_bytes() == converted
                and file.naming_snapshot["initial_projection"] is None
            )
        else:
            assert rollback.completed_items == 1
            assert path.read_bytes() == original
            assert file.naming_snapshot == {**before, "unrelated": "keep"}


async def test_restart_cannot_adopt_an_edited_projection(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    executor, config, context, item, path, fid, jid, _ = await prepare_mass(
        factory, tmp_path, FileFormat.CBZ
    )
    async with factory() as db:
        iid = (await db.get(LibraryFile, fid)).issue_id
    await inherit(factory, iid)
    result = await execute(executor, config, context, item)
    assert result.result is ItemResult.COMPLETED
    converted = _file_snapshot(path)
    async with factory.begin() as db:
        file = await db.get(LibraryFile, fid)
        edited = {**file.naming_snapshot["initial_projection"], "arc_projection": None}
        file.naming_snapshot = {**file.naming_snapshot, "initial_projection": edited}

    await queue(factory).recover_and_dispatch()
    async with factory() as db:
        assert (await db.get(UtilityJob, jid)).failed_items == 1
        assert (await db.get(LibraryFile, fid)).naming_snapshot["initial_projection"] == edited
    assert _file_snapshot(path) == converted
