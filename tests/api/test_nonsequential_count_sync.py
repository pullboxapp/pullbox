"""A high designation is not a count, but neither is it permission to shrink one."""

import hashlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.core.library_file_ownership import build_managed_placement_signature
from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.import_job import ImportedFile, ImportedSeries, ImportJobAction
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.publisher import Publisher
from pullbox.models.series import IssueCatalogState
from pullbox.services import issue_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_catalog_checkpoints import save_full_catalog_checkpoint
from pullbox.services.metadata_sync import inspect_issue_sync
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_legacy_catalog_count_sync import legacy_copy
from tests.api.test_series_metadata_propagation import queue as queue

pytest_plugins = ["conftest_security"]


async def _origin(session, iid, source=None):
    parent = (await issue_editor_state(session, iid)).series
    snapshot = parent.baseline
    origins = tuple(
        o.model_copy(update={"derivation": None, "source": source})
        if o.field == "issue_count"
        else o
        for o in snapshot.origins
    )
    await save_metadata_baselines(
        session,
        [
            MetadataBaselineWrite(
                parent.local_id,
                snapshot.model_copy(update={"origins": origins}),
                parent.baseline_revision,
            )
        ],
    )


@asynccontextmanager
async def gap_copy(
    factory,
    tmp_path,
    *,
    paired=True,
    number=100,
    publisher="Image",
    format_name="Series",
    other_count=None,
    old_count=100,
):
    async with legacy_copy(factory, tmp_path) as (path, sid, iid):
        with ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", b"page bytes")
            ci_format = f"<Format>{format_name}</Format>" if paired else ""
            archive.writestr(
                "ComicInfo.xml",
                f"<ComicInfo><Series>Example</Series><Number>{number}</Number>"
                f"<Count>{old_count}</Count><Publisher>Image</Publisher>{ci_format}</ComicInfo>",
            )
            if paired:
                total = "" if other_count is None else f"<IssueCount>{other_count}</IssueCount>"
                archive.writestr(
                    "MetronInfo.xml",
                    "<MetronInfo><Series><Name>Example</Name><Format>Single Issue</Format>"
                    f"{total}</Series><Number>{number}</Number>"
                    f"<Publisher><Name>{publisher}</Name></Publisher></MetronInfo>",
                )
        async with factory.begin() as session:
            series = await session.get(Series, sid)
            series.publisher = Publisher(name="Image")
            issue = await session.get(Issue, iid)
            issue.issue_number = number
            issue.issue_number_text = str(number)
            sig = build_managed_placement_signature(path)
            file = await session.scalar(select(LibraryFile))
            file.file_size = sig["size"]
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            file.source_signature = sig
            file.naming_snapshot = {
                **file.naming_snapshot,
                "issue": {**file.naming_snapshot["issue"], "issue_number_text": str(number)},
            }
            action = await session.scalar(select(ImportJobAction))
            action.payload = {**action.payload, "destination_signature": sig}
            group = await session.scalar(select(ImportedSeries))
            group.files_imported = 2
            imported = await session.scalar(select(ImportedFile))
            imported.issue_number_raw = str(number)
            imported.parsed_issue_number = number
            imported.diagnostics = {**imported.diagnostics, "target_issue_number": number}
            sibling = await session.scalar(select(Issue).where(Issue.id != iid))
            sibling.issue_number = 1 if number == 100 else 100
            sibling.issue_number_text = str(sibling.issue_number)
            sibling.comicvine_id = 401
            session.add(
                IssueExternalIdentity(
                    issue_id=sibling.id,
                    identity_namespace="comicvine",
                    external_id="401",
                    verification_state="verified",
                    evidence_kind="legacy_backfill",
                )
            )
            session.add(
                ImportedFile(
                    import_job_id=group.import_job_id,
                    import_series_id=group.id,
                    file_format="cbz",
                    file_name="sibling.cbz",
                    file_path="/incoming/sibling.cbz",
                    status="IMPORTED",
                    matched_issue_id=sibling.id,
                    issue_number_raw=sibling.issue_number_text,
                    parsed_issue_number=sibling.issue_number,
                    match_method="import_reconcile_provisional_issue",
                    diagnostics={
                        "kind": "provider_missing_issue_placeholder",
                        "target_issue_number": sibling.issue_number,
                    },
                )
            )
            await session.flush()
            await _origin(session, iid)
        yield path, sid, iid


