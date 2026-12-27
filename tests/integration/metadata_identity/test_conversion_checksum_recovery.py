"""Historical conversions can restore recorded checksums, never invent them."""

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select

from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.models import Issue, IssueVariant, LibraryFile, LibraryFileVariant, Series
from pullbox.models.issue import IssueStatus
from pullbox.models.library import LibraryFileStorageMode
from pullbox.models.library_conversion import LibraryConversion
from pullbox.services import checksum_reconciliation as checks
from pullbox.services.file_variants import _digest, placement
from pullbox.services.library_convert_service import convert_library_file
from pullbox.services.rescan_checksums import current_digest, preserve_rename_digests
from pullbox.utilities.executors.conversion_checksums import conversion_claims
from pullbox.utilities.executors.integrity_checker import IntegrityCheckerExecutor
from pullbox.utilities.executors.series_rescan import SeriesRescanExecutor
from pullbox.utilities.models import JobState, UtilityJob
from tests.integration.metadata_identity.test_library_paired_conversion import (
    paired_conversion_setting,  # noqa: F401
    registered_nonzip,
)
from tests.integration.metadata_identity.test_utility_checksum_continuity import _run

pytestmark = pytest.mark.usefixtures("paired_conversion_setting")


async def _historical(factory, tmp_path, *, paired=False, imported=False):
    source, fid, iid, sid, rid = await registered_nonzip(
        factory, tmp_path, extra_members=(("second.jpg", b"second page"),)
    )
    async with factory.begin() as session:
        series = await session.get(Series, sid)
        series.library_root_id, series.path = rid, str(source.parent)
        (await session.get(Issue, iid)).status = IssueStatus.OWNED
        file = await session.get(LibraryFile, fid)
        file.source_signature = build_managed_placement_signature(source) if imported else {}
    if paired:
        job, item = await _run(factory, "paired", source, tmp_path / "trash")
        assert job.completed_items == 1, item.error_message
    else:
        async with factory() as session:
            await convert_library_file(
                session,
                source=source,
                trash_dir=tmp_path / "trash",
                trash_relative_path=source.name,
            )
    async with factory.begin() as session:
        file = await session.get(LibraryFile, fid)
        row = await session.scalar(select(LibraryConversion))
        assert row.state == "complete" and not row.active
        plan = json.loads(row.plan_json)
        plan["binding"].pop("expected_digest", None)
        # The mount was recreated. Original device and inode are not portable.
        plan["output"]["fingerprint"][:2] = [42, 123]
        # A historical copy must have settled before the normal Rescan checks.
        path = Path(file.file_path)
        stamp = int(path.stat().st_mtime) - 60
        os.utime(path, (stamp, stamp))
        plan["output"]["fingerprint"][3] = path.stat().st_mtime_ns
        file.file_modified_at = datetime.fromtimestamp(stamp, UTC)
        row.plan_json = json.dumps(plan)
        file.file_hash = None
        cover = await session.scalar(select(IssueVariant).where(IssueVariant.issue_id == iid))
        session.add(
            LibraryFileVariant(
                library_file_id=fid,
                variant_id=cover.id,
                placement=placement(file),
                evidence=_digest(cover.variant_key),
                revision="a" * 32,
            )
        )
    return SimpleNamespace(
        path=Path(file.file_path),
        fid=fid,
        iid=iid,
        sid=sid,
        digest=plan["output"]["digest"],
        plan=plan,
        job=job.id if paired else None,
        signature=file.source_signature,
    )


@pytest.mark.parametrize("paired", [False, True])
@pytest.mark.parametrize("imported", [False, True])
async def test_recover_verified_conversion_without_rewriting_archive(
    identity_probe_db, tmp_path, paired, imported
):
    _, factory, _ = identity_probe_db
    a = await _historical(factory, tmp_path, paired=paired, imported=imported)
    stamp = a.path.stat()
    async with factory() as session:
        ctx = await IntegrityCheckerExecutor().build_job_context(session, {})
        assert ctx["tracked_files"][str(a.path)]["expected_digest"] == a.digest
        claims = await conversion_claims(session, [str(a.path)])
        assert claims[str(a.path)]["digest"] == a.digest
        ctx = await SeriesRescanExecutor().build_job_context(session, {"series_id": a.sid})
        assert ctx["files"][0]["digest"] == a.digest
        (row,) = await checks.preview(session)
        assert row.digest == a.digest and row.receipt.file_id == a.fid
        assert (await session.get(LibraryFile, a.fid)).file_hash is None
        token = row.confirmation(42)
        assert await checks.apply(session, 42, [token]) == 1
        await session.commit()
    async with factory() as session:
        file = await session.get(LibraryFile, a.fid)
        assert file.file_hash == a.digest and file.source_signature == a.signature
        assert (await session.scalar(select(LibraryFileVariant))).placement == placement(file)
        assert not await checks.preview(session)
        with pytest.raises(ValueError, match="review changed"):
            await checks.apply(session, 42, [token])
    assert hashlib.sha256(a.path.read_bytes()).hexdigest() == a.digest
    assert (a.path.stat().st_ino, a.path.stat().st_mtime_ns) == (stamp.st_ino, stamp.st_mtime_ns)


