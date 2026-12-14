"""Managed sync can repair a misplaced issue note or a missing rating, not a conflict."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.config import SystemConfig
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.services import editor_observations
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_metadata_editor import issue_library_revision
from pullbox.services.metadata_sync import inspect_issue_sync, pair_review_reason
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_gcd_local import activate, gcd_dump
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.unit.test_metadata_source_reads import issue_row

pytest_plugins = ["conftest_security"]

NOTE = "On-sale date from DC Releases #29."
SUMMARY = "A library synopsis.\n\nThe second paragraph."


async def setup_file(client, factory, path, staged, plan, *, rating=None, case="match"):
    catalog = gcd_dump(path.parent.parent / "local.db")
    with closing(sqlite3.connect(catalog)) as db, db:
        db.execute("ALTER TABLE gcd_issue ADD COLUMN rating TEXT")
        db.execute(
            "UPDATE gcd_issue SET rating=?, notes=? WHERE id=12",
            (rating, NOTE if case != "different" else "Another note."),
        )
        if case == "wrong_number":
            db.execute("UPDATE gcd_issue SET number='51' WHERE id=12")
    assert (await activate(client, catalog)).status_code == 200
    iid = plan.target.binding.metadata.issues[0].local_id
    sid = plan.target.binding.metadata.series.local_id
    with ZipFile(staged.path) as original, ZipFile(path, "w") as archive:
        archive.writestr("page.jpg", original.read("page.jpg"))
        if rating is None:
            marker = "Other prose " if case == "file_notes" else ""
            archive.writestr(
                "ComicInfo.xml",
                f"<ComicInfo><Series>Example</Series>"
                f"<Number>50-X</Number><Summary>{NOTE}</Summary>"
                f"<Notes>{marker}[cv_vol_id:300]</Notes></ComicInfo>",
            )
        else:
            for document, label in (("ComicInfo", "Mature 17+"), ("MetronInfo", "Unknown")):
                name = document + ".xml"
                if case == "other_rating" and document == "MetronInfo":
                    label = "Teen"
                end = f"</{document}>".encode()
                xml = original.read(name)
                if document == "MetronInfo" and case != "extra_id":
                    xml = xml.replace(
                        b"</IDS>", b'<ID source="Grand Comics Database">12</ID></IDS>'
                    )
                archive.writestr(
                    name, xml.replace(end, f"<AgeRating>{label}</AgeRating>".encode() + end)
                )
    async with factory.begin() as session:
        session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        claim = dict(verification_state="verified", evidence_kind="provider_result")
        session.add(
            SeriesExternalIdentity(
                series_id=sid,
                identity_namespace="gcd",
                external_id="3001" if case == "wrong_parent" else "2999",
                **claim,
            )
        )
        if case != "unlinked":
            session.add(
                IssueExternalIdentity(
                    issue_id=iid, identity_namespace="gcd", external_id="12", **claim
                )
            )
        if rating is None:
            (await session.get(Series, sid)).comicvine_id = 300
            issue = await session.get(Issue, iid)
            issue.comicvine_id = 400
            issue.description = SUMMARY
            if case in {"existing", "saved_notes"}:
                issue.notes = NOTE if case == "existing" else "My own note."
            session.add(
                SeriesExternalIdentity(
                    series_id=sid, identity_namespace="comicvine", external_id="300", **claim
                )
            )
            session.add(
                IssueExternalIdentity(
                    issue_id=iid, identity_namespace="comicvine", external_id="400", **claim
                )
            )
        file = await session.get(LibraryFile, plan.target.binding.library_file_id)
        file.file_size = path.stat().st_size
        file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    return iid, catalog


@pytest.mark.parametrize(
    ("rating", "case", "managed"),
    [
        (None, "existing", False),
        (None, "match", True),
        (None, "match", False),
        ("Rated M / Mature", "match", False),
        ("Rated M (Mature)", "match", True),
        ("", "match", False),
    ],
)
async def test_verified_sync_writes_once_preserving_prose_and_rating(
    authenticated_client, sec_db, tmp_path, rating, case, managed
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid, _ = await setup_file(
            authenticated_client, sec_db, path, staged, plan, rating=rating, case=case
        )
        before = path.read_bytes()
        async with sec_db() as session:
            first = await inspect_issue_sync(session, iid)
            assert not first.preview.conflicts
            assert first.preview.verified_repair == (
                "summary_note" if rating is None else "mature_rating"
            )
            editor = (
                ManagedIssueReview(
                    library_revision=issue_library_revision(first.target.binding.metadata),
                    file_revision=first.preview.editor_file_revision,
                    edits={},
                    sync_file=True,
                )
                if managed
                else None
            )
            pair = await prepare_file_metadata(
                session, iid, editor=editor, automatic_pair=not managed, check_catalog_count=True
            )
            assert pair.preview.ready and not pair.preview.unchanged
            if not managed:
                assert pair_review_reason(pair) is None, pair.preview.changes
        assert path.read_bytes() == before
        await write_file_metadata(
            sec_db,
            iid,
            pair.preview.review_key,
            uuid4(),
            limit=1000000,
            editor=editor,
            automatic_pair=not managed,
            check_control=no_control,
            progress=no_progress,
        )
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert archive.read("page.jpg") == b"page bytes"
        async with sec_db() as session:
            again = await inspect_issue_sync(session, iid)
            assert again.preview.unchanged and not again.preview.conflicts
            member = again.target.binding.metadata.issues[0]
            assert not member.overrides
            if rating is None:
                assert (
                    ci.findtext("Summary")
                    == mi.findtext("Summary")
                    == member.values.description
                    == SUMMARY
                )
                assert ci.findtext("Notes") == NOTE + " [cv_vol_id:300] [cv_issue_id:400]"
                assert mi.findtext("Notes") == member.values.notes == NOTE
                if case != "existing":
                    assert (
                        next(o for o in member.baseline.origins if o.field == "notes").source
                        == MetadataSource.GCD_LOCAL
                    )
            else:
                assert ci.findtext("AgeRating") == "Mature 17+"
                assert mi.findtext("AgeRating") == "Mature"
                assert member.values.content_rating.label == "Mature 17+"
                assert member.values.content_rating.normalized == "Mature"


@pytest.mark.parametrize(
    ("rating", "case"),
    [
        (None, "different"),
        (None, "file_notes"),
        (None, "saved_notes"),
        (None, "wrong_number"),
        (None, "unlinked"),
        (None, "locked"),
        ("Rated T+ (Teen Plus)", "match"),
        ("Mature", "wrong_parent"),
        ("", "other_rating"),
        ("", "locked"),
        ("", "stale"),
        ("", "teen_plus"),
    ],
)
async def test_unproven_repairs_stay_manual(authenticated_client, sec_db, tmp_path, rating, case):
    from pullbox.services.issue_library_editor import (
        issue_editor_state,
        library_read,
        save_issue_library,
    )

    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid, catalog = await setup_file(
            authenticated_client, sec_db, path, staged, plan, rating=rating, case=case
        )
        if case == "stale":
            with closing(sqlite3.connect(catalog)) as db, db:
                db.execute("UPDATE gcd_issue SET notes='Changed'")
        if case == "teen_plus":
            async with sec_db.begin() as session:
                bindings = await editor_observations.issue_bindings(
                    session, iid, plan.target.binding.metadata.series.local_id
                )
                await editor_observations.remember(
                    session,
                    bindings,
                    issue_row(
                        external_id="42", series_external_id="12", content_rating="Teen Plus"
                    ),
                    datetime.now(UTC),
                )
        if case == "locked":
            async with sec_db.begin() as session:
                key = "notes" if rating is None else "content_rating"
                revision = library_read(await issue_editor_state(session, iid)).revision
                await save_issue_library(
                    session,
                    iid,
                    ManagedIssueReview.model_validate(
                        {
                            "library_revision": revision,
                            "edits": {key: {"source": "clear", "protect": True}},
                        }
                    ),
                )
        before = path.read_bytes()
        async with sec_db() as session:
            for result in (
                await inspect_issue_sync(session, iid),
                await prepare_file_metadata(session, iid, automatic_pair=True),
            ):
                key = "issue.description" if rating is None else "xml.AgeRating"
                assert any(c.key == key and not c.fill_source for c in result.preview.conflicts)
        assert path.read_bytes() == before


async def test_auto_rating_does_not_approve_an_additional_provider_id(
    authenticated_client, sec_db, tmp_path
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid, _ = await setup_file(
            authenticated_client, sec_db, path, staged, plan, rating="", case="extra_id"
        )
        before = path.read_bytes()
        async with sec_db() as session:
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert pair.preview.ready and pair_review_reason(pair)
        assert path.read_bytes() == before


@pytest.mark.parametrize("rating", [None, "Mature"])
async def test_revalidate_offline_evidence_before_publishing(
    authenticated_client, sec_db, tmp_path, rating
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid, catalog = await setup_file(
            authenticated_client, sec_db, path, staged, plan, rating=rating
        )
        before = path.read_bytes()
        async with sec_db() as session:
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            assert pair.preview.ready and not pair_review_reason(pair)
        with closing(sqlite3.connect(catalog)) as db, db:
            db.execute("UPDATE gcd_issue SET notes='Not the citation', rating='Teen Plus'")
        with pytest.raises(ArchivePublicationError) as error:
            await write_file_metadata(
                sec_db,
                iid,
                pair.preview.review_key,
                uuid4(),
                limit=1000000,
                automatic_pair=True,
                check_control=no_control,
                progress=no_progress,
            )
        assert error.value.code in {"approval_changed", "unresolved_conflicts"}
        assert path.read_bytes() == before


@pytest.mark.parametrize("rating", [None, "Mature", "Rated T+ (Teen Plus)"])
async def test_refresh_repairs_only_verified_files(
    authenticated_client, sec_db, tmp_path, refresh, rating
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        await setup_file(authenticated_client, sec_db, path, staged, plan, rating=rating)
        before = path.read_bytes()
        sid = plan.target.binding.metadata.series.local_id
        result = await refresh(sid)
        if rating == "Rated T+ (Teen Plus)":
            assert result["counts"] == {"attention": 1}
            assert path.read_bytes() == before
            return
        assert result["counts"] == {"written": 1}, result["targets"]
        assert (await refresh(sid))["counts"] == {"current": 1}
