"""A larger catalog isn't permission to overwrite someone else's count."""

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.config import SystemConfig
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.models.series import IssueCatalogState
from pullbox.services.archive_metadata_rendering import ArchiveMetadataRenderError
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_series_refresh import _with_derived
from pullbox.services.metadata_sync import inspect_issue_sync
from pullbox.services.series_metadata_propagation_rendering import FIELDS
from pullbox.services.series_sidecar import sync_refreshed_series_sidecars
from pullbox.utilities.models import UtilityJob, UtilityJobLog
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_automatic_metadata_sync import refresh_issue as refresh_issue
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress

pytest_plugins = ["conftest_security"]


@asynccontextmanager
async def grown_catalog(factory, tmp_path, *, extra_provider=False):
    async with prepared(factory, tmp_path) as (original, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        path = original.parent / "Example" / original.name
        path.parent.mkdir()
        original.rename(path)
        async with factory.begin() as session:
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_path = str(path)
            series = await session.get(Series, sid)
            series.path = str(path.parent)
            series.library_root_id = file.library_root_id
            series.issue_count = 1
            if extra_provider:
                session.add(
                    SeriesExternalIdentity(
                        series_id=sid,
                        identity_namespace="gcd",
                        external_id="300",
                        verification_state="verified",
                        evidence_kind="user_selection",
                    )
                )
                session.add(
                    IssueExternalIdentity(
                        issue_id=iid,
                        identity_namespace="gcd",
                        external_id="301",
                        verification_state="verified",
                        evidence_kind="user_selection",
                    )
                )
            for key in ("metadata_sync_comics", "series_sidecars_on_refresh"):
                session.add(SystemConfig(key=key, value="true", value_type="bool"))
            snapshot = _with_derived(plan.series, "issue_count", 1, datetime.now(UTC))
            if extra_provider:
                await session.flush()
                parent = (await issue_editor_state(session, iid)).series
                snapshot = snapshot.model_copy(update={"identities": parent.identities})
            await save_metadata_baselines(session, [MetadataBaselineWrite(sid, snapshot)])
        async with factory() as session:
            preview = await prepare_file_metadata(session, iid)
        assert (
            await write_file_metadata(
                factory,
                iid,
                preview.preview.review_key,
                uuid4(),
                limit=1000000,
                check_control=no_control,
                progress=no_progress,
            )
            == "written"
        )
        async with factory() as session:
            report = await sync_refreshed_series_sidecars(session, sid)
            assert report.outcome == "updated"
        async with factory.begin() as session:
            state = (await issue_editor_state(session, iid)).series
            (await session.get(Series, sid)).issue_count = 2
            new = Issue(series_id=sid, issue_number=51, issue_number_text="51")
            session.add(new)
            await session.flush()
            session.add(
                IssueExternalIdentity(
                    issue_id=new.id,
                    identity_namespace="metron",
                    external_id="43",
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
            )
            updated = _with_derived(state.baseline, "issue_count", 2, datetime.now(UTC))
            await save_metadata_baselines(
                session, [MetadataBaselineWrite(sid, updated, state.baseline_revision)]
            )
        yield path, sid, iid


@pytest.mark.parametrize("action", ["series", "issue"])
async def test_verified_growth_updates_only_the_catalog_count(
    sec_db, tmp_path, refresh, refresh_issue, queue, action
):
    async with grown_catalog(sec_db, tmp_path) as (path, sid, iid):
        sidecar = path.parent / "series.json"
        original = sidecar.read_bytes()
        assert json.loads(original)["total_issues"] == 1
        async with sec_db() as session:
            result = await inspect_issue_sync(session, iid)
            assert result.preview.ready and not result.preview.conflicts
            assert {row.field for row in result.preview.changes} == {
                "ComicInfo/Count[1]",
                "MetronInfo/Series[1]/IssueCount[1]",
            }
        if action == "issue":
            assert await refresh_issue(iid) == "queued"
            await queue.dispatch_next()
            assert sidecar.read_bytes() == original
            assert await refresh_issue(iid) == "current"
        else:
            report = await refresh(sid)
            assert report["counts"] == {"written": 1}, report
            data = json.loads(sidecar.read_bytes())
            assert data["total_issues"] == data["pullbox"]["snapshot"]["values"]["issue_count"] == 2
        with ZipFile(path) as z:
            assert z.read("page.jpg") == b"page bytes"
            assert fromstring(z.read("ComicInfo.xml")).findtext("Count") == "2"
            assert fromstring(z.read("MetronInfo.xml")).findtext("Series/IssueCount") == "2"
        done = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert done == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize(
    "case",
    [
        "edited",
        "incomplete",
        "relinked",
        "unverified",
        "missing_record",
        "higher",
        "different",
        "extra_id",
    ],
)
async def test_growth_without_intact_proof_needs_review(sec_db, tmp_path, refresh, case):
    async with grown_catalog(sec_db, tmp_path) as (path, sid, iid):
        async with sec_db.begin() as session:
            if case in ("higher", "different", "extra_id"):
                with ZipFile(path) as source:
                    entries = {name: source.read(name) for name in source.namelist()}
                if case == "extra_id":
                    entries["MetronInfo.xml"] = entries["MetronInfo.xml"].replace(
                        b"</IDS>", b'<ID source="Comic Vine">12345</ID></IDS>'
                    )
                else:
                    entries["ComicInfo.xml"] = entries["ComicInfo.xml"].replace(
                        b"<Count>1</Count>", b"<Count>100</Count>"
                    )
                if case == "higher":
                    entries["MetronInfo.xml"] = entries["MetronInfo.xml"].replace(
                        b"<IssueCount>1</IssueCount>", b"<IssueCount>100</IssueCount>"
                    )
                with ZipFile(path, "w") as z:
                    for name, content in entries.items():
                        z.writestr(name, content)
                file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
                file.file_size = path.stat().st_size
                file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            elif case == "missing_record":
                record = await session.scalar(select(ArchiveMetadataPublication))
                await session.delete(record)
            elif case == "edited":
                with ZipFile(path, "a") as z:
                    z.writestr("local.txt", "independently edited")
                file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
                file.file_size = path.stat().st_size
                file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            elif case == "incomplete":
                (await session.get(Series, sid)).issue_catalog_state = IssueCatalogState.PARTIAL
            elif case == "relinked":
                link = await session.scalar(
                    select(IssueExternalIdentity).where(IssueExternalIdentity.issue_id == iid)
                )
                link.external_id = "1234"
            else:
                link = await session.scalar(
                    select(IssueExternalIdentity).where(IssueExternalIdentity.external_id == "43")
                )
                await session.delete(link)
        before = path.read_bytes(), path.stat().st_mtime_ns
        if case == "extra_id":
            async with sec_db() as session:
                with pytest.raises(ArchiveMetadataRenderError, match="unverified_identity"):
                    await prepare_file_metadata(
                        session, iid, propagation_fields=frozenset(FIELDS), check_catalog_count=True
                    )
        elif case != "relinked":
            async with sec_db() as session:
                result = await inspect_issue_sync(session, iid)
                assert any(c.key == "series.issue_count" for c in result.preview.conflicts)
        result = await refresh(sid)
        assert result["counts"] == {"attention": 1}, result
        assert before == (path.read_bytes(), path.stat().st_mtime_ns)


async def test_unproven_count_is_review_not_a_failed_job(sec_db, tmp_path, refresh):
    async with grown_catalog(sec_db, tmp_path) as (path, sid, _):
        async with sec_db.begin() as session:
            await session.delete(await session.scalar(select(ArchiveMetadataPublication)))
        before = path.read_bytes()
        await refresh(sid)
        async with sec_db() as session:
            log = (
                await session.scalars(
                    select(UtilityJobLog).where(UtilityJobLog.item_id.is_not(None))
                )
            ).one()
            job = await session.get(UtilityJob, log.job_id)
            assert job.state == "COMPLETED"
            assert json.loads(log.extra)["error_code"] == "catalog_count_review"
            assert json.loads(log.extra)["fields"] == ["series.issue_count"]
        assert path.read_bytes() == before


@pytest.mark.parametrize("case", ["intact", "lost", "edited", "relinked"])
async def test_count_proof_through_issue_unlink(
    sec_db, tmp_path, refresh, authenticated_client, case
):
    from tests.api.test_issue_unlink import unlink

    async with grown_catalog(sec_db, tmp_path, extra_provider=True) as (path, sid, iid):
        opts = {"namespace": "gcd", "external_id": "301"}
        preview = await unlink(authenticated_client, iid, **opts)
        assert preview.status_code == 200, preview.text
        result = await unlink(authenticated_client, iid, preview.json()["review_key"], **opts)
        assert result.status_code == 200, result.text
        with ZipFile(path) as source:
            assert fromstring(source.read("ComicInfo.xml")).findtext("Count") == "1"
            assert fromstring(source.read("MetronInfo.xml")).findtext("Series/IssueCount") == "1"
        async with sec_db.begin() as session:
            if case == "lost":
                first = await session.scalar(
                    select(ArchiveMetadataPublication).order_by(ArchiveMetadataPublication.id)
                )
                await session.delete(first)
            elif case == "edited":
                with ZipFile(path, "a") as z:
                    z.writestr("local.txt", "independently edited")
                file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
                file.file_size = path.stat().st_size
                file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            elif case == "relinked":
                session.add(
                    IssueExternalIdentity(
                        issue_id=iid,
                        identity_namespace="gcd",
                        external_id="302",
                        verification_state="verified",
                        evidence_kind="user_selection",
                    )
                )
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert opened.previous_catalog_count == (1 if case == "intact" else None)
        report = await refresh(sid)
        if case != "intact":
            assert report["counts"] == {"attention": 1}, report
            assert path.read_bytes() == before
            return
        assert report["counts"] == {"written": 1}, report
        with ZipFile(path) as source:
            assert fromstring(source.read("ComicInfo.xml")).findtext("Count") == "2"
            assert fromstring(source.read("MetronInfo.xml")).findtext("Series/IssueCount") == "2"
            assert b">301</ID>" not in source.read("MetronInfo.xml")
        assert (await refresh(sid))["counts"] == {"current": 1}


async def test_refresh_preserves_independently_edited_sidecar_count(sec_db, tmp_path, refresh):
    async with grown_catalog(sec_db, tmp_path) as (path, sid, _):
        sidecar = path.parent / "series.json"
        data = json.loads(sidecar.read_bytes())
        data["total_issues"] = 100
        sidecar.write_text(json.dumps(data))
        before = sidecar.read_bytes()
        await refresh(sid)
        assert sidecar.read_bytes() == before
