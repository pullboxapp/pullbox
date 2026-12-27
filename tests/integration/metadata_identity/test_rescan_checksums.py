"""A deferred ComicInfo write has distinct registration and output evidence."""

import os
import time
from datetime import UTC, datetime, timedelta
from zipfile import ZipFile, ZipInfo

import pytest
from sqlalchemy import select

from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.core.metadata_identity import IdentityNamespace
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobAction,
    ImportJobLog,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.services import checksum_reconciliation as checks
from pullbox.services.series_rescan_registration import apply_rescan_match
from tests.integration.metadata_identity.test_rescan_identity import _catalog, _comic, _owned, _plan


async def _import(session, folder, *, legacy=False):
    root, series, issue, location = await _catalog(session, folder, IdentityNamespace.COMICVINE)
    series.comicvine_id, issue.comicvine_id = 21, 101
    path = _comic(location, "Harbor Lights 003 (2024).cbz")
    placed = int(time.time()) - 600
    written = placed + 120
    os.utime(path, (placed, placed))
    source = build_managed_placement_signature(path)
    with ZipFile(path, "w") as cbz:
        for n in ("1.jpg", "2.jpg"):
            cbz.writestr(ZipInfo(n, time.localtime(placed)[:6]), b"original page")
        cbz.writestr(
            ZipInfo("ComicInfo.xml", time.localtime(written)[:6]),
            "<ComicInfo><Series>Harbor Lights</Series><Number>3</Number>"
            "<Web>https://comicvine.gamespot.com/issue/4000-101/</Web>"
            "<Notes>[cv_vol_id:21] [cv_issue_id:101]</Notes></ComicInfo>",
        )
    os.utime(path, (written, written))
    file = _owned(root, issue, path)
    file.source_signature = source
    file.file_hash = None
    file.file_modified_at = datetime.fromtimestamp(written, UTC)
    file.has_comicinfo = True
    file.page_count = 2
    file.naming_snapshot = {
        "target_file_name": path.name,
        "target_path": str(path),
        "issue": {"id": issue.id, "comicvine_id": 101, "issue_number_text": "3"},
        "series": {"id": series.id, "comicvine_id": 21, "library_root_id": root.id},
    }
    job = ImportJob(
        source_path=str(folder),
        source_type=ImportSourceType.FILESYSTEM,
        status=ImportJobStatus.COMPLETED,
        update_embedded_comicinfo_from_match=True,
    )
    session.add_all([job, file])
    await session.flush()
    parent = ImportedSeries(
        import_job_id=job.id,
        raw_series_name=series.title,
        series_id=series.id,
        cv_id=21,
        status=ImportSeriesStatus.IMPORTED,
    )
    session.add(parent)
    await session.flush()
    completed = file.file_modified_at + timedelta(milliseconds=12)
    keys = {"library_file_id": file.id, "issue_id": issue.id, "issue_cv_id": 101}
    output = build_managed_placement_signature(path)
    receipt = {
        **keys,
        "status": "complete",
        "reason": "deferred_during_import",
        "completed_at": completed.isoformat(),
    }
    if not legacy:
        receipt["output_signature"] = output
    imported = ImportedFile(
        import_job_id=job.id,
        import_series_id=parent.id,
        file_path=str(folder / "old.cbz"),
        file_name="old.cbz",
        file_format="cbz",
        status=ImportedFileStatus.IMPORTED,
        matched_issue_id=issue.id,
        comicvine_issue_id=101,
        matched_issue_cv_id=101,
        match_method="comicvine_id",
        library_file_id=file.id,
        diagnostics={"comicinfo_enrichment": receipt},
    )
    session.add(imported)
    await session.flush()
    session.add(
        ImportJobAction(
            import_job_id=job.id,
            sequence_no=1,
            phase="import",
            action_type="library_file_registered",
            payload={
                "imported_file_id": imported.id,
                "library_file_id": file.id,
                "destination_path": str(path),
                "destination_signature": source,
                "storage_mode": "managed",
                "embedded_comicinfo_enrichment_deferred": True,
                "converted": False,
                "transfer_method": "copy",
                "embedded_comicinfo_updated": True,
            },
        )
    )
    session.add(
        ImportJobLog(
            import_job_id=job.id,
            level="DEBUG",
            event="import_file_comicinfo_enrichment_completed",
            logged_at=completed,
            data={**keys, "destination_path": str(path)},
        )
    )
    await session.flush()
    return series, file, imported, path, output


