"""A file can supply a missing value, never an unverified role or a replacement."""

from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.models import LibraryFile
from pullbox.schemas.metadata_credits import parse_credits
from pullbox.services.archive_metadata_preservation import ArchiveMetadataRenderError
from pullbox.services.issue_file_metadata import prepare_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_credits import write_issue_credits
from pullbox.services.metadata_sync import pair_review_reason
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_automatic_metadata_sync import refresh_issue as refresh_issue
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_legacy_catalog_count_sync import legacy_copy
from tests.api.test_series_metadata_propagation import queue as queue
from tests.api.test_verified_issue_reconciliation import baseline, registry_credit, sync

pytest_plugins = ["conftest_security"]

SUMMARY = "A quiet beginning.\n\nThe end."
PRICE = '<Prices><Price country="US">3.99</Price></Prices>'


def paired(factory, tmp_path, *, comic="", metron="", parent=True):
    notes = "Original note [cv_vol_id:300]" if parent else "Original note"
    ci = (
        f"<Series>Example</Series><Format>Single Issue</Format><Notes>{notes}</Notes>"
        f"<Web>https://comicvine.gamespot.com/example/4000-400/</Web>{comic}"
    )
    mi = (
        '<MetronInfo><IDS><ID source="Comic Vine" primary="true">400</ID></IDS>'
        "<Series><Name>Example</Name><SortName>Example</SortName><IssueCount>2</IssueCount>"
        "<StartYear>1992</StartYear><Format>Single Issue</Format></Series>"
        f"<Number>50-X</Number>{metron}</MetronInfo>"
    )
    return legacy_copy(factory, tmp_path, count=2, provisional=False, credits=ci, metron_xml=mi)


@pytest.mark.parametrize("case", ["issue", "series", "digest", "parent", "different"])
async def test_confirmed_xml_gaps_survive_refresh(
    sec_db, tmp_path, refresh, refresh_issue, queue, case
):
    comic = f"<Summary>{SUMMARY}</Summary><Writer>Ari</Writer><Genre>Action,Adventure</Genre>"
    metron = PRICE + "<Genres><Genre>Action</Genre><Genre>Adventure</Genre></Genres>"
    if case == "different":
        metron += "<Summary>Different</Summary>"
    async with paired(sec_db, tmp_path, comic=comic, metron=metron, parent=case != "parent") as (
        path,
        sid,
        iid,
    ):
        async with sec_db.begin() as db:
            await baseline(db, iid)
            if case == "digest":
                row = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
                row.file_hash = "b" * 64
        before = path.read_bytes()
        async with sec_db() as db:
            pair = await prepare_file_metadata(db, iid, automatic_pair=True)
            reason = pair_review_reason(pair)
        if case in {"digest", "parent", "different"}:
            assert reason and await refresh_issue(iid) == "review"
            assert path.read_bytes() == before
            return
        assert not reason, (reason, [c.field for c in pair.preview.changes])
        if case == "series":
            report = await refresh(sid)
            assert report["counts"] == {"written": 1}, report["targets"]
        else:
            assert await refresh_issue(iid) == "queued"
            await queue.dispatch_next()
        async with sec_db() as db:
            saved = (await issue_editor_state(db, iid)).issues[0]
            assert saved.values.description == SUMMARY
            assert saved.values.credits == parse_credits([{"name": "Ari", "role": "writer"}])
            assert saved.values.prices[0].amount == "3.99"
            assert saved.values.prices[0].currency == "USD"
            origins = {o.field: o.embedded_documents for o in saved.baseline.origins}
            assert origins["description"] == origins["credits"] == ("ComicInfo.xml",)
            assert origins["prices"] == ("MetronInfo.xml",)
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Notes") == "Original note [cv_vol_id:300] [cv_issue_id:400]"
            assert ci.findtext("Genre") == "Action, Adventure"
            assert mi.find("Series").get("id") == "300"
            assert mi.findtext("Summary") == SUMMARY
            assert mi.findtext("Credits/Credit/Creator") == "Ari"
            assert archive.read("page.jpg") == b"page bytes"
        assert await refresh_issue(iid) == "current"