async def test_rename_materializes_output_not_stale_input(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    a = await _historical(factory, tmp_path, imported=True)
    async with factory.begin() as session:
        file = await session.get(LibraryFile, a.fid)
        await preserve_rename_digests(session, [file])
        assert file.file_hash == a.digest != a.signature["content_digest"]


@pytest.mark.parametrize("change", ["bytes", "saved", "journal", "owner", "rollback"])
async def test_confirmation_rechecks_history_and_bytes(identity_probe_db, tmp_path, change):
    _, factory, _ = identity_probe_db
    a = await _historical(factory, tmp_path, paired=change == "rollback")
    async with factory() as session:
        (row,) = await checks.preview(session)
        token = row.confirmation(42)
    async with factory.begin() as session:
        file = await session.get(LibraryFile, a.fid)
        if change == "bytes":
            stamp = a.path.stat()
            data = a.path.read_bytes()
            a.path.write_bytes(data.replace(b"page.jpg", b"fake.jpg"))
            assert a.path.read_bytes() != data
            os.utime(a.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        elif change == "saved":
            file.file_hash = "b" * 64
        elif change == "owner":
            file.storage_mode = LibraryFileStorageMode.REFERENCED
        elif change == "rollback":
            (await session.get(UtilityJob, a.job)).state = JobState.ROLLED_BACK
        else:
            (await session.scalar(select(LibraryConversion))).plan_json = "{}"
    async with factory() as session:
        with pytest.raises(ValueError, match="review changed"):
            await checks.apply(session, 42, [token])
        file = await session.get(LibraryFile, a.fid)
        assert file.file_hash == ("b" * 64 if change == "saved" else None)
        assert await current_digest(session, file) == (
            a.digest if change == "bytes" else file.file_hash
        )


async def test_output_mutation_during_confirmation_cannot_be_accepted(
    identity_probe_db, tmp_path, monkeypatch
):
    _, factory, _ = identity_probe_db
    a = await _historical(factory, tmp_path)
    lock = checks.lock_file_mutation_admission

    async def edit_before_lock(session):
        stamp = a.path.stat()
        data = a.path.read_bytes()
        a.path.write_bytes(data.replace(b"page.jpg", b"fake.jpg"))
        os.utime(a.path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        assert a.path.stat().st_size == stamp.st_size and a.path.read_bytes() != data
        await lock(session)

    monkeypatch.setattr(checks, "lock_file_mutation_admission", edit_before_lock)
    async with factory.begin() as session:
        (row,) = await checks.preview(session)
        with pytest.raises(ValueError, match="file changed"):
            await checks.apply(session, 42, [row.confirmation(42)])
        assert (await session.get(LibraryFile, a.fid)).file_hash is None


@pytest.mark.parametrize("change", ["detached", "duplicate", "wrong_issue", "wrong_size", "review"])
async def test_unproven_history_never_supplies_checksums(identity_probe_db, tmp_path, change):
    _, factory, _ = identity_probe_db
    a = await _historical(factory, tmp_path)
    async with factory.begin() as session:
        row = await session.scalar(select(LibraryConversion))
        if change == "detached":
            row.library_file_id = None
        elif change == "duplicate":
            session.add(
                LibraryConversion(
                    operation_id=str(uuid4()),
                    library_file_id=a.fid,
                    plan_json=row.plan_json,
                    state="complete",
                    active=False,
                )
            )
        elif change == "review":
            row.state, row.active = "review", True
        else:
            if change == "wrong_issue":
                a.plan["binding"]["issue_id"] += 1
            else:
                a.plan["output"]["fingerprint"][2] += 1
            row.plan_json = json.dumps(a.plan)
    async with factory() as session:
        assert await current_digest(session, await session.get(LibraryFile, a.fid)) is None
        assert not await checks.preview(session)