async def test_rescan_checks_output_without_replacing_rollback_signature(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        series, file, imported, path, output = await _import(session, tmp_path)
        before = file.source_signature.copy(), path.read_bytes()
        item = await _plan(session, series)
        assert item["outcome"] == "register", item
        assert item["registered_digest"] == output["content_digest"]
        assert (await apply_rescan_match(session, series.id, item))[0] == "unchanged"
        assert file.file_hash is None and (file.source_signature, path.read_bytes()) == before
        imported.diagnostics = {}
        await session.flush()
        assert (await apply_rescan_match(session, series.id, item))[0] == "review"


@pytest.mark.parametrize("change", ["digest", "path", "file", "newer_hash", "rollback", "time"])
async def test_wrong_or_superseded_output_never_offers_legacy_approval(
    identity_probe_db, tmp_path, change
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        series, file, imported, _, output = await _import(session, tmp_path)
        details = dict(imported.diagnostics["comicinfo_enrichment"])
        if change == "digest":
            details["output_signature"] = {**output, "content_digest": "0" * 64}
        if change == "path":
            details["output_signature"] = {**output, "resolved_path": "/wrong.cbz"}
        if change == "file":
            details["library_file_id"] += 1
        if change == "newer_hash":
            file.file_hash = "f" * 64
        if change == "rollback":
            (await session.scalar(select(ImportJobAction))).rolled_back_at = datetime.now(UTC)
        if change == "time":
            details["output_signature"] = {**output, "mtime_ns": 1234}
        imported.diagnostics = {"comicinfo_enrichment": details}
        item = await _plan(session, series)
        assert item["outcome"] == "review" and not item.get("checksum_review")


async def test_legacy_needs_one_explicit_confirmation(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        series, file, _, path, output = await _import(session, tmp_path, legacy=True)
        before = file.source_signature.copy(), path.read_bytes(), path.stat().st_mtime_ns
        item = await _plan(session, series)
        assert item["outcome"] == "review" and item.get("checksum_review"), item
        (row,) = await checks.preview(session)
        token = row.confirmation(42)
        assert file.file_hash is None
        with pytest.raises(ValueError):
            await checks.apply(session, 43, [token])
        assert await checks.apply(session, 42, [token]) == 1
        await session.refresh(file)
        assert file.file_hash == output["content_digest"]
        assert (file.source_signature, path.read_bytes(), path.stat().st_mtime_ns) == before
        assert (await _plan(session, series))["outcome"] == "register"
        assert not await checks.preview(session)
        with pytest.raises(ValueError):
            await checks.apply(session, 42, [token])


async def test_legacy_preview_rechecks_actual_bytes_even_with_same_stats(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, file, _, path, _ = await _import(session, tmp_path, legacy=True)
        (row,) = await checks.preview(session)
        st = path.stat()
        path.write_bytes(path.read_bytes().replace(b"original page", b"modified page"))
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        with pytest.raises(ValueError):
            await checks.apply(session, 42, [row.confirmation(42)])
        assert file.file_hash is None


@pytest.mark.parametrize(
    "change", ["log", "conversion", "missing_output", "page_count", "duplicate"]
)
async def test_unverified_or_ambiguous_legacy_file_is_not_confirmable(
    identity_probe_db, tmp_path, change
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        series, file, imported, _, _ = await _import(session, tmp_path, legacy=True)
        if change == "log":
            await session.delete(await session.scalar(select(ImportJobLog)))
        if change == "conversion":
            action = await session.scalar(select(ImportJobAction))
            action.payload = {**action.payload, "converted": True}
        if change == "missing_output":
            details = imported.diagnostics["comicinfo_enrichment"]
            imported.diagnostics = {"comicinfo_enrichment": {**details, "output_signature": None}}
        if change == "page_count":
            file.page_count += 1
        if change == "duplicate":
            action = await session.scalar(select(ImportJobAction))
            session.add(
                ImportJobAction(
                    import_job_id=action.import_job_id,
                    sequence_no=2,
                    phase=action.phase,
                    action_type=action.action_type,
                    payload=action.payload,
                )
            )
        await session.flush()
        assert not await checks.preview(session)
        item = await _plan(session, series)
        assert item["outcome"] == "review" and not item.get("checksum_review")
        assert file.file_hash is None
