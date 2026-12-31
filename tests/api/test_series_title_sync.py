"""Managed title punctuation must never substitute for issue identity."""

import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.models import LibraryFile, Series
from pullbox.models.import_job import ImportJobAction
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.models.publisher import Publisher
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.schemas.metadata_snapshot import FieldOrigin, field_domain
from pullbox.schemas.series_metadata_editor import SeriesMetadataEditorReview
from pullbox.services import issue_file_metadata
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_credits import write_issue_credits
from pullbox.services.metadata_sync import inspect_issue_sync, pair_review_reason
from pullbox.services.series_metadata_editor import prepare_series_editor, save_series_editor
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_legacy_catalog_count_sync import legacy_copy
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress

pytest_plugins = ["conftest_security"]

SERIES = "[cv_vol_id:300]"
EXACT = SERIES + " [cv_issue_id:400]"


@asynccontextmanager
async def titled_copy(
    factory,
    tmp_path,
    old="Briar - Night's Terror",
    current="Briar: Night's Terror",
    notes=SERIES,
    credits="",
):
    xml = f"<Series>{old}</Series><Notes>{notes}</Notes><Volume>1992</Volume>{credits}"
    async with legacy_copy(factory, tmp_path, count=2, credits=xml) as (path, sid, iid):
        async with factory.begin() as session:
            (await session.get(Series, sid)).title = current
            file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
            naming = file.naming_snapshot
            file.naming_snapshot = {**naming, "series": dict(naming["series"], title=old)}
        yield path, sid, iid


@pytest.mark.parametrize("locked", [False, True])
async def test_import_title_proof_also_verifies_publisher_alias(sec_db, tmp_path, refresh, locked):
    async with titled_copy(sec_db, tmp_path, credits="<Publisher>Boom! Studios</Publisher>") as (
        path,
        sid,
        iid,
    ):
        async with sec_db.begin() as session:
            publisher = Publisher(name="BOOM! Studios")
            session.add(publisher)
            await session.flush()
            (await session.get(Series, sid)).publisher_id = publisher.id
            parent = (await issue_editor_state(session, iid)).series
            baseline = parent.baseline
            origin = FieldOrigin(
                field="publisher",
                domain=field_domain(baseline.entity_kind, "publisher"),
                user_override=locked,
                observed_at=datetime.now(UTC),
            )
            updated = baseline.model_copy(
                update={
                    "values": baseline.values.model_copy(update={"publisher": publisher.name}),
                    "origins": (*baseline.origins, origin),
                }
            )
            await save_metadata_baselines(
                session, [MetadataBaselineWrite(sid, updated, parent.baseline_revision)]
            )
        before = path.read_bytes()
        async with sec_db() as session:
            result = await inspect_issue_sync(session, iid)
            assert result.title_from_import
            assert {c.key for c in result.preview.conflicts if not c.selected} == (
                {"series.publisher"} if locked else set()
            )
        report = await refresh(sid)
        if locked:
            assert report["counts"] == {"attention": 1}
            assert path.read_bytes() == before
            return
        assert report["counts"] == {"written": 1}, report
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Series") == "Briar: Night's Terror"
            assert ci.findtext("Publisher") == "BOOM! Studios"
            assert archive.read("page.jpg") == b"page bytes"
        assert (await refresh(sid))["counts"] == {"current": 1}


@pytest.mark.parametrize(
    "old,current,notes",
    [
        ("Briar - Night's Terror", "Briar: Night's Terror", SERIES),
        ("Alien - Facehugger", "Alien: Facehugger", EXACT),
        ("DC K.O", "DC K.O.", EXACT),
    ],
)
async def test_verified_title_sync_is_repeatable(sec_db, tmp_path, refresh, old, current, notes):
    async with titled_copy(sec_db, tmp_path, old, current, notes) as (path, sid, iid):
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert not opened.preview.conflicts
            assert not pair_review_reason(opened)
        assert path.read_bytes() == before
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Series") == current
            assert ci.findtext("Volume") == "1992"
            assert "[cv_issue_id:400]" in ci.findtext("Notes")
            assert fromstring(archive.read("MetronInfo.xml")).findtext("Series/Name") == current
        done = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert done == (path.read_bytes(), path.stat().st_mtime_ns)


@pytest.mark.parametrize(
    "old,current,notes",
    [
        ("Super Human Resources - Volume", "Super Human Resources", EXACT),
        ("Black, White", "Marvel: Black, White", EXACT),
        ("X-Men", "X Men", EXACT),
        ("Batman", "Batman.", EXACT),
        ("DC K.O", "DC K.O.", ""),
        ("Briar - Night's Terror", "Briar: Night's Terror", ""),
    ],
)
async def test_other_titles_stay_for_review(sec_db, tmp_path, refresh, old, current, notes):
    async with titled_copy(sec_db, tmp_path, old, current, notes) as (path, sid, iid):
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert any(c.key == "series.title" for c in opened.preview.conflicts)
        assert (await refresh(sid))["counts"] == {"attention": 1}
        assert path.read_bytes() == before


