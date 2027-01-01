"""Verified XML corrections cannot approve unrelated changes in the same file."""

import json
from datetime import UTC, datetime
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring
from sqlalchemy import select

from pullbox.models import Issue, LibraryFile, Series
from pullbox.models.metadata_identity import IssueExternalIdentity
from pullbox.schemas.metadata_credits import parse_credits
from pullbox.schemas.metadata_issue_universes import IssueUniverseEntry
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines
from pullbox.services.metadata_credits import write_issue_credits
from pullbox.services.metadata_sync import pair_review_reason
from pullbox.utilities.models import UtilityJobLog
from tests.api.test_automatic_metadata_sync import refresh as refresh
from tests.api.test_automatic_metadata_sync import refresh_issue as refresh_issue
from tests.api.test_automatic_metadata_sync import seed_languages
from tests.api.test_character_sync import NAMES, WORLDS, add_provider, assert_roster, save_roster
from tests.api.test_credit_reconciliation import ADDITIONS, PREVIOUS, seed
from tests.api.test_issue_archive_metadata import sec_db as sec_db
from tests.api.test_legacy_catalog_count_sync import legacy_copy
from tests.api.test_metadata_sources_api import csrf
from tests.api.test_series_metadata_propagation import queue as queue
from tests.api.test_series_scalar_sync import set_parent
from tests.api.test_series_title_sync import EXACT, titled_copy
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_content_rating_decisions import rating_pair
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_issue_tag_editor import source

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


async def test_series_refresh_cannot_backfill_id_and_replace_universes(sec_db, tmp_path, refresh):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        sid = plan.target.binding.metadata.series.local_id
        await source(sec_db, plan, path, "", "", series_extra="<StartYear>1992</StartYear>")
        await add_provider(sec_db, plan, "gcd_local")
        await save_roster(sec_db, plan, "gcd_local", "universes")
        assert (await refresh(sid))["counts"] == {"written": 1}
        before = path.read_bytes()
        await save_roster(
            sec_db,
            plan,
            "metron_api",
            "universes",
            worlds=(IssueUniverseEntry(name="Earth", designation="002"),),
        )
        result = await refresh(sid)
        assert result["counts"] == {"attention": 1}
        assert "Universes" in result["targets"][0]["reason"]
        assert path.read_bytes() == before


async def publish_without_ids(factory, plan, iid, fields):
    # Series propagation records verified links but only writes the requested XML fields.
    await add_provider(factory, plan, "gcd_local")
    async with factory.begin() as db:
        series = await db.get(Series, plan.target.binding.metadata.series.local_id)
        series.sort_title = "Example sorted"
    async with factory() as db:
        pair = await prepare_file_metadata(db, iid, propagation_fields=fields)
    assert (
        await write_file_metadata(
            factory,
            iid,
            pair.preview.review_key,
            uuid4(),
            limit=1000000,
            propagation_fields=fields,
            check_control=no_control,
            progress=no_progress,
        )
        == "written"
    )


def assert_issue_ids(archive):
    mi = fromstring(archive.read("MetronInfo.xml"))
    assert [(n.text, n.attrib) for n in mi.findall("IDS/ID")] == [
        ("42", {"primary": "true", "source": "Metron"}),
        ("456", {"source": "Grand Comics Database"}),
    ]
    assert archive.read("page.jpg") == b"page bytes"


