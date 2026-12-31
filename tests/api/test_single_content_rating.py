"""One rating choice drives both file formats, including deliberate omissions."""

from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.models import Issue, LibraryFile
from pullbox.models.config import SystemConfig
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.services.archive_metadata_publication import ArchivePublicationError
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state, library_read
from pullbox.services.metadata_sync import pair_review_reason
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_series_metadata_propagation import queue as queue
from tests.api.test_verified_issue_sync import setup_file
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress

pytest_plugins = ["conftest_security"]


@pytest.mark.parametrize(
    ("label", "comicinfo", "metroninfo", "expected"),
    [
        ("Rated T+", "", "", (None, "Teen Plus")),
        ("Explicit", "", "", (None, "Explicit")),
        ("Rated M (Mature)", "", "", ("Mature 17+", "Mature")),
        ("Mature", "Mature 17+", "Unknown", ("Mature 17+", "Mature")),
        ("Teen Plus", "", "Unknown", (None, "Teen Plus")),
        ("Teen", "", "Unknown", ("Teen", "Teen")),
        ("Teen Plus", "Mature 17+", "Unknown", None),
        ("Teen Plus", "Teen", "Teen", None),
        ("Adults Only", "", "", None),
    ],
)
async def test_issue_and_series_refresh_only_fill_safe_rating_gaps(
    sec_db, tmp_path, refresh, label, comicinfo, metroninfo, expected
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        with ZipFile(staged.path) as original, ZipFile(path, "w") as archive:
            archive.writestr("page.jpg", original.read("page.jpg"))
            for document, value in (("ComicInfo", comicinfo), ("MetronInfo", metroninfo)):
                name = document + ".xml"
                xml = original.read(name)
                if value:
                    end = f"</{document}>".encode()
                    xml = xml.replace(end, f"<AgeRating>{value}</AgeRating>".encode() + end)
                archive.writestr(name, xml)
        async with sec_db.begin() as session:
            session.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
            (await session.get(Issue, iid)).content_rating = label
            file = await session.get(LibraryFile, plan.target.binding.library_file_id)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        previous = path.read_bytes()
        async with sec_db() as session:
            pair = await prepare_file_metadata(session, iid, automatic_pair=True)
            if expected:
                assert pair_review_reason(pair) is None, pair.preview.changes
                assert any("AgeRating" in change.field for change in pair.preview.changes)
            else:
                assert pair_review_reason(pair) is not None
        result = await refresh(sid)
        async with sec_db() as session:
            lib = library_read(await issue_editor_state(session, iid))
            report = (
                await prepare_file_metadata(
                    session, iid, editor=ManagedIssueReview(library_revision=lib.revision)
                )
            ).preview
        if not expected:
            assert result["counts"] == {"attention": 1}, result["targets"]
            assert path.read_bytes() == previous
            assert any(c.label == "Content rating" for c in report.conflicts)
            return
        assert result["counts"] == {"written": 1}, result["targets"]
        assert report.ready and not report.conflicts, report.conflicts
        with ZipFile(path) as archive:
            assert (
                tuple(
                    fromstring(archive.read(name)).findtext("AgeRating")
                    for name in ("ComicInfo.xml", "MetronInfo.xml")
                )
                == expected
            )
        stamp = path.stat().st_mtime_ns
        assert (await refresh(sid))["counts"] == {"current": 1}
        assert path.stat().st_mtime_ns == stamp


@pytest.mark.parametrize(
    ("choice", "left", "right", "label"),
    [
        ("library", None, "Teen Plus", "Rated T+ (Teen Plus)"),
        ("ComicInfo.xml", "Mature 17+", "Mature", "Mature 17+"),
        ("Explicit", None, "Explicit", "Explicit"),
        ("Teen", "Teen", "Teen", "Teen"),
        ("clear", None, None, None),
    ],
)
async def test_resolve_rating_once(
    authenticated_client, sec_db, tmp_path, choice, left, right, label
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid, _ = await setup_file(
            authenticated_client, sec_db, path, staged, plan, rating="Rated T+ (Teen Plus)"
        )
        async with sec_db.begin() as session:
            issue = await session.get(Issue, iid)
            issue.content_rating = "Rated T+ (Teen Plus)"
        before = path.read_bytes()
        async with sec_db() as session:
            library = library_read(await issue_editor_state(session, iid))
            base = ManagedIssueReview(library_revision=library.revision)
            report = (await prepare_file_metadata(session, iid, editor=base)).preview
            (conflict,) = report.conflicts
            assert conflict.label == "Content rating"
            assert {o.source for o in conflict.options if o.selectable} == {
                "library",
                "ComicInfo.xml",
                "MetronInfo.xml",
            }
            assert library.age_classification == "Teen Plus"
            field = next(r for r in report.editor_fields if r.key == "issue.content_rating")
            edit = {
                "source": choice if choice in ("library", "clear") else "custom",
                "protect": False,
            }
            if choice == "ComicInfo.xml":
                option = next(o for o in field.options if o.source == choice)
                edit.update(value=option.value, selection={"source": choice, "proof": option.proof})
            elif edit["source"] == "custom":
                edit["value"] = choice
            review = ManagedIssueReview(
                library_revision=library.revision,
                file_revision=report.editor_file_revision,
                edits={"content_rating": edit},
            )
            preview = (await prepare_file_metadata(session, iid, editor=review)).preview
            assert preview.ready and not preview.conflicts
            result = preview.rating_result
            assert (result.comicinfo, result.metroninfo) == (left, right)
            assert not result.protected

        async def write(draft):
            await write_file_metadata(
                sec_db,
                iid,
                preview.review_key,
                uuid4(),
                limit=1000000,
                check_control=no_control,
                progress=no_progress,
                editor=draft,
            )

        if left is None:
            assert preview.rating_confirmation and not preview.editor_direct_save
            with pytest.raises(ArchivePublicationError):
                await write(review)
            assert before == path.read_bytes()
            review.confirmed_rating = preview.rating_confirmation
        else:
            assert not preview.rating_confirmation
        await write(review)
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            assert fromstring(archive.read("ComicInfo.xml")).findtext("AgeRating") == left
            assert fromstring(archive.read("MetronInfo.xml")).findtext("AgeRating") == right
        async with sec_db() as session:
            saved = await session.get(Issue, iid)
            assert saved.content_rating == label and saved.age_classification == right
            reopened = library_read(await issue_editor_state(session, iid))
            if choice == "ComicInfo.xml":
                assert reopened.source_labels["content_rating"] == choice
            for editor in (None, ManagedIssueReview(library_revision=reopened.revision)):
                checked = (await prepare_file_metadata(session, iid, editor=editor)).preview
                assert checked.ready and not checked.conflicts
                assert not any("AgeRating" in c.field for c in checked.changes)