@pytest.mark.parametrize(("number", "paired"), [(2, False), (4, True), (100, True)])
async def test_exact_legacy_gap_normalizes_only_count_and_equivalent_format(
    sec_db, tmp_path, refresh, number, paired
):
    async with gap_copy(sec_db, tmp_path, number=number, paired=paired) as (path, sid, iid):
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert not opened.preview.conflicts
            assert opened.previous_catalog_count == 100
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Number") == mi.findtext("Number") == str(number)
            assert ci.findtext("Count") == mi.findtext("Series/IssueCount") == "2"
            assert ci.findtext("Format") == mi.findtext("Series/Format") == "Single Issue"
        done = path.stat().st_mtime_ns, path.read_bytes()
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert done == (path.stat().st_mtime_ns, path.read_bytes())


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"publisher": "Imagej"}, "series.publisher"),
        ({"format_name": "Limited Series"}, "series.series_type"),
        ({"other_count": 7}, "series.issue_count"),
        ({"other_count": 100}, "series.issue_count"),
    ],
)
async def test_genuine_disagreements_prevent_automatic_writes(
    sec_db, tmp_path, refresh, kwargs, field
):
    async with gap_copy(sec_db, tmp_path, **kwargs) as (path, sid, iid):
        old = path.read_bytes(), path.stat().st_mtime_ns
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert [c.key for c in opened.preview.conflicts] == [field]
        report = await refresh(sid)
        assert report["counts"] == {"attention": 1}, report
        assert old == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize(
    "case",
    [
        "other_number",
        "different_cohort",
        "unknown_id",
        "relinked",
        "partial",
        "changed_hash",
        "provider_total",
        "renumbered",
        "different_target",
    ],
)
async def test_unproven_reduction_still_requires_review(sec_db, tmp_path, refresh, case):
    async with gap_copy(
        sec_db, tmp_path, number=2, paired=False, old_count=99 if case == "other_number" else 100
    ) as (path, sid, iid):
        async with sec_db.begin() as session:
            high = await session.scalar(
                select(ImportedFile).where(ImportedFile.issue_number_raw == "100")
            )
            if case == "different_cohort":
                await session.delete(high)
            if case == "unknown_id":
                (await session.get(Issue, high.matched_issue_id)).comicvine_id = None
            if case == "relinked":
                claim = await session.scalar(
                    select(IssueExternalIdentity).where(
                        IssueExternalIdentity.issue_id == high.matched_issue_id,
                        IssueExternalIdentity.identity_namespace == "comicvine",
                    )
                )
                claim.external_id = "402"
                claim.revision += 1
                (await session.get(Issue, high.matched_issue_id)).comicvine_id = 402
            if case == "partial":
                (await session.get(Series, sid)).issue_catalog_state = IssueCatalogState.PARTIAL
            if case == "changed_hash":
                file = await session.scalar(select(LibraryFile))
                action = await session.scalar(select(ImportJobAction))
                file.source_signature = dict(
                    file.source_signature, content_digest=hashlib.sha256(b"other").hexdigest()
                )
                action.payload = dict(action.payload, destination_signature=file.source_signature)
            if case == "provider_total":
                (await session.get(ImportedSeries, high.import_series_id)).cv_issue_count = 100
            if case == "renumbered":
                (await session.get(Issue, high.matched_issue_id)).issue_number_text = "100A"
            if case == "different_target":
                high.diagnostics = dict(high.diagnostics, target_issue_number=7)
        old = path.read_bytes(), path.stat().st_mtime_ns
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert [c.key for c in opened.preview.conflicts] == ["series.issue_count"]
        assert (await refresh(sid))["counts"] == {"attention": 1}
        assert old == (path.read_bytes(), path.stat().st_mtime_ns)


async def test_reduction_is_rechecked_after_staging(sec_db, tmp_path, refresh, monkeypatch):
    async with gap_copy(sec_db, tmp_path) as (path, sid, _):
        old = path.read_bytes(), path.stat().st_mtime_ns
        publish = issue_file_metadata.publish_archive_publication
        reached = False

        async def remove_evidence(session, operation):
            nonlocal reached
            async with sec_db.begin() as writer:
                group = await writer.scalar(select(ImportedSeries))
                group.cv_issue_count = 100
            reached = True
            return await publish(session, operation)

        monkeypatch.setattr(issue_file_metadata, "publish_archive_publication", remove_evidence)
        report = await refresh(sid)
        assert reached
        assert report["counts"] == {"attention": 1}, report
        assert old == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize("current", [True, False])
async def test_advisory_total_only_accepted_with_matching_full_catalog(sec_db, tmp_path, current):
    async with legacy_copy(sec_db, tmp_path) as (_, sid, iid):
        async with sec_db.begin() as session:
            source = MetadataSource.COMICVINE_API
            await _origin(session, iid, source)
            sibling = await session.scalar(select(Issue).where(Issue.id != iid))
            sibling.comicvine_id = 401
            session.add(
                IssueExternalIdentity(
                    issue_id=sibling.id,
                    identity_namespace="comicvine",
                    external_id="401",
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
            )
            config = MetadataSourceConfig(source=source.value, enabled=True, priority=1, revision=1)
            session.add(config)
            await session.flush()
            await save_full_catalog_checkpoint(
                session,
                sid,
                source=source,
                source_revision=1,
                identity_revision=1,
                external_id="300",
                started_at=datetime.now(UTC),
                source_updated_at=None,
            )
            if not current:
                config.revision = 2
        async with sec_db() as session:
            result = await inspect_issue_sync(session, iid)
            assert result.previous_catalog_count == (1 if current else None)
            assert bool(result.preview.conflicts) != current