@pytest.mark.parametrize("field", ["characters", "teams", "locations", "universes"])
@pytest.mark.parametrize("case", ["add", "remove", "series"])
async def test_existing_id_backfill_retains_every_appearance(
    sec_db, tmp_path, refresh_issue, queue, field, case, refresh
):
    async with prepared(sec_db, tmp_path) as (path, _, plan):
        iid, _ = await save_roster(
            sec_db, plan, "metron_api", field, names=NAMES[1:], worlds=WORLDS[1:]
        )
        assert await refresh_issue(iid) == "queued"
        await queue.dispatch_next()
        await publish_without_ids(sec_db, plan, iid, frozenset({"sort_title", field}))
        before = path.read_bytes()
        await save_roster(
            sec_db,
            plan,
            "metron_api",
            field,
            names=NAMES[:2] if case == "remove" else NAMES,
            worlds=WORLDS[:1] if case == "remove" else WORLDS,
        )
        async with sec_db() as db:
            pair = await prepare_file_metadata(db, iid, automatic_pair=True)
        assert pair.verified_id_fields and field in pair.managed_replacements
        if case == "remove":
            assert field.capitalize() in pair_review_reason(pair)
            assert await refresh_issue(iid) == "review"
            assert path.read_bytes() == before
            return
        assert not pair_review_reason(pair), pair_review_reason(pair)
        if case == "series":
            report = await refresh(plan.target.binding.metadata.series.local_id)
            assert report["counts"] == {"written": 1}, report["targets"]
        else:
            assert await refresh_issue(iid) == "queued"
            await queue.dispatch_next()
        with ZipFile(path) as archive:
            assert_issue_ids(archive)
            assert_roster(archive, field)
        assert await refresh_issue(iid) == "current"


@pytest.mark.parametrize("case", ["add", "relinked", "lost_role", "locked", "series"])
async def test_existing_id_backfill_with_verified_creator_additions(
    sec_db, tmp_path, refresh_issue, queue, case, refresh
):
    async with prepared(sec_db, tmp_path, comicinfo=PREVIOUS) as (path, _, plan):
        prior = plan.issue.values.credits
        if case == "lost_role":
            # Both "cover artist" and "cover" render as Cover in MetronInfo.
            prior = parse_credits([{"name": "Rob Liefeld", "role": "cover artist, inker, writer"}])
        iid = await seed(sec_db, plan, "auto", credits=prior)
        await publish_without_ids(sec_db, plan, iid, frozenset({"sort_title"}))
        before = path.read_bytes()
        async with sec_db.begin() as db:
            if case == "relinked":
                link = await db.scalar(
                    select(IssueExternalIdentity).where(
                        IssueExternalIdentity.issue_id == iid,
                        IssueExternalIdentity.identity_namespace == "gcd",
                    )
                )
                link.revision += 1
                await db.flush()
            member = (await issue_editor_state(db, iid)).issues[0]
            origins = member.baseline.origins
            if case == "locked":
                origins = tuple(
                    o.model_copy(update={"user_override": True, "source": None})
                    if o.field == "credits"
                    else o
                    for o in origins
                )
            updated = member.baseline.model_copy(
                update={
                    "identities": member.identities,
                    "values": member.values.model_copy(update={"credits": ADDITIONS}),
                    "origins": origins,
                }
            )
            await write_issue_credits(db, {iid: ADDITIONS})
            await save_metadata_baselines(
                db, [MetadataBaselineWrite(iid, updated, member.baseline_revision)]
            )
        async with sec_db() as db:
            pair = await prepare_file_metadata(db, iid, automatic_pair=True)
        if case == "locked":
            assert any(c.key == "issue.credits" for c in pair.preview.conflicts)
            assert await refresh_issue(iid) == "review"
            assert path.read_bytes() == before
            return
        assert pair.verified_id_fields and pair.preview.credit_additions
        if case in {"relinked", "lost_role"}:
            assert "Creator credits" in pair_review_reason(pair)
            assert await refresh_issue(iid) == "review"
            assert path.read_bytes() == before
            return
        assert not pair_review_reason(pair), pair_review_reason(pair)
        if case == "series":
            report = await refresh(plan.target.binding.metadata.series.local_id)
            assert report["counts"] == {"written": 1}, report["targets"]
        else:
            assert await refresh_issue(iid) == "queued"
            await queue.dispatch_next()
        with ZipFile(path) as archive:
            assert_issue_ids(archive)
            ci = fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("Writer") == ci.findtext("Penciller") == "Rob Liefeld"
            mi = fromstring(archive.read("MetronInfo.xml"))
            assert {
                c.findtext("Creator"): {r.text for r in c.findall("Roles/Role")}
                for c in mi.findall("Credits/Credit")
            } == {
                "Drew Gill": {"Designer", "Production"},
                "Rob Liefeld": {"Artist", "Cover", "Inker", "Penciller", "Writer"},
            }
        assert await refresh_issue(iid) == "current"
