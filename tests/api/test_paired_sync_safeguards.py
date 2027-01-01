"""Verified XML corrections cannot approve unrelated changes in the same file."""

import json
from datetime import UTC, datetime
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile
from pullbox.services.issue_file_metadata import prepare_file_metadata
from pullbox.services.metadata_sync import pair_review_reason
from pullbox.utilities.models import UtilityJobLog
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_automatic_metadata_sync import refresh_issue as refresh_issue
from tests.api.test_automatic_metadata_sync import seed_languages
from tests.api.test_character_sync import add_provider, save_roster
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_legacy_catalog_count_sync import legacy_copy
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_series_metadata_propagation import queue as queue
from tests.api.test_series_scalar_sync import set_parent
from tests.api.test_series_title_sync import EXACT, titled_copy
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_content_rating_decisions import rating_pair

pytest_plugins = ["conftest_security"]


async def test_agreed_xml_ratings_do_not_create_a_new_editor_warning(sec_db, tmp_path):
    async with rating_pair(sec_db, tmp_path, "Teen", "Teen", label="Ages 17+") as (iid, path):
        before = path.read_bytes()
        async with sec_db() as db:
            pair = await prepare_file_metadata(db, iid, automatic_pair=True)
            assert not any(c.key == "xml.AgeRating" for c in pair.preview.conflicts)
            assert not any("AgeRating" in c.field for c in pair.preview.changes)
        assert path.read_bytes() == before


async def test_exact_title_proof_survives_publisher_repair(sec_db, tmp_path, refresh):
    async with titled_copy(
        sec_db, tmp_path, notes=EXACT, credits="<Publisher>Marvel</Publisher>"
    ) as (path, sid, iid):
        async with sec_db.begin() as db:
            await set_parent(db, sid, iid, "Marvel Comics")
        report = await refresh(sid)
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("Series") == mi.findtext("Series/Name") == "Briar: Night's Terror"
            assert ci.findtext("Publisher") == mi.findtext("Publisher/Name") == "Marvel Comics"
            assert ci.findtext("Notes") == EXACT
        assert (await refresh(sid))["counts"] == {"current": 1}


@pytest.mark.parametrize("tag", ["Characters", "Teams"])
@pytest.mark.parametrize("case", ["spacing", "no_ids", "empty_entry"])
async def test_unpaired_list_spacing_requires_exact_members_and_identity(
    sec_db, tmp_path, refresh, tag, case
):
    notes = "" if case == "no_ids" else f"<Notes>{EXACT}</Notes>"
    value = "One, Two , Three" if case != "empty_entry" else "One, Two, , Three"
    ci = f"<Series>Example</Series>{notes}<{tag}>{value}</{tag}>"
    async with legacy_copy(sec_db, tmp_path, count=2, credits=ci) as (path, sid, iid):
        before = path.read_bytes()
        report = await refresh(sid)
        if case != "spacing":
            assert report["counts"] == {"attention": 1}, report["targets"]
            assert path.read_bytes() == before
            reason = report["targets"][0]["reason"]
            assert tag in reason and "ComicInfo.xml" in reason and "Edit metadata" in reason
            async with sec_db() as db:
                log = (
                    await db.scalars(
                        select(UtilityJobLog).where(UtilityJobLog.item_id.is_not(None))
                    )
                ).one()
                assert value not in log.message + log.extra
                assert json.loads(log.extra)["fields"] == [f"issue.{tag.lower()}"]
            return
        assert report["counts"] == {"written": 1}, report["targets"]
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext(tag) == "One, Two, Three"
            assert [n.text for n in mi.findall(f"{tag}/{tag[:-1]}")] == ["One", "Two", "Three"]
            assert archive.read("page.jpg") == b"page bytes"
        async with sec_db() as db:
            assert (await prepare_file_metadata(db, iid, automatic_pair=True)).preview.unchanged


@pytest.mark.parametrize("case", ["safe", "title", "rating", "stale"])
async def test_verified_ids_alongside_language_normalization(
    sec_db, tmp_path, refresh_issue, queue, case, authenticated_client
):
    async with prepared(sec_db, tmp_path) as (path, staged, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        await seed_languages(sec_db, path, staged, plan, "EN", "en")
        await add_provider(sec_db, plan, "gcd_local")
        if case == "rating":
            with ZipFile(path) as archive:
                entries = [(name, archive.read(name)) for name in archive.namelist()]
            with ZipFile(path, "w") as archive:
                for name, data in entries:
                    if name == "MetronInfo.xml":
                        data = data.replace(
                            b"</MetronInfo>", b"<AgeRating>Teen Plus</AgeRating></MetronInfo>"
                        )
                    archive.writestr(name, data)
            async with sec_db.begin() as db:
                (await db.get(Issue, iid)).content_rating = "Parental Advisory"
                file = await db.get(LibraryFile, plan.target.binding.library_file_id)
                file.file_size = path.stat().st_size
                file.file_modified_at = datetime.fromtimestamp(path.stat().st_mtime, UTC)
        if case == "title":
            async with sec_db.begin() as db:
                (await db.get(Issue, iid)).title = "Sensitive title"
        before = path.read_bytes()
        if case in {"title", "rating"}:
            response = await authenticated_client.post(
                f"/api/v1/issues/{iid}/refresh-metadata", headers=csrf(authenticated_client)
            )
            assert response.json()["file_sync"] == "review"
            async with sec_db() as db:
                pair = await prepare_file_metadata(db, iid, automatic_pair=True)
                reason = pair_review_reason(pair)
                assert ("Title" if case == "title" else "Content rating") in reason
                assert "Sensitive" not in reason and "provider ID" not in reason
                assert response.json()["file_sync_reason"] == reason
            assert path.read_bytes() == before
            return
        assert await refresh_issue(iid) == "queued"
        if case == "stale":
            async with sec_db.begin() as db:
                (await db.get(Issue, iid)).title = "Another change"
        await queue.dispatch_next()
        if case == "stale":
            assert path.read_bytes() == before
            return
        with ZipFile(path) as archive:
            ci = fromstring(archive.read("ComicInfo.xml"))
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert ci.findtext("LanguageISO") == "en"
            assert [(n.text, n.attrib) for n in mi.findall("IDS/ID")] == [
                ("42", {"primary": "true", "source": "Metron"}),
                ("456", {"source": "Grand Comics Database"}),
            ]
        assert await refresh_issue(iid) == "current"


async def test_new_provider_id_cannot_replace_a_previously_synced_roster(
    sec_db, tmp_path, refresh_issue, queue
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        await add_provider(sec_db, plan, "locg")
        iid, _ = await save_roster(sec_db, plan, "locg", names=("One", "Two"))
        assert await refresh_issue(iid) == "queued"
        await queue.dispatch_next()
        before = path.read_bytes()
        await add_provider(sec_db, plan, "gcd_local")
        await save_roster(sec_db, plan, "locg", names=("One", "Two", "Three"))
        async with sec_db() as db:
            pair = await prepare_file_metadata(db, iid, automatic_pair=True)
            assert pair.verified_id_fields and "characters" in pair.managed_replacements
            assert "Characters" in pair_review_reason(pair)
        assert await refresh_issue(iid) == "review"
        assert path.read_bytes() == before
