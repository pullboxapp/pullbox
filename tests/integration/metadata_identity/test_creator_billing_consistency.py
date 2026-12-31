"""A verified profile is a navigation target, not a replacement byline."""

import csv
import json
from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml import ElementTree
from sqlalchemy import update

from pullbox.models import CreatorCredit, CreatorProfile
from pullbox.schemas.creator import billing
from pullbox.schemas.issue_metadata_editor import ManagedIssueReview
from pullbox.services import creator_issues, creator_presentation
from pullbox.services.creator_registry import index_credits
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import read_issue_library, save_issue_library
from pullbox.utilities.executors.export_library import export_records_csv, export_records_json
from pullbox.utilities.export_catalog import export_records
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_structured_issue_credits import edit
from tests.ui.test_creator_matches import credits


@pytest.fixture
async def saved_byline(identity_probe_db):
    _, factory, _ = identity_probe_db
    async with factory.begin() as db:
        _, people = await credits(db, 2, ("comicvine",), names=("Profile Name",), roles=("artist",))
        pid = people["comicvine"].id
        await index_credits(
            db,
            1,
            "comicvine_api",
            "1",
            "42",
            billing("71", "Profile Name", "artist")
            + billing("71", "Profile Name", "artist", scope="cover"),
        )
        view = await read_issue_library(db, 1)
        change = edit(
            view,
            "Ink, A. | inker, penciller\nCover Alias | cover artist\nLocal | writer",
            {"Ink, A.": pid, "Cover Alias": pid, "Local": None},
        )
        await save_issue_library(db, 1, change)
    async with factory.begin() as db:
        yield db, pid


async def test_saved_profile_has_distinct_bylines_and_roles(saved_byline):
    db, pid = saved_byline
    result = await creator_issues.list_issues(
        db, pid, library=True, role="Penciler", limit=1, offset=0
    )
    assert result.total == 1
    (issue,) = result.items
    assert issue.id == 1
    assert issue.roles == ["cover artist", "inker", "penciller"]
    assert {(c.credited_as, c.role, c.scope, c.profile_id, c.source) for c in issue.credits} == {
        ("Ink, A.", "inker", "issue", pid, "library"),
        ("Ink, A.", "penciller", "issue", pid, "library"),
        ("Cover Alias", "cover artist", "cover", pid, "library"),
    }
    for role in ("writer", "artist"):
        page = await creator_issues.list_issues(db, pid, library=True, role=role, limit=1, offset=0)
        assert page.total == 0
    observed = await creator_issues.list_issues(db, pid, limit=10, offset=0)
    assert observed.total == 2
    assert all(c.source != "library" for row in observed.items for c in row.credits)


async def test_one_card_keeps_each_role_with_its_byline(saved_byline):
    db, pid = saved_byline
    cards = await creator_presentation.issue_cards(db, 1)
    (linked,) = [card for card in cards if card.profile_id == pid]
    assert {(c.name, c.role) for c in linked.bylines} == {
        ("Cover Alias", "cover artist"),
        ("Ink, A.", "inker, penciller"),
    }


async def test_exports_follow_accepted_links_and_drop_stale_targets(saved_byline, tmp_path):
    db, pid = saved_byline
    fields = ["creators"]
    rows = await export_records(db, fields, "issues")
    expected = [
        {"name": "Cover Alias", "roles": ["cover artist"], "profile_id": pid},
        {"name": "Ink, A.", "roles": ["inker", "penciller"], "profile_id": pid},
        {"name": "Local", "roles": ["writer"]},
    ]
    flat, nested = tmp_path / "library.csv", tmp_path / "library.json"
    export_records_csv(rows, fields, flat)
    export_records_json(rows, fields, nested)
    with flat.open(encoding="utf-8-sig", newline="") as stream:
        assert [json.loads(row["creators"]) for row in csv.DictReader(stream)] == [expected, []]
    assert [r["creators"] for r in json.loads(nested.read_text())] == [expected, []]
    await db.execute(update(CreatorCredit).values(scope="supplement"))
    stale = await export_records(db, fields, "issues")
    for credit in expected:
        credit.pop("profile_id", None)
    assert stale[0]["creators"] == expected
    assert not (await creator_issues.list_issues(db, pid, library=True, limit=1, offset=0)).items


async def test_paired_write_preserves_byline_scope_not_profile_ids(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        iid = plan.target.binding.metadata.issues[0].local_id
        async with factory.begin() as db:
            await index_credits(
                db,
                iid,
                "metron_api",
                "42",
                "12",
                billing("71", "Profile Name", "artist")
                + billing("71", "Profile Name", "artist", scope="cover"),
            )
            view = await read_issue_library(db, iid)
            (person,) = view.creator_options.profiles
            links = {"Ink Alias": person.id, "Cover Alias": person.id}
            value = "Cover Alias | cover colorist\nInk Alias | inker, penciller"
            review = ManagedIssueReview.model_validate(edit(view, value, links).model_dump())
            preview = (await prepare_file_metadata(db, iid, editor=review)).preview
            assert preview.ready
        result = await write_file_metadata(
            factory,
            iid,
            preview.review_key,
            uuid4(),
            limit=1000000,
            check_control=no_control,
            progress=no_progress,
            editor=review,
        )
        assert result == "written"
        with ZipFile(path) as archive:
            assert archive.read("page.jpg") == b"page bytes"
            ci = ElementTree.fromstring(archive.read("ComicInfo.xml"))
            assert ci.findtext("CoverArtist") == "Cover Alias"
            assert ci.findtext("Inker") == ci.findtext("Penciller") == "Ink Alias"
            assert ci.find("Colorist") is None
            mi = ElementTree.fromstring(archive.read("MetronInfo.xml"))
            nodes = mi.findall("Credits/Credit")
            assert all(c.find("Creator").get("id") is None for c in nodes)
            assert {
                c.findtext("Creator"): {r.text for r in c.findall("Roles/Role")} for c in nodes
            } == {
                "Ink Alias": {"Penciller", "Inker"},
                "Cover Alias": {"Cover"},
            }
        async with factory() as db:
            after = await read_issue_library(db, iid)
            assert after.values["credits"] == value
            assert after.creator_options.assigned == links
            assert (await db.get(CreatorProfile, person.id)).name == "Profile Name"
