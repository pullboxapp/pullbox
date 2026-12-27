"""Ownership decisions in a series folder must survive a second scan."""

import hashlib
import os
from base64 import b64decode
from zipfile import ZipFile

import pytest
from sqlalchemy import select
from sqlalchemy.orm import undefer

from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryFile, LibraryFileStorageMode, LibraryRoot
from pullbox.services.series_rescan import plan_series_rescan
from pullbox.services.series_rescan_registration import apply_rescan_match
from pullbox.utilities.executors.series_rescan import SeriesRescanExecutor
from tests.integration.metadata_identity.test_rescan_identity import _catalog, _comic, _owned, _plan

ID = '<IDS><ID source="Metron" primary="true">101</ID></IDS>'
MANAGED = LibraryFileStorageMode.MANAGED
REFERENCED = LibraryFileStorageMode.REFERENCED


async def _folder(session, tmp_path):
    root, series, issue, folder = await _catalog(session, tmp_path)
    series.library_root_id = root.id
    return root, series, issue, folder


async def _scan(session, series):
    await session.flush()
    context = await SeriesRescanExecutor().build_job_context(session, {"series_id": series.id})
    return plan_series_rescan(context)


@pytest.mark.parametrize("mode", [MANAGED, REFERENCED])
async def test_checksum_identifies_renamed_comic_without_a_number(
    identity_probe_db, tmp_path, mode
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _folder(session, tmp_path)
        old = _comic(folder, "Harbor Lights 003.cbz")
        record = _owned(root, issue, old)
        record.storage_mode = mode
        session.add(record)
        await session.commit()
        before = (record.id, record.file_hash, record.naming_snapshot, old.stat().st_mtime_ns)
        nested = folder / "Volume 1"
        nested.mkdir()
        new = old.rename(nested / "Renamed.cbz")
        item = await _plan(session, series)
        assert item["outcome"] == "register", item
        assert (await apply_rescan_match(session, series.id, item))[0] == "repaired"
        await session.commit()
        assert record.file_path == str(new) and record.storage_mode == mode
        assert record.source_signature["resolved_path"] == str(new)
        assert before == (
            record.id,
            record.file_hash,
            record.naming_snapshot,
            new.stat().st_mtime_ns,
        )
        assert hashlib.sha256(new.read_bytes()).hexdigest() == record.file_hash
        assert (await apply_rescan_match(session, series.id, await _plan(session, series)))[
            0
        ] == "unchanged"


async def test_different_file_cannot_inherit_verified_reference(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _folder(session, tmp_path)
        old = _comic(folder, "original.cbz", mi=ID)
        record = _owned(root, issue, old)
        record.storage_mode = REFERENCED
        session.add(record)
        await session.commit()
        old.unlink()
        _comic(folder, "Harbor Lights 003.cbz", mi=ID, ci="<Notes>Replacement</Notes>")
        for item in await _scan(session, series):
            assert (await apply_rescan_match(session, series.id, item))[0] == "review"
        assert record.file_path == str(old) and record.storage_mode == REFERENCED


@pytest.mark.parametrize(
    "case", ["missing_hash", "different", "duplicate", "returns", "revoked", "provider"]
)
async def test_uncertain_relocation_keeps_managed_registration(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _folder(session, tmp_path)
        old = _comic(
            folder,
            "Harbor Lights 003.cbz",
            mi=ID.replace("101", "102") if case == "provider" else ID,
        )
        record = _owned(root, issue, old)
        if case == "missing_hash":
            record.file_hash = None
            record.source_signature = {}
        session.add(record)
        await session.commit()
        new = old.rename(folder / "Harbor Lights 003 (2024).cbz")
        if case == "different":
            _comic(folder, new.name, mi=ID, ci="<Notes>Different copy</Notes>")
        if case == "duplicate":
            import shutil

            shutil.copy2(new, folder / "Second copy.cbz")
        items = await _scan(session, series)
        if case == "returns":
            old.write_bytes(new.read_bytes())
        if case == "revoked":
            root.allow_managed_writes = False
            await session.commit()
        for item in items:
            assert (await apply_rescan_match(session, series.id, item))[0] == "review", item
        assert record.file_path == str(old) and record.storage_mode == MANAGED
        assert issue.status == IssueStatus.OWNED


@pytest.mark.parametrize(
    "case",
    [
        "managed",
        "reference",
        "name_only",
        "managed_only",
        "changed",
        "hardlink",
        "read_only",
        "folder_changed",
    ],
)
async def test_new_file_requires_both_permission_and_exact_identity(
    identity_probe_db, tmp_path, case
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        root, series, issue, folder = await _folder(session, tmp_path)
        root.allow_managed_writes = case != "reference"
        root.allow_referenced_registrations = case != "managed_only"
        path = _comic(folder, "Harbor Lights 003 (2024).cbz", mi="" if case == "name_only" else ID)
        if case == "hardlink":
            os.link(path, tmp_path / "shared.cbz")
        if case == "read_only":
            path.chmod(0o444)
        before = path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode
        item = await _plan(session, series)
        if case == "changed":
            root.allow_managed_writes = False
            await session.commit()
        if case == "folder_changed":
            series.path = str(tmp_path / "another")
            await session.commit()
        result = await apply_rescan_match(session, series.id, item)
        if case in {"changed", "folder_changed"}:
            assert result[0] == "review"
            assert not await session.scalar(select(LibraryFile))
            return
        assert result[0] == "added", result
        await session.commit()
        file = (
            await session.scalars(
                select(LibraryFile).options(undefer(LibraryFile.original_metadata))
            )
        ).one()
        assert issue.status == IssueStatus.OWNED
        if case in {"managed", "managed_only"}:
            assert file.storage_mode == MANAGED
            assert file.source_signature["content_digest"] == hashlib.sha256(before[0]).hexdigest()
            with ZipFile(path) as archive:
                assert b64decode(file.original_metadata["MetronInfo.xml"]) == archive.read(
                    "MetronInfo.xml"
                )
        else:
            assert file.storage_mode == REFERENCED
        assert before == (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_mode)
        again = await _plan(session, series)
        assert (await apply_rescan_match(session, series.id, again))[0] == "unchanged"


@pytest.mark.parametrize("enabled", [True, False])
async def test_nested_managed_only_root_cannot_fall_through_to_parent(
    identity_probe_db, tmp_path, enabled
):
    _, factory, _ = identity_probe_db
    async with factory() as session:
        _, series, issue, folder = await _folder(session, tmp_path)
        nested = folder / "managed"
        nested.mkdir()
        root = LibraryRoot(
            name="Nested",
            path=str(nested),
            enabled=enabled,
            allow_referenced_registrations=False,
            allow_managed_writes=True,
        )
        session.add(root)
        await session.flush()
        folder = nested / "Harbor Lights"
        folder.mkdir()
        series.path = str(folder)
        series.library_root_id = root.id
        file = _owned(root, issue, _comic(folder, "Harbor Lights 003.cbz"))
        session.add(file)
        if not enabled:
            with pytest.raises(ValueError, match="root"):
                await _scan(session, series)
            return
        item = await _plan(session, series)
        assert item["root_id"] == root.id
        assert (await apply_rescan_match(session, series.id, item))[0] == "unchanged"
