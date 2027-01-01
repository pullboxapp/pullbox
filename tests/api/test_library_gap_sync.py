"""Only fill absent XML fields from the accepted, verified library snapshot."""

import hashlib
from datetime import UTC, date, datetime
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.core.metadata_identity import MetadataSource
from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.config import SystemConfig
from pullbox.schemas.metadata_credits import parse_credits
from pullbox.schemas.metadata_snapshot import FieldOrigin, field_domain
from pullbox.services.issue_file_metadata import prepare_file_metadata
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_credits import write_issue_credits
from pullbox.services.metadata_sync import pair_review_reason
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_automatic_metadata_sync import refresh_issue as refresh_issue
from tests.api.test_character_sync import add_provider
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_series_metadata_propagation import queue as queue
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared

pytest_plugins = ["conftest_security"]

SUMMARY = "First paragraph. " * 40 + "\n\nFinal paragraph."
NOTES = "Keep this information [cv_vol_id:123]"


def baseline(local_id, snapshot, **fields):
    origins = tuple(o for o in snapshot.origins if o.field not in fields)
    origins += tuple(
        FieldOrigin(
            field=key,
            domain=field_domain(snapshot.entity_kind, key),
            source=MetadataSource.METRON_API if key != "story_titles" else None,
            provider_managed=key == "story_titles",
            copied_from="metron_api" if key == "story_titles" else None,
            observed_at=datetime.now(UTC),
        )
        for key in fields
    )
    values = snapshot.values.model_copy(update=fields)
    return MetadataBaselineWrite(
        local_id, snapshot.model_copy(update={"origins": origins, "values": values})
    )


async def gap_copy(factory, path, staged, plan, case):
    with ZipFile(staged.path) as src, ZipFile(path, "w") as dest:
        for name in src.namelist():
            data = src.read(name)
            if name == "ComicInfo.xml":
                data = data.replace(b"</ComicInfo>", f"<Notes>{NOTES}</Notes></ComicInfo>".encode())
            if name == "MetronInfo.xml" and case == "incoming":
                data = data.replace(
                    b"</MetronInfo>",
                    b'<Prices><Price country="US">3.99</Price></Prices></MetronInfo>',
                )
            if name == "MetronInfo.xml" and case == "no_parent":
                assert b'id="12"' in data
                data = data.replace(b' id="12"', b"")
            dest.writestr(name, data)
    binding = plan.target.binding
    iid = binding.metadata.issues[0].local_id
    sid = binding.metadata.series.local_id
    credits = parse_credits(
        [{"name": "Ari", "role": "cover, writer"}, {"name": "Bea", "role": "inker"}]
    )
    async with factory.begin() as db:
        db.add(SystemConfig(key="metadata_sync_comics", value="true", value_type="bool"))
        file = await db.get(LibraryFile, binding.library_file_id)
        file.file_size = path.stat().st_size
        file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        file.file_hash = (
            "a" * 64 if case == "digest" else hashlib.sha256(path.read_bytes()).hexdigest()
        )
        issue = await db.get(Issue, iid)
        issue.title = "The Return"
        issue.description = SUMMARY
        issue.store_date = date(2025, 8, 20)
        await write_issue_credits(db, {iid: credits})
        (await db.get(Series, sid)).volume = "2"
        await save_metadata_baselines(
            db,
            [
                baseline(sid, plan.series, volume="2"),
                baseline(
                    iid,
                    plan.issue,
                    title="Old title" if case == "stale" else issue.title,
                    description=SUMMARY + " Changed" if case == "long_summary" else SUMMARY,
                    store_date=issue.store_date,
                    credits=credits,
                    story_titles=("Untitled",),
                ),
            ],
        )
    await add_provider(factory, plan, "comicvine_api")
    return iid


@pytest.mark.parametrize(
    "case",
    [
        "verified",
        "series",
        "digest",
        "stale",
        "long_summary",
        "queued_change",
        "incoming",
        "no_parent",
    ],
)
async def test_only_verified_saved_values_fill_paired_xml(
    sec_db, tmp_path, refresh_issue, refresh, queue, case
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid = await gap_copy(sec_db, path, staged, plan, case)
        before = path.read_bytes()
        async with sec_db() as db:
            pair = await prepare_file_metadata(db, iid, automatic_pair=True)
            assert pair.preview.ready and not pair.preview.conflicts
            reason = pair_review_reason(pair)
        if case in {"digest", "stale", "long_summary", "incoming", "no_parent"}:
            assert reason and await refresh_issue(iid) == "review"
            if case == "incoming":
                assert "Cover prices" in reason
            if case in {"digest", "incoming", "no_parent"}:
                assert not pair.verified_gap_fields
            if case == "long_summary":
                assert "Summary" in reason
            assert path.read_bytes() == before
            return
        assert reason is None, reason
        if case == "series":
            async with sec_db() as db:
                narrow = await prepare_file_metadata(
                    db, iid, propagation_fields=frozenset({"volume"})
                )
                assert not narrow.verified_gap_fields
                assert not any("Summary" in row.field for row in narrow.preview.changes)
            report = await refresh(plan.target.binding.metadata.series.local_id)
            assert report["counts"] == {"written": 1}, report["targets"]
        else:
            assert await refresh_issue(iid) == "queued"
            if case == "queued_change":
                async with sec_db.begin() as db:
                    file = await db.get(LibraryFile, plan.target.binding.library_file_id)
                    file.file_hash = "b" * 64
            await queue.dispatch_next()
            if case == "queued_change":
                assert path.read_bytes() == before
                return
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Title") == "The Return"
            assert ci.findtext("Summary") == mi.findtext("Summary") == SUMMARY
            assert ci.findtext("Notes") == NOTES + " [cv_issue_id:456]"
            assert ci.findtext("Writer") == ci.findtext("CoverArtist") == "Ari"
            assert ci.findtext("Inker") == "Bea"
            assert [c.text for c in mi.findall("Credits/Credit/Creator")] == ["Ari", "Bea"]
            assert mi.findtext("Series/Volume") == "2"
            assert mi.findtext("Stories/Story") == "Untitled"
            assert mi.findtext("StoreDate") == "2025-08-20"
            assert archive.read("page.jpg") == b"page bytes"
        assert await refresh_issue(iid) == "current"
