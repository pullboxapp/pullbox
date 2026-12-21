"""A copy's publication label belongs to that comic, not its siblings."""

from datetime import UTC, datetime
from uuid import uuid4
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from pullbox.models import LibraryFile, Series
from pullbox.models.series import SeriesType
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_file_metadata import noop


@pytest.mark.parametrize(
    ("binding", "label"), [("hardcover", "Hardcover"), ("trade_paperback", "Trade Paperback")]
)
async def test_copy_format_survives_paired_write_and_series_refresh(
    identity_probe_db, tmp_path, binding, label
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        sid = plan.target.binding.metadata.series.local_id
        fid = plan.target.binding.library_file_id
        async with factory.begin() as session:
            file = await session.get(LibraryFile, fid)
            file.naming_snapshot = {
                "publication": {
                    "issue_id": iid,
                    "issue_type": "omnibus",
                    "binding": binding,
                    "reviewed": True,
                }
            }
        async with factory() as session:
            review = await prepare_file_metadata(session, iid)
        assert review.preview.ready
        await write_file_metadata(
            factory,
            iid,
            review.preview.review_key,
            uuid4(),
            limit=1000000,
            check_control=noop,
            progress=noop,
        )
        with ZipFile(path) as cbz:
            assert ET.fromstring(cbz.read("ComicInfo.xml")).findtext("Format") == label
            assert ET.fromstring(cbz.read("MetronInfo.xml")).findtext("Series/Format") == label
            assert cbz.read("page.jpg") == b"page bytes"
        async with factory() as session:
            series = await session.get(Series, sid)
            assert series.series_type == SeriesType.STANDARD
            assert series.binding is None
            assert (
                await prepare_file_metadata(session, iid, automatic_pair=True)
            ).preview.unchanged
            assert (
                await prepare_file_metadata(session, iid, propagation_fields=frozenset({"format"}))
            ).preview.unchanged


async def test_saved_copy_cannot_silently_replace_a_different_embedded_binding(
    identity_probe_db, tmp_path
):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        fid = plan.target.binding.library_file_id
        with ZipFile(path, "w") as cbz:
            cbz.writestr("page.jpg", b"page bytes")
            cbz.writestr(
                "ComicInfo.xml",
                "<ComicInfo><Number>50-X</Number><Format>Trade Paperback</Format></ComicInfo>",
            )
        before = path.read_bytes()
        async with factory.begin() as session:
            file = await session.get(LibraryFile, fid)
            file.file_size = path.stat().st_size
            file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
            file.naming_snapshot = {
                "publication": {
                    "issue_id": iid,
                    "issue_type": "omnibus",
                    "binding": "hardcover",
                    "reviewed": True,
                }
            }
        async with factory() as session:
            review = await prepare_file_metadata(session, iid, automatic_pair=True)
        from pullbox.services.metadata_sync import pair_review_reason

        reason = pair_review_reason(review)
        assert reason and "format" in reason.lower(), reason
        assert path.read_bytes() == before