@pytest.mark.parametrize("scope", ["story", "series", "cover", "supplement"])
async def test_role_requires_independent_interior_credit_even_with_new_ids(
    sec_db, tmp_path, scope, refresh
):
    comic = "<Writer>Ari</Writer><Penciller>Bea</Penciller>"
    async with paired(sec_db, tmp_path, comic=comic) as (path, sid, iid):
        saved = parse_credits(
            [{"name": "Ari", "role": "writer"}, {"name": "Bea", "role": "artist, cover"}]
        )
        async with sec_db.begin() as db:
            await write_issue_credits(db, {iid: saved})
            await db.flush()
            await baseline(db, iid)
            await registry_credit(
                db, iid, sid, "Bea", "penciller", "story" if scope == "series" else scope, 1
            )
        before = path.read_bytes()
        async with sec_db() as db:
            pair = await prepare_file_metadata(db, iid, automatic_pair=True)
        if scope not in {"story", "series"}:
            assert pair_review_reason(pair) and path.read_bytes() == before
            return
        assert pair.verified_id_fields and pair.file_credits
        assert not pair_review_reason(pair), pair_review_reason(pair)
        if scope == "series":
            report = await refresh(sid)
            assert report["counts"] == {"written": 1}, report["targets"]
        else:
            await sync(sec_db, iid, pair)
        async with sec_db() as db:
            member = (await issue_editor_state(db, iid)).issues[0]
            assert member.values.credits == parse_credits(
                [*saved, {"name": "Bea", "role": "penciller"}]
            )


@pytest.mark.parametrize("case", ["recover", "queued_change", "locked"])
async def test_identical_xml_recovers_price_without_rewriting(
    sec_db, tmp_path, refresh_issue, queue, case
):
    async with paired(sec_db, tmp_path, metron=PRICE) as (path, _, iid):
        async with sec_db.begin() as db:
            await baseline(db, iid)
        async with sec_db() as db:
            pair = await prepare_file_metadata(db, iid, automatic_pair=True)
        await sync(sec_db, iid, pair)
        async with sec_db.begin() as db:
            member = (await issue_editor_state(db, iid)).issues[0]
            old = member.baseline
            origins = tuple(o for o in old.origins if o.field != "prices")
            if case == "locked":
                price = next(o for o in old.origins if o.field == "prices")
                origins += (
                    price.model_copy(update={"embedded_documents": (), "user_override": True}),
                )
            blank = old.model_copy(
                update={
                    "origins": origins,
                    "values": old.values.model_copy(update={"prices": None}),
                }
            )
            await save_metadata_baselines(
                db, [MetadataBaselineWrite(iid, blank, member.baseline_revision)]
            )
        before = path.read_bytes(), path.stat().st_mtime_ns
        async with sec_db() as db:
            if case == "locked":
                with pytest.raises(ArchiveMetadataRenderError) as error:
                    await prepare_file_metadata(db, iid, automatic_pair=True)
                assert (error.value.code, error.value.field) == ("label_override_changed", "Prices")
                assert (await issue_editor_state(db, iid)).issues[0].values.prices is None
                assert before == (path.read_bytes(), path.stat().st_mtime_ns)
                return
            pair = await prepare_file_metadata(db, iid, automatic_pair=True)
            assert pair.embedded_fills == {"prices"} and pair.library_only
        assert await refresh_issue(iid) == "queued"
        if case == "queued_change":
            async with sec_db.begin() as db:
                row = await db.scalar(select(LibraryFile).where(LibraryFile.issue_id == iid))
                row.file_hash = "c" * 64
        await queue.dispatch_next()
        assert before == (path.read_bytes(), path.stat().st_mtime_ns)
        async with sec_db() as db:
            member = (await issue_editor_state(db, iid)).issues[0]
            if case == "queued_change":
                assert member.values.prices is None
                return
            assert member.values.prices == old.values.prices
        assert await refresh_issue(iid) == "current"