@pytest.mark.parametrize("case", ["relinked", "snapshot", "changed", "wrong_issue", "wrong_parent"])
async def test_title_proof_must_be_intact(sec_db, tmp_path, refresh, case):
    notes = {"wrong_issue": SERIES + " [cv_issue_id:401]", "wrong_parent": "[cv_vol_id:301]"}
    async with titled_copy(sec_db, tmp_path, notes=notes.get(case, SERIES)) as (path, sid, iid):
        async with sec_db.begin() as session:
            if case == "relinked":
                claim = await session.scalar(
                    select(IssueExternalIdentity).where(IssueExternalIdentity.external_id == "400")
                )
                claim.revision += 1
            elif case == "snapshot":
                file = await session.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
                naming = file.naming_snapshot
                file.naming_snapshot = {**naming, "series": dict(naming["series"], title="Other")}
            elif case == "changed":
                info = path.stat()
                with ZipFile(path) as archive:
                    xml = archive.read("ComicInfo.xml")
                with ZipFile(path, "w") as archive:
                    archive.writestr("page.jpg", b"page edits")
                    archive.writestr("ComicInfo.xml", xml)
                assert path.stat().st_size == info.st_size
                os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        before = path.read_bytes()
        assert (await refresh(sid))["counts"] == {"attention": 1}
        assert path.read_bytes() == before


async def test_title_registration_rechecked_before_publish(sec_db, tmp_path, monkeypatch):
    async with titled_copy(sec_db, tmp_path) as (path, _, iid):
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await issue_file_metadata.prepare_file_metadata(
                session, iid, check_catalog_count=True
            )
            assert not pair_review_reason(opened)
        publish = issue_file_metadata.publish_archive_publication
        reached = False

        async def invalidate(session, operation):
            nonlocal reached
            async with sec_db.begin() as writer:
                action = await writer.scalar(select(ImportJobAction))
                action.payload = dict(action.payload, embedded_comicinfo_updated=False)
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


@pytest.mark.parametrize(
    "role,names",
    [
        ("Inker", "Xermanico,Javi Fernandez"),
        ("Colorist", "Matt Hollingsworth,Stipan Morian"),
        ("Editor", "Charlie Chu, Zack Soto, Desiree Wilson"),
    ],
)
async def test_sync_keeps_role_order_while_correcting_title(sec_db, tmp_path, refresh, role, names):
    async with titled_copy(
        sec_db, tmp_path, "DC K.O", "DC K.O.", EXACT, f"<{role}>{names}</{role}>"
    ) as (path, sid, _):
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Series") == "DC K.O."
            assert ci.findtext(role) == names
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert sorted(
                (c.findtext("Creator"), c.findtext("Roles/Role"))
                for c in mi.findall("Credits/Credit")
            ) == sorted((name.strip(), role) for name in names.split(","))
        done = path.read_bytes(), path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert done == (path.read_bytes(), path.stat().st_mtime_ns)


async def test_title_sync_does_not_remove_duplicate_credits(sec_db, tmp_path, refresh):
    async with titled_copy(
        sec_db, tmp_path, notes=EXACT, credits="<Inker>Lee, Smith, Lee</Inker>"
    ) as (path, sid, _):
        before = path.read_bytes()
        assert (await refresh(sid))["counts"] == {"attention": 1}
        assert path.read_bytes() == before


async def test_sync_keeps_different_roles_for_review(sec_db, tmp_path, refresh):
    async with titled_copy(sec_db, tmp_path, notes=EXACT, credits="<Inker>Lee, Smith</Inker>") as (
        path,
        sid,
        iid,
    ):
        async with sec_db.begin() as session:
            await write_issue_credits(
                session,
                {
                    iid: (
                        MetadataCredit(name="Lee", role="inker"),
                        MetadataCredit(name="Smith", role="writer"),
                    )
                },
            )
        before = path.read_bytes()
        async with sec_db() as session:
            opened = await inspect_issue_sync(session, iid)
            assert [c.key for c in opened.preview.conflicts] == ["issue.credits"]
        assert (await refresh(sid))["counts"] == {"attention": 1}
        assert path.read_bytes() == before


async def test_protected_title_never_uses_import_proof(sec_db, tmp_path, refresh):
    async with titled_copy(sec_db, tmp_path) as (path, sid, iid):
        edit = SeriesMetadataEditorReview.model_validate(
            {
                "mode": "library_only",
                "edits": {
                    "title": {
                        "action": "set",
                        "value": "Briar: Night's Terror",
                        "protect_from_refresh": True,
                    }
                },
            }
        )
        async with sec_db() as session:
            key = (await prepare_series_editor(session, sid, edit)).preview.review_key
            await save_series_editor(session, sid, edit, key)
            await session.commit()
            opened = await inspect_issue_sync(session, iid)
            assert any(c.key == "series.title" for c in opened.preview.conflicts)
        before = path.read_bytes()
        assert (await refresh(sid))["counts"] == {"attention": 1}
        assert path.read_bytes() == before


async def test_refresh_normalizes_an_identified_pair_without_changing_the_issue(
    sec_db, tmp_path, refresh
):
    async with titled_copy(
        sec_db, tmp_path, "Briar - Night's Terror", "Briar - Night's Terror", EXACT
    ) as (path, sid, _):
        assert (await refresh(sid))["counts"] == {"written": 1}
        async with sec_db.begin() as session:
            (await session.get(Series, sid)).title = "Briar: Night's Terror"
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            assert (
                fromstring(archive.read("ComicInfo.xml")).findtext("Series")
                == "Briar: Night's Terror"
            )
            assert (
                fromstring(archive.read("MetronInfo.xml")).findtext("Series/Name")
                == "Briar: Night's Terror"
            )
            assert archive.read("page.jpg") == b"page bytes"
        assert (await refresh(sid))["counts"] == {"current": 1}
