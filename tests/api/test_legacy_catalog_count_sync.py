"""A managed import can prove ownership of an older ComicInfo count."""

import hashlib
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.core.issue_numbers import parse_issue_number_text
from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.config import SystemConfig
from pullbox.models.import_job import ImportedFile, ImportedSeries, ImportJob, ImportJobAction
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueIdentityEvent,
    SeriesExternalIdentity,
)
from pullbox.models.series import IssueCatalogState
from pullbox.services import issue_file_metadata
from pullbox.services.archive_metadata_preservation import ArchiveMetadataRenderError
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.import_file_edit_history import EDIT_KEY
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_series_refresh import _with_derived
from pullbox.services.metadata_sync import inspect_issue_sync
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress

pytest_plugins = ["conftest_security"]


@asynccontextmanager
async def legacy_copy(
    factory,
    tmp_path,
    *,
    provisional=True,
    count=1,
    paired=False,
    credits="",
    number="50-X",
    metron_series=None,
    metron_xml=None,
    metron_ids=True,
    registered_only=False,
):
    async with prepared(factory, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        fid = plan.target.binding.library_file_id
        old_id = None if provisional else 400
        with ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", b"page bytes")
            archive.writestr(
                "ComicInfo.xml",
                f"<ComicInfo><Number>{number}</Number><Count>{count}</Count>{credits}</ComicInfo>",
            )
            if metron_xml is not None:
                archive.writestr("MetronInfo.xml", metron_xml)
            elif metron_series is not None:
                ids = '<IDS><ID source="Metron" primary="true">42</ID></IDS>' if metron_ids else ""
                parent = ' id="12"' if metron_ids else ""
                archive.writestr(
                    "MetronInfo.xml",
                    f"<MetronInfo>{ids}<Series{parent}><Name>Example</Name>{metron_series}"
                    f"</Series><Number>{number}</Number></MetronInfo>",
                )
            elif paired:
                archive.writestr(
                    "MetronInfo.xml",
                    "<MetronInfo><Series><Name>Example</Name><IssueCount>1</IssueCount>"
                    f"</Series><Number>{number}</Number></MetronInfo>",
                )
        signature = build_managed_placement_signature(path)
        async with factory.begin() as session:
            file = await session.get(LibraryFile, fid)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            file.source_signature = signature
            file.naming_snapshot = {
                "series": {"id": sid, "comicvine_id": 300, "library_root_id": file.library_root_id},
                "issue": {"id": iid, "comicvine_id": old_id, "issue_number_text": number},
                "target_path": str(path),
            }
            series = await session.get(Series, sid)
            series.comicvine_id = 300
            series.issue_catalog_state = IssueCatalogState.COMPLETE
            series.issue_count = 2
            issue = await session.get(Issue, iid)
            issue.comicvine_id = 400
            issue.issue_number, issue.issue_number_text = parse_issue_number_text(number)
            claim = dict(
                identity_namespace="comicvine",
                verification_state="verified",
                evidence_kind="legacy_backfill",
            )
            session.add(SeriesExternalIdentity(series_id=sid, external_id="300", **claim))
            session.add(IssueExternalIdentity(issue_id=iid, external_id="400", **claim))
            session.add(
                IssueIdentityEvent(
                    issue_id=iid,
                    external_id="400",
                    event_key="a" * 64,
                    request_fingerprint="b" * 64,
                    request_json="{}",
                    **claim,
                )
            )
            sibling = Issue(series_id=sid, issue_number=51, issue_number_text="51")
            job = ImportJob(
                source_path="/incoming",
                source_type="FILESYSTEM",
                status="COMPLETED",
                update_embedded_comicinfo_from_match=True,
            )
            session.add_all(
                [
                    sibling,
                    job,
                    SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"),
                ]
            )
            await session.flush()
            session.add(
                IssueExternalIdentity(
                    issue_id=sibling.id,
                    identity_namespace="metron",
                    external_id="43",
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
            )
            group = ImportedSeries(
                import_job_id=job.id,
                series_id=sid,
                status="IMPORTED",
                raw_series_name="Example",
                cv_id=300,
            )
            session.add(group)
            await session.flush()
            imported = ImportedFile(
                import_job_id=job.id,
                import_series_id=group.id,
                file_format="cbz",
                file_path="/incoming/example.cbz",
                file_name=path.name,
                status="IMPORTED",
                issue_number_raw=number,
                matched_issue_id=iid,
                library_file_id=fid,
                matched_issue_cv_id=old_id,
                comicvine_issue_id=old_id,
                match_method="import_reconcile_provisional_issue"
                if provisional
                else "comicvine_id",
                diagnostics={"kind": "provider_missing_issue_placeholder"}
                if provisional
                else {
                    "comicinfo_enrichment": {
                        "status": "complete",
                        "issue_id": iid,
                        "issue_cv_id": 400,
                        "library_file_id": fid,
                    }
                },
            )
            if not registered_only:
                session.add(imported)
                await session.flush()
                session.add(
                    ImportJobAction(
                        import_job_id=job.id,
                        sequence_no=1,
                        phase="import",
                        action_type="library_file_registered",
                        payload={
                            "library_file_id": fid,
                            "imported_file_id": imported.id,
                            "destination_signature": signature,
                            "destination_path": str(path),
                            "storage_mode": "managed",
                            "transfer_method": "copy",
                            "converted": False,
                            "embedded_comicinfo_updated": True,
                            "embedded_comicinfo_enrichment_deferred": not provisional,
                        },
                    )
                )
            await session.flush()
            parent = (await issue_editor_state(session, iid)).series
            baseline = plan.series.model_copy(update={"identities": parent.identities})
            snapshot = _with_derived(baseline, "issue_count", 2, datetime.now(UTC))
            await save_metadata_baselines(session, [MetadataBaselineWrite(sid, snapshot)])
        yield path, sid, iid


@pytest.mark.parametrize(
    "case",
    [
        "paired",
        "comicinfo",
        "omitted",
        "different_counts",
        "decrease",
        "wrong_hash",
        "no_hash",
        "registered_signature",
        "different_path",
        "series_only",
        "issue_only",
        "different_member",
        "incomplete",
    ],
)
async def test_registered_count_growth_requires_intact_identity_and_checksum(
    sec_db, tmp_path, refresh, case
):
    old = 3 if case == "decrease" else 1
    second = 3 if case == "different_counts" else old
    metron = f"<IssueCount>{second}</IssueCount>"
    markers = "[cv_vol_id:300] [cv_issue_id:400]"
    if case == "series_only":
        markers = "[cv_vol_id:300]"
    if case == "issue_only":
        markers = "[cv_issue_id:400]"
    async with legacy_copy(
        sec_db,
        tmp_path,
        count=old,
        credits=f"<Series>Example</Series><Notes>{markers}</Notes>",
        metron_series={"comicinfo": None, "omitted": ""}.get(case, metron),
        metron_ids=False,
        registered_only=case in {"registered_signature", "different_path", "no_hash"},
    ) as (path, sid, iid):
        before = path.read_bytes()
        async with sec_db.begin() as session:
            file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
            # No legacy import checksum or paired publication receipt.
            file.source_signature = {}
            file.file_hash = hashlib.sha256(before).hexdigest()
            if case == "wrong_hash":
                file.file_hash = "a" * 64
            elif case == "no_hash":
                file.file_hash = None
            elif case in {"registered_signature", "different_path"}:
                file.source_signature = {
                    "schema_version": 1,
                    "resolved_path": str(
                        path if case == "registered_signature" else tmp_path / "other.cbz"
                    ),
                    "size": path.stat().st_size,
                    "mtime_ns": path.stat().st_mtime_ns,
                    "content_digest_algorithm": "sha256",
                    "content_digest": file.file_hash,
                }
                file.file_hash = None
            elif case == "different_member":
                file.naming_snapshot = {**file.naming_snapshot, "issue": {"id": iid + 1}}
            elif case == "incomplete":
                (await session.get(Series, sid)).issue_catalog_state = IssueCatalogState.PARTIAL
        accepted = case in {"paired", "comicinfo", "omitted", "registered_signature"}
        async with sec_db() as session:
            preview = await inspect_issue_sync(session, iid)
            assert preview.previous_catalog_count == (1 if accepted else None)
            if case in {"no_hash", "wrong_hash", "incomplete"}:
                conflict = next(
                    c for c in preview.preview.conflicts if c.key == "series.issue_count"
                )
                assert ("checksum" in conflict.note) == (case == "no_hash")
                assert not conflict.selected
                assert [o.source for o in conflict.options if o.selectable] == ["library"]
        assert path.read_bytes() == before
        report = await refresh(sid)
        if not accepted:
            assert report["counts"] == {"attention": 1}, report
            assert path.read_bytes() == before
            return
        assert report["counts"] == {"written": 1}, report
        with ZipFile(path) as archive:
            assert fromstring(archive.read("ComicInfo.xml")).findtext("Count") == "2"
            assert fromstring(archive.read("MetronInfo.xml")).findtext("Series/IssueCount") == "2"
            assert archive.read("page.jpg") == b"page bytes"
        assert (await refresh(sid))["counts"] == {"current": 1}


async def test_registered_count_rechecks_checksum_before_publication(sec_db, tmp_path, monkeypatch):
    async with legacy_copy(
        sec_db,
        tmp_path,
        credits="<Series>Example</Series><Notes>[cv_vol_id:300] [cv_issue_id:400]</Notes>",
    ) as (path, _, iid):
        before = path.read_bytes()
        async with sec_db.begin() as session:
            file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
            file.source_signature = {}
            file.file_hash = hashlib.sha256(before).hexdigest()
        async with sec_db() as session:
            opened = await issue_file_metadata.prepare_file_metadata(
                session, iid, automatic_pair=True, check_catalog_count=True
            )
            assert opened.registered_count_digest == hashlib.sha256(before).hexdigest()
            assert opened.preview.ready
        publish = issue_file_metadata.publish_archive_publication
        reached = False

        async def invalidate(session, operation):
            nonlocal reached
            async with sec_db.begin() as writer:
                registered = await writer.get(LibraryFile, opened.target.binding.library_file_id)
                registered.file_hash = None
            reached = True
            return await publish(session, operation)

        monkeypatch.setattr(issue_file_metadata, "publish_archive_publication", invalidate)
        with pytest.raises(ArchivePublicationError, match="approval_changed"):
            await issue_file_metadata.write_file_metadata(
                sec_db,
                iid,
                opened.preview.review_key,
                uuid4(),
                limit=1000000,
                automatic_pair=True,
                check_control=no_control,
                progress=no_progress,
            )
        assert reached
        assert path.read_bytes() == before


@pytest.mark.parametrize("provisional", [True, False])
async def test_verified_import_advances_count_when_metron_omits_it(
    sec_db, tmp_path, refresh, provisional
):
    async with legacy_copy(sec_db, tmp_path, provisional=provisional, metron_series="") as (
        path,
        sid,
        iid,
    ):
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert opened.previous_catalog_count == 1
            assert not opened.preview.conflicts
            pair = await issue_file_metadata.prepare_file_metadata(
                session, iid, check_catalog_count=True, automatic_pair=True
            )
            assert pair.previous_catalog_count == 1 and pair.preview.ready
            from pullbox.services.series_metadata_propagation_rendering import REFRESH_FIELDS

            projection = await issue_file_metadata.prepare_file_metadata(
                session, iid, propagation_fields=REFRESH_FIELDS, check_catalog_count=True
            )
            assert projection.preview.file_page_count == 1
        assert path.read_bytes() == before
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Count") == mi.findtext("Series/IssueCount") == "2"
            assert ci.findtext("PageCount") == mi.findtext("PageCount") == "1"
            assert mi.findtext("IDS/ID") == "42" and mi.find("Series").get("id") == "12"
            assert archive.read("page.jpg") == b"page bytes"
        assert (await refresh(sid))["counts"] == {"current": 1}


@pytest.mark.parametrize(
    "case", ["different", "same", "empty", "unverified", "modified", "partial"]
)
async def test_missing_metron_count_requires_exact_import_and_verified_pair(sec_db, tmp_path, case):
    count = {
        "different": "<IssueCount>3</IssueCount>",
        "same": "<IssueCount>1</IssueCount>",
        "empty": "<IssueCount/>",
    }.get(case, "")
    async with legacy_copy(
        sec_db, tmp_path, metron_series=count, metron_ids=case != "unverified"
    ) as (path, sid, iid):
        if case == "modified":
            info = path.stat()
            with ZipFile(path) as source:
                docs = {name: source.read(name) for name in source.namelist()}
            with ZipFile(path, "w") as output:
                for name, payload in docs.items():
                    output.writestr(name, b"page edits" if name == "page.jpg" else payload)
            assert path.stat().st_size == info.st_size
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        if case == "partial":
            async with sec_db.begin() as session:
                (await session.get(Series, sid)).issue_catalog_state = IssueCatalogState.PARTIAL
        async with sec_db() as session:
            if case == "empty":
                with pytest.raises(ArchiveMetadataRenderError, match="invalid_input"):
                    await inspect_issue_sync(session, iid)
                return
            result = await inspect_issue_sync(session, iid)
            assert result.previous_catalog_count is None
            assert "series.issue_count" in {c.key for c in result.preview.conflicts}


@pytest.mark.parametrize("provisional", [True, False])
async def test_verified_legacy_copy_advances_count_once(sec_db, tmp_path, refresh, provisional):
    async with legacy_copy(sec_db, tmp_path, provisional=provisional) as (path, sid, iid):
        async with sec_db() as session:
            result = await inspect_issue_sync(session, iid)
            assert not result.preview.conflicts
            assert result.previous_catalog_count == 1
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        async with sec_db() as session:
            imported = await session.scalar(select(ImportedFile))
            assert imported.diagnostics[EDIT_KEY]["library_file_id"] == imported.library_file_id
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            assert fromstring(archive.read("ComicInfo.xml")).findtext("Count") == "2"
            assert fromstring(archive.read("MetronInfo.xml")).findtext("Series/IssueCount") == "2"
        done = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert done == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize(
    "case",
    [
        "content",
        "registration",
        "relinked",
        "renumbered",
        "incomplete",
        "not_written",
        "pending",
        "duplicate",
        "higher",
        "paired",
        "edited",
        "converted",
    ],
)
async def test_legacy_copy_with_uncertain_history_keeps_review(sec_db, tmp_path, refresh, case):
    async with legacy_copy(
        sec_db,
        tmp_path,
        provisional=case != "pending",
        count=3 if case == "higher" else 1,
        paired=case == "paired",
    ) as (path, sid, iid):
        async with sec_db.begin() as session:
            action = await session.scalar(select(ImportJobAction))
            imported = await session.scalar(select(ImportedFile))
            if case == "content":
                info = path.stat()
                with ZipFile(path) as source:
                    xml = source.read("ComicInfo.xml")
                with ZipFile(path, "w") as archive:
                    archive.writestr("page.jpg", b"page edits")
                    archive.writestr("ComicInfo.xml", xml)
                assert path.stat().st_size == info.st_size
                os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
            elif case == "registration":
                action.payload = dict(action.payload, imported_file_id=999)
            elif case == "relinked":
                (await session.scalar(select(IssueIdentityEvent))).external_id = "401"
            elif case == "renumbered":
                imported.issue_number_raw = "49"
            elif case == "incomplete":
                (await session.get(Series, sid)).issue_catalog_state = IssueCatalogState.PARTIAL
            elif case == "not_written":
                action.payload = dict(action.payload, embedded_comicinfo_updated=False)
            elif case == "converted":
                action.payload = dict(action.payload, converted=True)
            elif case == "pending":
                imported.diagnostics = {"comicinfo_enrichment": {"status": "pending"}}
            elif case == "edited":
                imported.diagnostics = {**imported.diagnostics, EDIT_KEY: {"schema_version": 1}}
            elif case == "duplicate":
                session.add(
                    ImportJobAction(
                        import_job_id=action.import_job_id,
                        sequence_no=2,
                        phase="import",
                        action_type=action.action_type,
                        payload=action.payload,
                    )
                )
        before = path.read_bytes(), path.stat().st_mtime_ns
        async with sec_db() as session:
            result = await inspect_issue_sync(session, iid)
            assert any(c.key == "series.issue_count" for c in result.preview.conflicts)
        assert (await refresh(sid))["counts"] == {"attention": 1}
        assert before == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize(
    "case", ["intact", "lost", "different_count", "replaced", "different_hash"]
)
async def test_deferred_count_proof_is_separate_from_rollback(sec_db, tmp_path, refresh, case):
    from tests.integration.metadata_identity.test_import_metadata_enrichment import import_service

    async with legacy_copy(sec_db, tmp_path, provisional=False) as (path, sid, iid):
        original = build_managed_placement_signature(path)
        async with sec_db.begin() as session:
            imported = await session.scalar(select(ImportedFile))
            details = imported.diagnostics["comicinfo_enrichment"]
            imported.diagnostics = {"comicinfo_enrichment": {**details, "status": "pending"}}
        service = import_service()
        service._build_comicinfo_payload_for_issue.return_value = {
            "Number": "50-X",
            "Count": 1,
            "Series": "Example",
        }
        await service.recover_pending_comicinfo_enrichment(sec_db)
        current = build_managed_placement_signature(path)
        assert original["content_digest"] != current["content_digest"]
        async with sec_db.begin() as session:
            imported = await session.scalar(select(ImportedFile))
            file = await session.get(LibraryFile, imported.library_file_id)
            registration = await session.scalar(select(ImportJobAction))
            assert (
                registration.payload["destination_signature"] == file.source_signature == original
            )
            details = dict(imported.diagnostics["comicinfo_enrichment"])
            assert details["status"] == "complete"
            assert details["output_signature"] == current
            assert file.file_hash == current["content_digest"]
            assert details["output_count"] == 1
            if case == "lost":
                del details["output_signature"]
            elif case == "different_count":
                details["output_count"] = 9
            elif case == "different_hash":
                file.file_hash = original["content_digest"]
            elif case == "replaced":
                stat = path.stat()
                with ZipFile(path) as archive:
                    xml = archive.read("ComicInfo.xml")
                with ZipFile(path, "w") as archive:
                    archive.writestr("page.jpg", b"page edits")
                    archive.writestr("ComicInfo.xml", xml, compress_type=ZIP_DEFLATED)
                assert path.stat().st_size == stat.st_size
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            imported.diagnostics = {"comicinfo_enrichment": details}
        before = path.read_bytes()
        async with sec_db() as session:
            result = await inspect_issue_sync(session, iid)
            assert result.previous_catalog_count == (1 if case == "intact" else None)
        if case == "intact":
            assert (await refresh(sid))["counts"] == {"written": 1}
            with ZipFile(path) as archive:
                assert fromstring(archive.read("ComicInfo.xml")).findtext("Count") == "2"
                assert archive.read("page.jpg") == b"page bytes"
        else:
            assert (await refresh(sid))["counts"] == {"attention": 1}
            assert path.read_bytes() == before


async def test_registration_rechecked_before_replacement(sec_db, tmp_path, monkeypatch):
    async with legacy_copy(sec_db, tmp_path) as (path, _, iid):
        before = path.read_bytes(), path.stat().st_mtime_ns
        async with sec_db() as session:
            result = await issue_file_metadata.prepare_file_metadata(
                session, iid, check_catalog_count=True
            )
        assert result.previous_catalog_count == 1
        publish = issue_file_metadata.publish_archive_publication
        reached = False

        async def invalidate_after_staging(session, operation):
            nonlocal reached
            async with sec_db.begin() as writer:
                action = await writer.scalar(select(ImportJobAction))
                action.payload = dict(action.payload, embedded_comicinfo_updated=False)
            reached = True
            return await publish(session, operation)

        monkeypatch.setattr(
            issue_file_metadata, "publish_archive_publication", invalidate_after_staging
        )
        with pytest.raises(ArchivePublicationError, match="approval_changed"):
            await issue_file_metadata.write_file_metadata(
                sec_db,
                iid,
                result.preview.review_key,
                uuid4(),
                limit=1000000,
                automatic_pair=True,
                check_control=no_control,
                progress=no_progress,
            )
        assert reached
        assert before == (path.read_bytes(), path.stat().st_mtime_ns)
